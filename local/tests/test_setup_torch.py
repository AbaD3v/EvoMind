import hashlib
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from zipfile import ZipFile

from deploy import setup_torch


def wheel_bytes(directory):
    fixture = directory / "fixture.zip"
    with ZipFile(fixture, "w") as archive:
        archive.writestr("torch/__init__.py", "# fixture")
    return fixture.read_bytes()


class SetupTorchTests(unittest.TestCase):
    def test_uses_completed_partial_only_after_verifying_its_digest(self):
        with tempfile.TemporaryDirectory() as name:
            directory = Path(name)
            wheel = directory / setup_torch.WHEEL_NAME
            complete = wheel_bytes(directory)
            wheel.with_suffix(".whl.part").write_bytes(complete)
            digest = hashlib.sha256(complete).hexdigest()

            with (patch.object(setup_torch, "WHEEL_SHA256", digest),
                  patch.object(setup_torch.subprocess, "run") as curl):
                setup_torch.download_wheel(wheel)

            self.assertEqual(wheel.read_bytes(), complete)
            self.assertFalse(wheel.with_suffix(".whl.part").exists())
            curl.assert_not_called()

    def test_starts_over_if_server_rejects_partial_file(self):
        # A 416 response can look like success to curl while leaving the partial file untouched.
        for resume_code in (33, 0):
            with self.subTest(resume_code=resume_code), tempfile.TemporaryDirectory() as name:
                directory = Path(name)
                wheel = directory / setup_torch.WHEEL_NAME
                partial = wheel.with_suffix(".whl.part")
                partial.write_bytes(b"incomplete wheel")
                complete = wheel_bytes(directory)
                digest = hashlib.sha256(complete).hexdigest()
                attempts = []

                def curl(arguments):
                    destination = Path(arguments[arguments.index("--output") + 1])
                    attempts.append(destination.exists())
                    if destination.exists():
                        return SimpleNamespace(returncode=resume_code)
                    destination.write_bytes(complete)
                    return SimpleNamespace(returncode=0)

                with (patch.object(setup_torch, "WHEEL_SHA256", digest),
                      patch.object(setup_torch.subprocess, "run", side_effect=curl),
                      patch.object(setup_torch.time, "sleep")):
                    setup_torch.download_wheel(wheel)

                self.assertEqual(attempts, [True, False])
                self.assertEqual(wheel.read_bytes(), complete)
                saved, = directory.glob(f"{partial.name}.saved-*")
                self.assertEqual(saved.read_bytes(), b"incomplete wheel")

    def test_replaces_invalid_cached_wheel_before_installing(self):
        with tempfile.TemporaryDirectory() as name:
            directory = Path(name)
            wheel = directory / setup_torch.WHEEL_NAME
            wheel.write_bytes(b"damaged cache")
            complete = wheel_bytes(directory)
            digest = hashlib.sha256(complete).hexdigest()

            def run(arguments, **options):
                if arguments[0] == "curl.exe":
                    Path(arguments[arguments.index("--output") + 1]).write_bytes(complete)
                    return SimpleNamespace(returncode=0)
                self.assertTrue(options["check"])
                self.assertEqual(Path(arguments[-1]).read_bytes(), complete)

            with (patch.object(setup_torch, "WHEEL_SHA256", digest),
                  patch.object(setup_torch, "version", return_value="other"),
                  patch.object(setup_torch.subprocess, "run", side_effect=run) as commands):
                setup_torch.install_torch(directory)

            self.assertEqual(commands.call_count, 2)
            self.assertFalse(wheel.exists())
            saved, = directory.glob(f"{wheel.name}.saved-*")
            self.assertEqual(saved.read_bytes(), b"damaged cache")

    def test_rejects_a_complete_zip_from_a_different_package(self):
        with tempfile.TemporaryDirectory() as name:
            directory = Path(name)
            wheel = directory / setup_torch.WHEEL_NAME
            complete = wheel_bytes(directory)

            def curl(arguments):
                Path(arguments[arguments.index("--output") + 1]).write_bytes(complete)
                return SimpleNamespace(returncode=0)

            with patch.object(setup_torch.subprocess, "run", side_effect=curl) as commands:
                with self.assertRaisesRegex(RuntimeError, "Контрольная сумма пакета не совпала"):
                    setup_torch.download_wheel(wheel)

            self.assertFalse(wheel.exists())
            commands.assert_called_once()
