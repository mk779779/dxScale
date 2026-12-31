"""Offline release bundle tests using a minimal synthetic OCI archive."""

from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import tarfile
from tempfile import TemporaryDirectory
import unittest

from release_engine import CONFIG, MANIFEST, METADATA, NOTICES, SOURCE_URL
from release_engine import (
    hash_file,
    inspect_archive,
    stage_release_context,
    verify_release,
    write_json,
)
from stage_context import git, head


class ReleaseVerificationTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)

    def make_release(self, *, corrupt_layer=False):
        blobs = {}

        def blob(content, media_type):
            digest = sha256(content).hexdigest()
            blobs[f"blobs/sha256/{digest}"] = content
            return {"digest": f"sha256:{digest}", "size": len(content), "mediaType": media_type}

        version = "0.1.0"
        revision = "a" * 40
        epoch = 1704067200
        config = {
            "architecture": "amd64",
            "os": "linux",
            "created": "2024-01-01T00:00:00Z",
            "config": {"Labels": {
                "org.opencontainers.image.source": SOURCE_URL,
                "org.opencontainers.image.version": version,
                "org.opencontainers.image.revision": revision,
            }},
        }
        layer = blob(b"synthetic-layer", "application/vnd.oci.image.layer.v1.tar+gzip")
        manifest = {
            "schemaVersion": 2,
            "mediaType": MANIFEST,
            "config": blob(json.dumps(config).encode(), CONFIG),
            "layers": [layer],
        }
        image = blob(json.dumps(manifest).encode(), MANIFEST)
        blobs["oci-layout"] = b'{"imageLayoutVersion":"1.0.0"}'
        blobs["index.json"] = json.dumps({"schemaVersion": 2, "manifests": [image]}).encode()
        if corrupt_layer:
            blobs["blobs/sha256/" + layer["digest"].removeprefix("sha256:")] = b"invalid-content"

        archive = self.directory / "engine.oci.tar"
        with tarfile.open(archive, "w") as bundle:
            for name, content in blobs.items():
                entry = tarfile.TarInfo(name)
                entry.size = len(content)
                bundle.addfile(entry, BytesIO(content))

        if corrupt_layer:
            return archive

        actual, _ = inspect_archive(archive)
        for name in METADATA:
            write_json(self.directory / name, {})
        write_json(self.directory / "release.json", {
            "schema_version": 1,
            "version": version,
            "source": {"repository": SOURCE_URL, "revision": revision, "date_epoch": epoch},
            "image": actual,
            "metadata": {name: hash_file(self.directory / name) for name in METADATA},
            "reproducibility": {"second_digest": image["digest"]},
        })
        return image["digest"], manifest["config"]["digest"]

    def test_manifest_is_release_identity(self):
        digest, config = self.make_release()
        actual = verify_release(self.directory, digest)
        self.assertEqual(actual["digest"], digest)
        self.assertEqual(actual["config_digest"], config)
        self.assertNotEqual(actual["archive_sha256"], digest)

    def test_rejects_corrupt_blob(self):
        with self.assertRaisesRegex(ValueError, "Invalid OCI blob"):
            inspect_archive(self.make_release(corrupt_layer=True))

    def test_rejects_wrong_expected_digest(self):
        self.make_release()
        with self.assertRaisesRegex(ValueError, "does not match expected digest"):
            verify_release(self.directory, "sha256:" + "0" * 64)

    def test_rejects_modified_metadata(self):
        digest, _ = self.make_release()
        write_json(self.directory / "migrations.json", {"heads": ["forged"]})
        with self.assertRaisesRegex(ValueError, "Metadata checksum differs"):
            verify_release(self.directory, digest)

    def test_context_uses_committed_notice_bytes(self):
        context = self.directory / "context"
        revision = head()
        epoch = 1704067200
        digests = stage_release_context(context, revision, epoch)
        self.assertEqual(set(digests), set(NOTICES))
        for name in NOTICES:
            path = context / "release-licenses" / name
            content = git("show", f"{revision}:{name}")
            self.assertEqual(path.read_bytes(), content)
            self.assertEqual(digests[name], "sha256:" + sha256(content).hexdigest())
            self.assertEqual(path.stat().st_mtime, epoch)


if __name__ == "__main__":
    unittest.main()
