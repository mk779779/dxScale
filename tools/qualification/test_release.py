"""Offline guards for digest startup and stopped-state recovery."""

import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from probe import ProbeError
from release import DOCKER, LONG_LIVED, ONE_SHOTS, PARTS, PASSWORDS, Stack, backup, docker_env, restore
from stage_context import head


class ReleaseTest(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.stack = Stack(Path(scratch.name))
        self.stack.project = "dxscale-0123456789"

    def test_compose_parser_resets_inherited_builds(self):
        try:
            subprocess.run([*DOCKER, "compose", "version"], env=docker_env(), check=True,
                           capture_output=True, timeout=10)
        except (FileNotFoundError, subprocess.CalledProcessError):
            self.skipTest("Docker Compose CLI unavailable")
        self.stack.records.mkdir(mode=0o700)
        installation = self.stack.records / "installation.json"
        installation.touch(mode=0o600)
        installation.write_text(json.dumps({"project": self.stack.project,
                                            "passwords": dict.fromkeys(PASSWORDS, "synthetic")}))
        image = "127.0.0.1:55001/engine@sha256:" + "a" * 64
        self.stack.configure(head(), image)
        services = json.loads(self.stack.compose("Resolve test Compose", "config", "--format", "json"))["services"]
        for name in (*LONG_LIVED, *ONE_SHOTS):
            with self.subTest(service=name):
                self.assertEqual(services[name]["image"], image)
                self.assertEqual(services[name]["pull_policy"], "never")
                self.assertFalse(services[name].get("build"))

    def test_start_rejects_unexpected_database_revision(self):
        image = "127.0.0.1:55001/engine@sha256:" + "a" * 64
        image_id = "sha256:" + "b" * 64
        config = {"services": {service: {"image": image} for service in (*LONG_LIVED, *ONE_SHOTS)}}
        self.stack.compose = Mock(side_effect=[json.dumps(config), "", "old_head"])
        self.stack.container = Mock(side_effect=lambda service: service)

        def inspected_container(*args):
            state = "exited" if args[-1] in ONE_SHOTS else "running"
            return f"{image} {image_id} {state} 0"

        with patch("release.docker", side_effect=inspected_container):
            with self.assertRaisesRegex(ProbeError, "Alembic head differs"):
                self.stack.start(image, image_id, "new_head", {"checks": []})

    def test_backup_streams_all_archives_and_restore_requires_empty_volumes(self):
        self.stack.records.mkdir()
        destination = self.stack.directory / "backup"

        def capture_tar(_label, _mount, *args, stdout):
            self.assertEqual(args[args.index("-cpf") + 1], "-")
            stdout.write(b"simulated archive")

        self.stack.helper = Mock(side_effect=capture_tar)
        with patch("release.docker"):
            hashes = backup(self.stack, destination)
        self.assertEqual(set(hashes), {f"{part}.tar" for part in (*PARTS, "worker-state")})
        with patch("release.docker", return_value=self.stack.volume(PARTS[0])) as daemon:
            with self.assertRaisesRegex(ProbeError, "already exist"):
                restore(self.stack, destination, hashes)
            daemon.assert_called_once_with("List volumes before restore", "volume", "ls", "--quiet")
        with patch("release.docker", return_value="") as daemon:
            (destination / "worker-state.tar").write_bytes(b"damaged backup")
            with self.assertRaisesRegex(ProbeError, "Backup hash changed"):
                restore(self.stack, destination, hashes)
            daemon.assert_called_once()
