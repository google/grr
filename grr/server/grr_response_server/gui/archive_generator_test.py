#!/usr/bin/env python
"""Contains tests for archive_generator."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
import hashlib
import os
import random
import struct
import tarfile
from unittest import mock
import zipfile

from absl import app
import yaml

from grr_response_core.lib import rdfvalue
from grr_response_proto import flows_pb2
from grr_response_proto import jobs_pb2
from grr_response_proto import objects_pb2
from grr_response_server import data_store
from grr_response_server import file_store
from grr_response_server import flow_base
from grr_response_server.databases import db
from grr_response_server.gui import archive_generator
from grr_response_server.models import blobs as models_blobs
from grr_response_server.rdfvalues import objects as rdf_objects
from grr.test_lib import flow_test_lib
from grr.test_lib import test_lib
from grr.test_lib import vfs_test_lib

# Lowered `zipfile.ZIP64_LIMIT` (2 GiB - 1 by default), so that tests can
# archive files that are too big for the classic ZIP format.
_TEST_ZIP64_LIMIT = 1024


class CollectionArchiveGeneratorTest(test_lib.GRRBaseTest):
  """Test for CollectionArchiveGenerator."""

  def setUp(self):
    super().setUp()
    self.client_id = self.SetupClient(0)

  def _CreateFile(self, client_id: str, vfs_path: str, content: bytes) -> None:
    digest = hashlib.sha256(content).digest()
    path_type, components = rdf_objects.ParseCategorizedPath(vfs_path)

    path_info = objects_pb2.PathInfo(
        path_type=path_type,
        components=components,
    )

    blob_id = models_blobs.BlobID.Of(digest)
    data_store.BLOBS.WriteBlobs({blob_id: content})
    blob_ref = objects_pb2.BlobReference(
        offset=0, size=len(content), blob_id=bytes(blob_id)
    )
    hash_id = file_store.AddFileWithUnknownHash(
        db.ClientPath.FromPathInfo(client_id, path_info), [blob_ref]
    )
    path_info.hash_entry.sha256 = hash_id.AsBytes()

    data_store.REL_DB.WritePathInfos(client_id, [path_info])

  def _InitializeFiles(self) -> None:
    path1 = "fs/os/foo/bar/hello1.txt"
    archive_path1 = "test_prefix/%s/fs/os/foo/bar/hello1.txt" % self.client_id
    self._CreateFile(
        client_id=self.client_id,
        vfs_path=path1,
        content="hello1".encode("utf-8"),
    )

    path2 = "fs/os/foo/bar/中国新闻网新闻中.txt"
    archive_path2 = (
        "test_prefix/%s/fs/os/foo/bar/中国新闻网新闻中.txt" % self.client_id
    )
    self._CreateFile(
        client_id=self.client_id,
        vfs_path=path2,
        content="hello2".encode("utf-8"),
    )

    self.flow_results = []
    self.paths = [path1, path2]
    self.archive_paths = [archive_path1, archive_path2]
    for path in self.paths:
      flow_result = flows_pb2.FlowResult()
      flow_result.client_id = self.client_id
      flow_result.payload.Pack(
          jobs_pb2.StatEntry(
              pathspec=jobs_pb2.PathSpec(
                  path="foo/bar/" + str(path).split("/")[-1],
                  pathtype=jobs_pb2.PathSpec.PathType.OS,
              )
          )
      )
      self.flow_results.append(flow_result)

  def _GenerateArchive(
      self,
      collection: Iterable[flows_pb2.FlowResult],
      archive_format: archive_generator.ArchiveFormat = (
          archive_generator.ArchiveFormat.ZIP
      ),
      predicate: Callable[[db.ClientPath], bool] | None = None,
  ) -> str:

    fd_path = os.path.join(self.temp_dir, "archive")
    generator = archive_generator.CollectionArchiveGenerator(
        archive_format=archive_format,
        predicate=predicate,
        prefix="test_prefix",
        description="Test description",
    )
    with open(fd_path, "wb") as out_fd:
      for chunk in generator.Generate(collection):
        out_fd.write(chunk)

    return fd_path

  def testCreatesZipContainingFilesAndClientInfosAndManifest(self):
    self._InitializeFiles()

    fd_path = self._GenerateArchive(
        self.flow_results,
        archive_format=archive_generator.ArchiveFormat.ZIP,
    )

    zip_fd = zipfile.ZipFile(fd_path)
    names = [str(s) for s in sorted(zip_fd.namelist())]

    client_info_name = "test_prefix/%s/client_info.yaml" % self.client_id
    manifest_name = "test_prefix/MANIFEST"

    self.assertCountEqual(
        names, self.archive_paths + [client_info_name, manifest_name]
    )

    contents = zip_fd.read(self.archive_paths[0])
    self.assertEqual(contents, b"hello1")

    contents = zip_fd.read(self.archive_paths[1])
    self.assertEqual(contents, b"hello2")

    manifest = yaml.safe_load(zip_fd.read(manifest_name))
    self.assertEqual(
        manifest,
        {
            "description": "Test description",
            "processed_files": 2,
            "archived_files": 2,
            "ignored_files": 0,
            "failed_files": 0,
        },
    )

    client_info = yaml.safe_load(zip_fd.read(client_info_name))

    self.assertEqual(
        client_info["knowledge_base"]["fqdn"], "Host-0.example.com"
    )

  def testClientInfoSerialization(self):
    # We set client's memory size and last seen time to check if these
    # values are correctly serialized in client_info.yaml later.
    memory_size = 16 * 1024 * 1024 * 1024
    last_seen_at = 1234567890000000

    info = data_store.REL_DB.ReadClientFullInfo(self.client_id)
    info.last_snapshot.memory_size = memory_size
    last_seen_rdf = rdfvalue.RDFDatetime.FromMicrosecondsSinceEpoch(
        last_seen_at
    )
    info.metadata.ping = last_seen_rdf.AsMicrosecondsSinceEpoch()
    data_store.REL_DB.WriteClientSnapshot(info.last_snapshot)
    data_store.REL_DB.MultiWriteClientMetadata(
        [self.client_id], last_ping=last_seen_rdf
    )

    # We need at least one file StatEntry in flow results for
    # CollectionArchiveGenerator to generate client_info.yaml.
    self._CreateFile(self.client_id, "fs/os/foo", b"foo_content")

    flow_result = flows_pb2.FlowResult()
    flow_result.client_id = self.client_id
    flow_result.payload.Pack(
        jobs_pb2.StatEntry(
            pathspec=jobs_pb2.PathSpec(
                path="foo",
                pathtype=jobs_pb2.PathSpec.PathType.OS,
            )
        )
    )

    # Generate the archive.
    archive_path = os.path.join(self.temp_dir, "archive.zip")
    generator = archive_generator.CollectionArchiveGenerator(
        archive_format=archive_generator.ArchiveFormat.ZIP,
        prefix="test_prefix",
        description="Test description",
    )
    with open(archive_path, "wb") as fd:
      for chunk in generator.Generate([flow_result]):
        fd.write(chunk)

    # Read client_info.yaml from the archive.
    with zipfile.ZipFile(archive_path) as zip_fd:
      client_info_name = f"test_prefix/{self.client_id}/client_info.yaml"
      client_info = yaml.safe_load(zip_fd.read(client_info_name))

    # Verify that values in client_info.yaml are correct.
    # Note: json_format.MessageToDict may stringify uint64/int64 fields.
    self.assertEqual(int(client_info["memory_size"]), memory_size)
    self.assertEqual(int(client_info["last_seen_at"]), last_seen_at)
    self.assertEqual(client_info["client_id"], self.client_id)

  def testCreatesTarContainingFilesAndClientInfosAndManifest(self):
    self._InitializeFiles()

    fd_path = self._GenerateArchive(
        self.flow_results,
        archive_format=archive_generator.ArchiveFormat.TAR_GZ,
    )

    with tarfile.open(fd_path, encoding="utf-8") as tar_fd:
      manifest_fd = tar_fd.extractfile("test_prefix/MANIFEST")
      assert manifest_fd is not None
      self.assertEqual(
          yaml.safe_load(manifest_fd.read()),
          {
              "description": "Test description",
              "processed_files": 2,
              "archived_files": 2,
              "ignored_files": 0,
              "failed_files": 0,
          },
      )

      archive_path_0, archive_path_1 = self.archive_paths

      archive_fd_0 = tar_fd.extractfile(archive_path_0)
      assert archive_fd_0 is not None
      self.assertEqual(archive_fd_0.read(), b"hello1")
      archive_fd_1 = tar_fd.extractfile(archive_path_1)
      assert archive_fd_1 is not None
      self.assertEqual(archive_fd_1.read(), b"hello2")

      client_info_name = "test_prefix/%s/client_info.yaml" % self.client_id
      client_info_fd = tar_fd.extractfile(client_info_name)
      assert client_info_fd is not None
      client_info = yaml.safe_load(client_info_fd.read())

      self.assertEqual(
          client_info["knowledge_base"]["fqdn"], "Host-0.example.com"
      )

  def testCreatesZipContainingFileAboveZip64Limit(self):
    # Random data is not compressible, so it stays above the limit even when
    # deflated.
    content = random.Random(0).randbytes(4 * _TEST_ZIP64_LIMIT)
    self._CreateFile(self.client_id, "fs/os/foo/bar/large.bin", content)

    flow_result = flows_pb2.FlowResult()
    flow_result.client_id = self.client_id
    flow_result.payload.Pack(
        jobs_pb2.StatEntry(
            pathspec=jobs_pb2.PathSpec(
                path="foo/bar/large.bin",
                pathtype=jobs_pb2.PathSpec.PathType.OS,
            )
        )
    )

    # Archiving files above 2 GiB would make the test too slow, so it lowers
    # the limit instead.
    with mock.patch.object(zipfile, "ZIP64_LIMIT", _TEST_ZIP64_LIMIT):
      fd_path = self._GenerateArchive(
          [flow_result],
          archive_format=archive_generator.ArchiveFormat.ZIP,
      )

    with zipfile.ZipFile(fd_path) as zip_fd:
      archive_path = f"test_prefix/{self.client_id}/fs/os/foo/bar/large.bin"
      self.assertEqual(zip_fd.read(archive_path), content)

      manifest = yaml.safe_load(zip_fd.read("test_prefix/MANIFEST"))
      self.assertEqual(manifest["archived_files"], 1)
      self.assertEqual(manifest["failed_files"], 0)

  def testCorrectlyAccountsForFailedFiles(self):
    self._InitializeFiles()

    with mock.patch.object(
        file_store, "StreamFilesChunks", side_effect=Exception("foobar")
    ):
      with self.assertRaises(Exception) as context:
        self._GenerateArchive(
            self.flow_results,
            archive_format=archive_generator.ArchiveFormat.ZIP,
        )
      self.assertEqual(str(context.exception), "foobar")

  def testNotFoundFilesProduceWarning(self):
    self._InitializeFiles()
    flow_results = list(self.flow_results)

    flow_result = flows_pb2.FlowResult()
    flow_result.client_id = self.client_id
    flow_result.payload.Pack(
        jobs_pb2.StatEntry(
            pathspec=jobs_pb2.PathSpec(
                path="foo/bar/notfound", pathtype=jobs_pb2.PathSpec.PathType.OS
            )
        )
    )
    flow_results.append(flow_result)

    fd_path = self._GenerateArchive(
        flow_results,
        archive_format=archive_generator.ArchiveFormat.ZIP,
    )

    zip_fd = zipfile.ZipFile(fd_path)
    yaml_str = zip_fd.read("test_prefix/MANIFEST")
    manifest = yaml.safe_load(yaml_str)
    self.assertEqual(
        manifest,
        {
            "description": "Test description",
            "processed_files": 3,
            "archived_files": 2,
            "ignored_files": 0,
            "failed_files": 0,
        },
    )
    self.assertIn(
        archive_generator.CollectionArchiveGenerator.FILES_SKIPPED_WARNING,
        yaml_str,
    )

  def testIgnoresFilesNotMatchingPredicate(self):
    self._InitializeFiles()

    def predicate(pathspec: db.ClientPath) -> bool:
      return os.path.basename(pathspec.Path()).startswith("hello")

    fd_path = self._GenerateArchive(
        self.flow_results,
        predicate=predicate,
        archive_format=archive_generator.ArchiveFormat.ZIP,
    )

    zip_fd = zipfile.ZipFile(fd_path)
    names = sorted(zip_fd.namelist())

    # The archive is expected to contain 1 file contents blob, 1 client info and
    # a manifest.
    self.assertLen(names, 3)

    manifest = yaml.safe_load(zip_fd.read("test_prefix/MANIFEST"))
    self.assertEqual(
        manifest,
        {
            "description": "Test description",
            "processed_files": 2,
            "archived_files": 1,
            "ignored_files": 1,
            "failed_files": 0,
            "ignored_files_list": [
                "aff4:/%s/fs/os/foo/bar/中国新闻网新闻中.txt" % self.client_id
            ],
        },
    )


class FlowArchiveGeneratorTest(test_lib.GRRBaseTest):
  """Test for CollectionArchiveGenerator."""

  def _GenerateArchive(self, generator: Iterable[bytes]) -> str:
    fd_path = os.path.join(self.temp_dir, "archive")
    with open(fd_path, "wb") as out_fd:
      for chunk in generator:
        out_fd.write(chunk)

    return fd_path

  def setUp(self):
    super().setUp()

    self.client_id = self.SetupClient(0)
    self.flow_id = flow_test_lib.StartFlow(
        flow_test_lib.DummyFlow, client_id=self.client_id
    )
    self.flow = data_store.REL_DB.ReadFlowObject(self.client_id, self.flow_id)

    self.path1 = db.ClientPath.OS(self.client_id, ["foo", "bar", "hello1.txt"])
    self.path1_content = "hello1".encode("utf-8")
    self.path2 = db.ClientPath.TSK(
        self.client_id, ["foo", "bar", "中国新闻网新闻中.txt"]
    )
    self.path2_content = "hello2".encode("utf-8")

    vfs_test_lib.CreateFile(self.path1, self.path1_content)
    vfs_test_lib.CreateFile(self.path2, self.path2_content)
    path_info = data_store.REL_DB.ReadPathInfo(
        self.client_id, self.path1.path_type, self.path1.components
    )
    path_info.ClearField("timestamp")
    path_info.stat_entry.st_mtime = 1609459201  # 2021-01-01 00:00:01 UTC.
    data_store.REL_DB.WritePathInfos(self.client_id, [path_info])

  def testCreatesZipContainingTwoMappedFilesAndManifest(self):
    generator = archive_generator.FlowArchiveGenerator(
        self.flow, archive_generator.ArchiveFormat.ZIP
    )
    mappings = [
        flow_base.ClientPathArchiveMapping(self.path1, "foo/file"),
        flow_base.ClientPathArchiveMapping(self.path2, "foo/bar/file"),
    ]
    fd_path = self._GenerateArchive(generator.Generate(mappings))

    zip_fd = zipfile.ZipFile(fd_path)
    names = [str(s) for s in sorted(zip_fd.namelist())]

    # Expecting in the archive: 2 files and a manifest.
    self.assertLen(names, 3)

    member = zip_fd.getinfo(os.path.join(generator.prefix, "foo", "file"))
    self.assertEqual(member.date_time, (2021, 1, 1, 0, 0, 0))
    self.assertEqual(
        struct.unpack("<HHBi", member.extra), (0x5455, 5, 1, 1609459201)
    )
    contents = zip_fd.read(os.path.join(generator.prefix, "foo", "file"))
    self.assertEqual(contents, b"hello1")

    contents = zip_fd.read(os.path.join(generator.prefix, "foo", "bar", "file"))
    self.assertEqual(contents, b"hello2")

    manifest = yaml.safe_load(
        zip_fd.read(os.path.join(generator.prefix, "MANIFEST"))
    )
    self.assertCountEqual(
        manifest["processed_files"].items(),
        [
            (self.path1.vfs_path, "foo/file"),
            (self.path2.vfs_path, "foo/bar/file"),
        ],
    )
    self.assertCountEqual(manifest["missing_files"], [])
    self.assertEqual(manifest["client_id"], self.client_id)
    self.assertEqual(manifest["flow_id"], self.flow_id)

  def testCreatesTarContainingTwoMappedFilesAndManifest(self):
    generator = archive_generator.FlowArchiveGenerator(
        self.flow, archive_generator.ArchiveFormat.TAR_GZ
    )
    mappings = [
        flow_base.ClientPathArchiveMapping(self.path1, "foo/file"),
        flow_base.ClientPathArchiveMapping(self.path2, "foo/bar/file"),
    ]
    fd_path = self._GenerateArchive(generator.Generate(mappings))

    with tarfile.open(fd_path, encoding="utf-8") as tar_fd:
      self.assertLen(tar_fd.getnames(), 3)

      self.assertEqual(
          tar_fd.getmember(os.path.join(generator.prefix, "foo", "file")).mtime,
          1609459201,
      )
      file_1_fd = tar_fd.extractfile(
          os.path.join(generator.prefix, "foo", "file")
      )
      assert file_1_fd is not None
      contents = file_1_fd.read()
      self.assertEqual(contents, b"hello1")

      file_2_fd = tar_fd.extractfile(
          os.path.join(generator.prefix, "foo", "bar", "file")
      )
      assert file_2_fd is not None
      contents = file_2_fd.read()
      self.assertEqual(contents, b"hello2")

      manifest_fd = tar_fd.extractfile(
          os.path.join(generator.prefix, "MANIFEST")
      )
      assert manifest_fd is not None
      manifest = yaml.safe_load(manifest_fd.read())
      self.assertCountEqual(
          manifest["processed_files"].items(),
          [
              (self.path1.vfs_path, "foo/file"),
              (self.path2.vfs_path, "foo/bar/file"),
          ],
      )
      self.assertCountEqual(manifest["missing_files"], [])
      self.assertEqual(manifest["client_id"], self.client_id)
      self.assertEqual(manifest["flow_id"], self.flow_id)

  def testCreatesZipContainingFileAboveZip64Limit(self):
    path = db.ClientPath.OS(self.client_id, ["foo", "bar", "large.bin"])
    # Random data is not compressible, so it stays above the limit even when
    # deflated.
    content = random.Random(0).randbytes(4 * _TEST_ZIP64_LIMIT)
    vfs_test_lib.CreateFile(path, content)

    generator = archive_generator.FlowArchiveGenerator(
        self.flow, archive_generator.ArchiveFormat.ZIP
    )
    mappings = [flow_base.ClientPathArchiveMapping(path, "foo/large.bin")]

    # Archiving files above 2 GiB would make the test too slow, so it lowers
    # the limit instead.
    with mock.patch.object(zipfile, "ZIP64_LIMIT", _TEST_ZIP64_LIMIT):
      fd_path = self._GenerateArchive(generator.Generate(mappings))

    with zipfile.ZipFile(fd_path) as zip_fd:
      archived_content = zip_fd.read(
          os.path.join(generator.prefix, "foo", "large.bin")
      )
      self.assertEqual(archived_content, content)

      manifest = yaml.safe_load(
          zip_fd.read(os.path.join(generator.prefix, "MANIFEST"))
      )
      self.assertCountEqual(
          manifest["processed_files"].items(),
          [(path.vfs_path, "foo/large.bin")],
      )
      self.assertCountEqual(manifest["missing_files"], [])

  def testPropagatesStreamingExceptions(self):
    generator = archive_generator.FlowArchiveGenerator(
        self.flow, archive_generator.ArchiveFormat.TAR_GZ
    )
    mappings = [
        flow_base.ClientPathArchiveMapping(self.path1, "foo/file"),
        flow_base.ClientPathArchiveMapping(self.path2, "foo/bar/file"),
    ]

    with mock.patch.object(
        file_store, "StreamFilesChunks", side_effect=Exception("foobar")
    ):
      with self.assertRaises(Exception) as context:
        self._GenerateArchive(generator.Generate(mappings))
      self.assertEqual(str(context.exception), "foobar")

  def testMissingFilesAreListedInManifest(self):
    generator = archive_generator.FlowArchiveGenerator(
        self.flow, archive_generator.ArchiveFormat.ZIP
    )
    mappings = [
        flow_base.ClientPathArchiveMapping(self.path1, "foo/file"),
        flow_base.ClientPathArchiveMapping(
            db.ClientPath.OS(self.client_id, ["non", "existing"]),
            "foo/bar/file",
        ),
    ]
    fd_path = self._GenerateArchive(generator.Generate(mappings))

    zip_fd = zipfile.ZipFile(fd_path)
    names = [str(s) for s in sorted(zip_fd.namelist())]

    # Expecting in the archive: 1 file (the other shouldn't be found)
    # and a manifest.
    self.assertLen(names, 2)

    contents = zip_fd.read(os.path.join(generator.prefix, "foo", "file"))
    self.assertEqual(contents, b"hello1")

    manifest = yaml.safe_load(
        zip_fd.read(os.path.join(generator.prefix, "MANIFEST"))
    )
    self.assertCountEqual(
        manifest["processed_files"].items(), [(self.path1.vfs_path, "foo/file")]
    )
    self.assertCountEqual(manifest["missing_files"], ["fs/os/non/existing"])


def main(argv: Sequence[str]) -> None:
  test_lib.main(argv)


if __name__ == "__main__":
  app.run(main)
