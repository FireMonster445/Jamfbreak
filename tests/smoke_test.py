"""
Self-test for Jamfbreak.

Tests the RodoExploit pipeline's Manifest.plist editing and validation
logic — the core safety-critical code path that must not produce a
corrupt backup (which could cause issues after restore).
"""

from __future__ import annotations

import shutil
import sqlite3
import struct
import sys
import tempfile
import unittest
import plistlib
from contextlib import closing
from pathlib import Path
from unittest import mock

from jamfbreak import device, rodo_pipeline, runtime_paths
from jamfbreak.gui_html import HTML
from scripts import check_public_tree


def _make_test_manifest(serial: str = "PLACEHOLDER_SN",
                        udid: str = "PLACEHOLDER_UDID") -> bytes:
    """Create a Manifest.plist with placeholder values."""
    data = {
        "SerialNumber": serial,
        "UniqueDeviceID": udid,
        "ProductType": "iPad13,8",
        "BuildVersion": "22B5075a",
        "BackupKeyBag": b"\x00" * 64,
        "Lockdown": {
            "DeviceName": "Test iPad",
            "ProductVersion": "18.2",
        },
    }
    return plistlib.dumps(data, fmt=plistlib.FMT_BINARY)


def _write_valid_backup(
    directory: str | Path,
    *,
    manifest: bytes | None = None,
    snapshot_state: str = "finished",
    product_version: str = "18.2",
    product_type: str = "iPad13,8",
) -> Path:
    bdir = Path(directory)
    bdir.mkdir(parents=True, exist_ok=True)
    (bdir / "Manifest.plist").write_bytes(manifest or _make_test_manifest())
    (bdir / "Info.plist").write_bytes(
        plistlib.dumps(
            {
                "Product Version": product_version,
                "Product Type": product_type,
                "Target Identifier": bdir.name,
            },
            fmt=plistlib.FMT_BINARY,
        )
    )
    (bdir / "Status.plist").write_bytes(
        plistlib.dumps(
            {"SnapshotState": snapshot_state}, fmt=plistlib.FMT_BINARY
        )
    )
    (bdir / "Manifest.mbdb").write_bytes(b"mbdb\x05\x00test-record")
    return bdir


def _device_info(**changes) -> device.DeviceInfo:
    values = {
        "udid": "00008101-00012345ABCDEF",
        "serial": "F1LMLPLKABCDEFG",
        "imei": "",
        "build_version": "22B5075a",
        "product_version": "18.2",
        "product_type": "iPad13,8",
        "activation_state": "Activated",
        "name": "Test iPad",
    }
    values.update(changes)
    return device.DeviceInfo(**values)


class EditManifestTest(unittest.TestCase):
    def test_edit_injects_serial_and_udid(self):
        with tempfile.TemporaryDirectory() as d:
            mpath = Path(d) / "Manifest.plist"
            mpath.write_bytes(_make_test_manifest())

            rodo_pipeline.edit_manifest_plist(
                mpath, serial="F1LMLPLKABCDEFG", udid="00008101-00012345ABCDEF"
            )

            with open(mpath, "rb") as f:
                edited = plistlib.load(f)

            self.assertEqual(edited["SerialNumber"], "F1LMLPLKABCDEFG")
            self.assertEqual(edited["UniqueDeviceID"], "00008101-00012345ABCDEF")
            self.assertEqual(edited["ProductType"], "iPad13,8")
            self.assertEqual(edited["BuildVersion"], "22B5075a")

    def test_edit_preserves_nested_keys(self):
        with tempfile.TemporaryDirectory() as d:
            mpath = Path(d) / "Manifest.plist"
            mpath.write_bytes(_make_test_manifest())

            rodo_pipeline.edit_manifest_plist(
                mpath, serial="NEWSN", udid="NEWUDID"
            )

            with open(mpath, "rb") as f:
                edited = plistlib.load(f)

            self.assertEqual(edited["Lockdown"]["DeviceName"], "Test iPad")
            self.assertEqual(edited["Lockdown"]["ProductVersion"], "18.2")

    def test_edit_raises_on_missing_serial_key(self):
        with tempfile.TemporaryDirectory() as d:
            mpath = Path(d) / "Manifest.plist"
            data = {"UniqueDeviceID": "X", "ProductType": "iPad13,8"}
            mpath.write_bytes(plistlib.dumps(data, fmt=plistlib.FMT_BINARY))

            with self.assertRaises(rodo_pipeline.BackupValidationError):
                rodo_pipeline.edit_manifest_plist(mpath, serial="S", udid="U")

    def test_edit_raises_on_missing_udid_key(self):
        with tempfile.TemporaryDirectory() as d:
            mpath = Path(d) / "Manifest.plist"
            data = {"SerialNumber": "X", "ProductType": "iPad13,8"}
            mpath.write_bytes(plistlib.dumps(data, fmt=plistlib.FMT_BINARY))

            with self.assertRaises(rodo_pipeline.BackupValidationError):
                rodo_pipeline.edit_manifest_plist(mpath, serial="S", udid="U")

    def test_edit_raises_on_corrupt_plist(self):
        with tempfile.TemporaryDirectory() as d:
            mpath = Path(d) / "Manifest.plist"
            mpath.write_bytes(b"this is not a plist")

            with self.assertRaises(Exception):
                rodo_pipeline.edit_manifest_plist(mpath, serial="S", udid="U")

    def test_edit_rejects_ambiguous_duplicate_identity_keys(self):
        with tempfile.TemporaryDirectory() as d:
            mpath = Path(d) / "Manifest.plist"
            data = {
                "SerialNumber": "FIRST",
                "Nested": {"SerialNumber": "SECOND"},
                "UniqueDeviceID": "U",
            }
            original = plistlib.dumps(data, fmt=plistlib.FMT_BINARY)
            mpath.write_bytes(original)

            with self.assertRaises(rodo_pipeline.BackupValidationError):
                rodo_pipeline.edit_manifest_plist(mpath, serial="S", udid="U")

            self.assertEqual(mpath.read_bytes(), original)

    def test_edit_rejects_invalid_udid_without_changing_file(self):
        with tempfile.TemporaryDirectory() as d:
            mpath = Path(d) / "Manifest.plist"
            original = _make_test_manifest()
            mpath.write_bytes(original)
            with self.assertRaises(rodo_pipeline.BackupValidationError):
                rodo_pipeline.edit_manifest_plist(
                    mpath, serial="SERIAL", udid="bad\nvalue"
                )
            self.assertEqual(mpath.read_bytes(), original)


class ValidateBackupTest(unittest.TestCase):
    def _noop_log(self, text, kind, tag):
        pass

    def test_validates_good_backup(self):
        with tempfile.TemporaryDirectory() as d:
            _write_valid_backup(d)
            rodo_pipeline._validate_backup_folder(Path(d), self._noop_log)

    def test_fails_on_missing_manifest(self):
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(rodo_pipeline.BackupValidationError):
                rodo_pipeline._validate_backup_folder(Path(d), self._noop_log)

    def test_fails_on_corrupt_manifest(self):
        with tempfile.TemporaryDirectory() as d:
            _write_valid_backup(d)
            mpath = Path(d) / "Manifest.plist"
            mpath.write_bytes(b"not a plist")
            with self.assertRaises(rodo_pipeline.BackupValidationError):
                rodo_pipeline._validate_backup_folder(Path(d), self._noop_log)

    def test_fails_on_missing_serial_key(self):
        with tempfile.TemporaryDirectory() as d:
            data = {"UniqueDeviceID": "X", "ProductType": "iPad"}
            _write_valid_backup(
                d, manifest=plistlib.dumps(data, fmt=plistlib.FMT_BINARY)
            )
            with self.assertRaises(rodo_pipeline.BackupValidationError):
                rodo_pipeline._validate_backup_folder(Path(d), self._noop_log)

    def test_fails_on_missing_status(self):
        with tempfile.TemporaryDirectory() as d:
            _write_valid_backup(d)
            (Path(d) / "Status.plist").unlink()
            with self.assertRaises(rodo_pipeline.BackupValidationError):
                rodo_pipeline._validate_backup_folder(Path(d), self._noop_log)

    def test_fails_on_unfinished_backup(self):
        with tempfile.TemporaryDirectory() as d:
            _write_valid_backup(d, snapshot_state="failed")
            with self.assertRaises(rodo_pipeline.BackupValidationError):
                rodo_pipeline._validate_backup_folder(Path(d), self._noop_log)

    def test_fails_on_missing_payload_index(self):
        with tempfile.TemporaryDirectory() as d:
            _write_valid_backup(d)
            (Path(d) / "Manifest.mbdb").unlink()
            with self.assertRaises(rodo_pipeline.BackupValidationError):
                rodo_pipeline._validate_backup_folder(Path(d), self._noop_log)

    def test_fails_on_encrypted_backup(self):
        with tempfile.TemporaryDirectory() as d:
            data = plistlib.loads(_make_test_manifest())
            data["IsEncrypted"] = True
            _write_valid_backup(
                d, manifest=plistlib.dumps(data, fmt=plistlib.FMT_BINARY)
            )
            with self.assertRaises(rodo_pipeline.BackupValidationError):
                rodo_pipeline._validate_backup_folder(Path(d), self._noop_log)

    def test_fails_when_source_identifier_does_not_match_folder(self):
        with tempfile.TemporaryDirectory() as d:
            _write_valid_backup(d)
            info_path = Path(d) / "Info.plist"
            info = plistlib.loads(info_path.read_bytes())
            info["Target Identifier"] = "OTHER-SOURCE"
            info_path.write_bytes(plistlib.dumps(info, fmt=plistlib.FMT_BINARY))
            with self.assertRaises(rodo_pipeline.BackupValidationError):
                rodo_pipeline._validate_backup_folder(Path(d), self._noop_log)

    def test_validates_nonempty_sqlite_payload_index(self):
        with tempfile.TemporaryDirectory() as d:
            _write_valid_backup(d)
            (Path(d) / "Manifest.mbdb").unlink()
            with closing(sqlite3.connect(Path(d) / "Manifest.db")) as connection:
                connection.execute("CREATE TABLE Files (fileID TEXT)")
                connection.execute("INSERT INTO Files VALUES ('abc')")
                connection.commit()
            rodo_pipeline._validate_backup_folder(Path(d), self._noop_log)

    def test_fails_on_empty_sqlite_payload_index(self):
        with tempfile.TemporaryDirectory() as d:
            _write_valid_backup(d)
            (Path(d) / "Manifest.mbdb").unlink()
            with closing(sqlite3.connect(Path(d) / "Manifest.db")) as connection:
                connection.execute("CREATE TABLE Files (fileID TEXT)")
                connection.commit()
            with self.assertRaises(rodo_pipeline.BackupValidationError):
                rodo_pipeline._validate_backup_folder(Path(d), self._noop_log)

    def test_rejects_oversized_plist_before_parsing(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "Manifest.plist"
            with open(path, "wb") as handle:
                handle.truncate(rodo_pipeline.MAX_PLIST_BYTES + 1)
            with self.assertRaises(rodo_pipeline.BackupValidationError):
                rodo_pipeline._load_plist_dict(path)

    def test_rejects_excessive_backup_file_count(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "one").write_bytes(b"1")
            (root / "two").write_bytes(b"2")
            with mock.patch.object(rodo_pipeline, "MAX_BACKUP_FILES", 1):
                with self.assertRaises(rodo_pipeline.BackupValidationError):
                    rodo_pipeline._validate_backup_tree(root)

    def test_rejects_excessive_nested_depth(self):
        nested = "value"
        for _ in range(rodo_pipeline.MAX_NESTED_DEPTH + 1):
            nested = {"nested": nested}
        with self.assertRaises(rodo_pipeline.BackupValidationError):
            list(rodo_pipeline._walk_nested(nested))


class VerifyEditTest(unittest.TestCase):
    def _noop_log(self, text, kind, tag):
        pass

    def test_verify_confirms_correct_values(self):
        with tempfile.TemporaryDirectory() as d:
            mpath = Path(d) / "Manifest.plist"
            mpath.write_bytes(_make_test_manifest())
            rodo_pipeline.edit_manifest_plist(
                mpath, serial="VERIFY_SN", udid="VERIFY-UDID"
            )
            rodo_pipeline._verify_manifest_edit(
                mpath, serial="VERIFY_SN", udid="VERIFY-UDID", log=self._noop_log
            )

    def test_verify_fails_on_wrong_serial(self):
        with tempfile.TemporaryDirectory() as d:
            mpath = Path(d) / "Manifest.plist"
            mpath.write_bytes(_make_test_manifest())
            rodo_pipeline.edit_manifest_plist(
                mpath, serial="CORRECT_SN", udid="CORRECT-UDID"
            )
            with self.assertRaises(rodo_pipeline.BackupValidationError):
                rodo_pipeline._verify_manifest_edit(
                    mpath, serial="WRONG_SN", udid="CORRECT-UDID", log=self._noop_log
                )


class CompatibilityTest(unittest.TestCase):
    def _noop_log(self, text, kind, tag):
        pass

    def test_rejects_backup_from_newer_ios(self):
        with tempfile.TemporaryDirectory() as d:
            bdir = _write_valid_backup(d, product_version="19.0")
            with self.assertRaises(rodo_pipeline.BackupValidationError):
                rodo_pipeline._validate_backup_compatibility(
                    bdir, _device_info(product_version="18.2"), self._noop_log
                )

    def test_cross_model_backup_emits_visible_warning(self):
        logs = []
        with tempfile.TemporaryDirectory() as d:
            bdir = _write_valid_backup(d, product_type="iPhone3,1")
            rodo_pipeline._validate_backup_compatibility(
                bdir,
                _device_info(product_type="iPad13,1"),
                lambda text, *_: logs.append(text),
            )
        self.assertTrue(any("Cross-model restore" in line for line in logs))

    def test_modern_ipad_backup_threshold(self):
        self.assertFalse(
            rodo_pipeline._requires_ios26_ipad_backup(
                _device_info(product_version="26.6.1")
            )
        )
        self.assertTrue(
            rodo_pipeline._requires_ios26_ipad_backup(
                _device_info(product_version="26.6.2")
            )
        )
        self.assertTrue(
            rodo_pipeline._requires_ios26_ipad_backup(
                _device_info(product_version="27.0")
            )
        )
        self.assertFalse(
            rodo_pipeline._requires_ios26_ipad_backup(
                _device_info(product_version="27.0", product_type="iPhone18,1")
            )
        )

    def test_modern_iphone_routing_includes_upper_bound(self):
        # Below the window: legacy donor for both classes.
        self.assertFalse(
            rodo_pipeline._requires_ios26_iphone_backup(
                _device_info(product_version="18.2", product_type="iPhone18,1")
            )
        )
        # Inside the window: every device class uses a 2026 donor.
        self.assertTrue(
            rodo_pipeline._requires_ios26_iphone_backup(
                _device_info(product_version="26.6.2", product_type="iPhone18,1")
            )
        )
        self.assertTrue(
            rodo_pipeline._requires_ios26_iphone_backup(
                _device_info(product_version="27.2", product_type="iPhone18,1")
            )
        )
        self.assertFalse(
            rodo_pipeline._requires_ios26_iphone_backup(
                _device_info(product_version="27.2", product_type="iPad13,8")
            )
        )
        # Above the window: the modern path no longer applies.
        self.assertFalse(
            rodo_pipeline._requires_ios26_iphone_backup(
                _device_info(product_version="27.2.1", product_type="iPhone18,1")
            )
        )
        self.assertFalse(
            rodo_pipeline._requires_ios26_ipad_backup(
                _device_info(product_version="27.2.1")
            )
        )

    def test_ios_above_window_is_flagged_unsupported(self):
        self.assertFalse(
            rodo_pipeline._exceeds_supported_ios(
                _device_info(product_version="27.2")
            )
        )
        # Both "27.2" and "27.2.0" spellings stay inside the window.
        self.assertFalse(
            rodo_pipeline._exceeds_supported_ios(
                _device_info(product_version="27.2.0")
            )
        )
        self.assertTrue(
            rodo_pipeline._exceeds_supported_ios(
                _device_info(product_version="27.2.1")
            )
        )
        self.assertTrue(
            rodo_pipeline._exceeds_supported_ios(
                _device_info(product_version="28.0")
            )
        )
        self.assertFalse(
            rodo_pipeline._exceeds_supported_ios(
                _device_info(product_version="18.2")
            )
        )


class RestoreCommandTest(unittest.TestCase):
    def test_helper_resolution_is_limited_to_explicit_bin_folder(self):
        with tempfile.TemporaryDirectory() as d:
            helper = Path(d) / "ideviceinfo.exe"
            helper.write_bytes(b"test")
            with mock.patch("jamfbreak.device.asset_dir", return_value=Path(d)):
                self.assertEqual(
                    Path(device._bin("ideviceinfo.exe")), helper.resolve()
                )
        with self.assertRaises(device.DeviceError):
            device._bin(r"..\ideviceinfo.exe")

    def test_background_helpers_do_not_open_console_windows(self):
        completed = mock.Mock(returncode=0, stdout=b"value\n", stderr=b"")
        with mock.patch(
            "jamfbreak.device.subprocess.run", return_value=completed
        ) as run:
            self.assertEqual(
                device._run("ideviceinfo.exe", ["-k", "DeviceName"]),
                "value",
            )

        self.assertEqual(
            run.call_args.kwargs["creationflags"],
            device.subprocess_creation_flags(),
        )
        if device.os.name == "nt":
            self.assertNotEqual(run.call_args.kwargs["creationflags"], 0)

    def test_command_has_only_the_safe_restore_shape(self):
        command = device.build_restore_command(
            "idevicebackup2.exe",
            r"C:\backups",
            "TARGET-UDID",
            source_udid="SOURCE-UDID",
        )
        self.assertEqual(
            command,
            [
                "idevicebackup2.exe",
                "--udid",
                "TARGET-UDID",
                "--source",
                "SOURCE-UDID",
                "restore",
                "--system",
                "--settings",
                "--skip-apps",
                "--no-reboot",
                r"C:\backups",
            ],
        )
        self.assertNotIn("--full", command)
        self.assertNotIn("--remove", command)

    def test_binary_preflight_rejects_missing_safety_flags(self):
        completed = mock.Mock(stdout=b"--system --settings --udid --source")
        with mock.patch("jamfbreak.device.subprocess.run", return_value=completed):
            with self.assertRaises(device.DeviceError):
                device.validate_restore_tool("idevicebackup2.exe")

    def test_restore_streams_native_output_to_caller(self):
        class FakeProcess:
            def __init__(self):
                self.stdout = mock.Mock()
                self.stdout.__iter__ = mock.Mock(
                    return_value=iter(["Starting restore\n", "Restore complete\n"])
                )

            def wait(self):
                return 0

        with tempfile.TemporaryDirectory() as d:
            source = Path(d) / "SOURCE-UDID"
            source.mkdir()
            for name in ("Info.plist", "Manifest.plist", "Status.plist"):
                (source / name).write_bytes(b"present")
            output = []
            with (
                mock.patch("jamfbreak.device._bin", return_value="idevicebackup2.exe"),
                mock.patch("jamfbreak.device.validate_restore_tool"),
                mock.patch("jamfbreak.device.subprocess.Popen", return_value=FakeProcess()) as popen,
            ):
                rc = device.restore_backup(
                    d,
                    "TARGET-UDID",
                    source_udid="SOURCE-UDID",
                    output_fn=output.append,
                )

        self.assertEqual(rc, 0)
        self.assertTrue(any("Starting restore" in line for line in output))
        self.assertTrue(any("Restore complete" in line for line in output))
        self.assertEqual(popen.call_args.kwargs["stderr"], device.subprocess.STDOUT)


class PipelineSafetyTest(unittest.TestCase):
    def test_modern_ipad_automatically_uses_dedicated_backup(self):
        with tempfile.TemporaryDirectory() as d:
            modern = _write_valid_backup(
                Path(d) / "MODERN-SOURCE",
                product_version="26.6.2",
            )
            info = _device_info(product_version="27.0")
            with (
                mock.patch(
                    "jamfbreak.rodo_pipeline.device.get_device_info",
                    side_effect=[info, info],
                ),
                mock.patch(
                    "jamfbreak.rodo_pipeline.find_ios26_ipad_backup_dir",
                    return_value=modern,
                ) as find_modern,
                mock.patch(
                    "jamfbreak.rodo_pipeline.find_backup_dir"
                ) as find_legacy,
                mock.patch(
                    "jamfbreak.rodo_pipeline.device.restore_backup",
                    return_value=0,
                ) as restore,
            ):
                result = rodo_pipeline.run_rodo_pipeline(
                    lambda *_: None,
                    no_reboot=True,
                )

        self.assertEqual(result.exit_code, 0)
        self.assertEqual(result.backup_dir, str(modern))
        find_modern.assert_called_once_with()
        find_legacy.assert_not_called()
        restore.assert_called_once()

    def test_modern_iphone_automatically_uses_dedicated_backup(self):
        with tempfile.TemporaryDirectory() as d:
            modern = _write_valid_backup(
                Path(d) / "MODERN-IPHONE-SOURCE",
                product_version="26.6.2",
                product_type="iPhone18,1",
            )
            info = _device_info(
                product_version="26.6.2", product_type="iPhone18,1"
            )
            with (
                mock.patch(
                    "jamfbreak.rodo_pipeline.device.get_device_info",
                    side_effect=[info, info],
                ),
                mock.patch(
                    "jamfbreak.rodo_pipeline.find_ios26_iphone_backup_dir",
                    return_value=modern,
                ) as find_modern,
                mock.patch(
                    "jamfbreak.rodo_pipeline.find_ios26_ipad_backup_dir"
                ) as find_ipad,
                mock.patch(
                    "jamfbreak.rodo_pipeline.find_backup_dir"
                ) as find_legacy,
                mock.patch(
                    "jamfbreak.rodo_pipeline.device.restore_backup",
                    return_value=0,
                ) as restore,
            ):
                result = rodo_pipeline.run_rodo_pipeline(
                    lambda *_: None,
                    no_reboot=True,
                )

        self.assertEqual(result.exit_code, 0)
        self.assertEqual(result.backup_dir, str(modern))
        find_modern.assert_called_once_with()
        find_ipad.assert_not_called()
        find_legacy.assert_not_called()
        restore.assert_called_once()

    def test_ios_27_2_iphone_uses_modern_donor(self):
        """The extended 26.6.2-27.2 window still routes to the 2026 donors."""
        with tempfile.TemporaryDirectory() as d:
            modern = _write_valid_backup(
                Path(d) / "MODERN-IPHONE-SOURCE",
                product_version="26.6.2",
                product_type="iPhone13,2",
            )
            info = _device_info(
                product_version="27.2", product_type="iPhone13,2"
            )
            with (
                mock.patch(
                    "jamfbreak.rodo_pipeline.device.get_device_info",
                    side_effect=[info, info],
                ),
                mock.patch(
                    "jamfbreak.rodo_pipeline.find_ios26_iphone_backup_dir",
                    return_value=modern,
                ) as find_modern,
                mock.patch(
                    "jamfbreak.rodo_pipeline.find_ios26_ipad_backup_dir"
                ) as find_ipad,
                mock.patch(
                    "jamfbreak.rodo_pipeline.device.restore_backup",
                    return_value=0,
                ) as restore,
            ):
                result = rodo_pipeline.run_rodo_pipeline(
                    lambda *_: None, no_reboot=True
                )

        self.assertEqual(result.exit_code, 0)
        self.assertEqual(result.backup_dir, str(modern))
        find_modern.assert_called_once_with()
        find_ipad.assert_not_called()
        restore.assert_called_once()

    def test_ios_above_supported_window_refuses_before_any_device_action(self):
        logs = []

        def log(text, kind, tag):
            logs.append(text)

        info = _device_info(product_version="27.2.1")
        with (
            mock.patch(
                "jamfbreak.rodo_pipeline.device.get_device_info",
                side_effect=[info],
            ),
            mock.patch(
                "jamfbreak.rodo_pipeline.device.restore_backup"
            ) as restore,
            mock.patch("jamfbreak.rodo_pipeline.find_backup_dir") as find_legacy,
            mock.patch(
                "jamfbreak.rodo_pipeline.find_ios26_iphone_backup_dir"
            ) as find_iphone,
            mock.patch(
                "jamfbreak.rodo_pipeline.find_ios26_ipad_backup_dir"
            ) as find_ipad,
        ):
            result = rodo_pipeline.run_rodo_pipeline(log,)

        self.assertEqual(result.exit_code, 6)
        self.assertIn("27.2", result.error)
        restore.assert_not_called()
        find_legacy.assert_not_called()
        find_iphone.assert_not_called()
        find_ipad.assert_not_called()
        self.assertTrue(
            any("device is untouched" in line for line in logs)
        )

    def test_failed_restore_never_reboots_and_reports_uncertain_state(self):
        logs = []

        def log(text, kind, tag):
            logs.append(text)

        with tempfile.TemporaryDirectory() as d:
            bdir = _write_valid_backup(Path(d) / "SOURCE-UDID")
            original_manifest = (bdir / "Manifest.plist").read_bytes()
            info = _device_info()
            with (
                mock.patch(
                    "jamfbreak.rodo_pipeline.device.get_device_info",
                    side_effect=[info, info],
                ),
                mock.patch(
                    "jamfbreak.rodo_pipeline.device.restore_backup",
                    return_value=7,
                ) as restore,
                mock.patch("jamfbreak.rodo_pipeline.subprocess.run") as reboot,
            ):
                result = rodo_pipeline.run_rodo_pipeline(
                    log, backup_dir=str(bdir)
                )

            self.assertEqual(result.exit_code, 3)
            self.assertIn("uncertain", result.error)
            restore.assert_called_once()
            reboot.assert_not_called()
            self.assertEqual((bdir / "Manifest.plist").read_bytes(), original_manifest)
            self.assertTrue(any("will NOT reboot" in line for line in logs))

    def test_identity_change_aborts_before_restore(self):
        with tempfile.TemporaryDirectory() as d:
            bdir = _write_valid_backup(Path(d) / "SOURCE-UDID")
            first = _device_info()
            changed = _device_info(serial="DIFFERENT-SERIAL")
            with (
                mock.patch(
                    "jamfbreak.rodo_pipeline.device.get_device_info",
                    side_effect=[first, changed],
                ),
                mock.patch(
                    "jamfbreak.rodo_pipeline.device.restore_backup"
                ) as restore,
            ):
                result = rodo_pipeline.run_rodo_pipeline(
                    lambda *_: None, backup_dir=str(bdir)
                )
            self.assertEqual(result.exit_code, 5)
            restore.assert_not_called()

    def test_success_reboots_only_after_zero_exit(self):
        with tempfile.TemporaryDirectory() as d:
            bdir = _write_valid_backup(Path(d) / "SOURCE-UDID")
            info = _device_info()
            reboot_result = mock.Mock(returncode=0)
            with (
                mock.patch(
                    "jamfbreak.rodo_pipeline.device.get_device_info",
                    side_effect=[info, info],
                ),
                mock.patch(
                    "jamfbreak.rodo_pipeline.device.restore_backup",
                    return_value=0,
                ),
                mock.patch(
                    "jamfbreak.rodo_pipeline.device._bin",
                    return_value="idevicerestart.exe",
                ),
                mock.patch(
                    "jamfbreak.device.subprocess.run",
                    return_value=reboot_result,
                ) as reboot,
            ):
                result = rodo_pipeline.run_rodo_pipeline(
                    lambda *_: None, backup_dir=str(bdir)
                )
            self.assertEqual(result.exit_code, 0)
            reboot.assert_called_once_with(
                ["idevicerestart.exe", "-u", info.udid],
                check=False,
                stdout=device.subprocess.PIPE,
                stderr=device.subprocess.PIPE,
                timeout=30,
                creationflags=device.subprocess_creation_flags(),
            )

    def test_restart_device_reports_acceptance(self):
        info = _device_info()
        with (
            mock.patch(
                "jamfbreak.device._bin", return_value="idevicerestart.exe"
            ),
            mock.patch(
                "jamfbreak.device.subprocess.run",
                return_value=mock.Mock(returncode=0),
            ) as run,
        ):
            self.assertTrue(device.restart_device(info.udid))
        run.assert_called_once_with(
            ["idevicerestart.exe", "-u", info.udid],
            check=False,
            stdout=device.subprocess.PIPE,
            stderr=device.subprocess.PIPE,
            timeout=30,
            creationflags=device.subprocess_creation_flags(),
        )

    def test_restart_device_failure_returns_false(self):
        info = _device_info()
        with (
            mock.patch(
                "jamfbreak.device._bin", return_value="idevicerestart.exe"
            ),
            mock.patch(
                "jamfbreak.device.subprocess.run",
                return_value=mock.Mock(returncode=3),
            ),
        ):
            self.assertFalse(device.restart_device(info.udid))

    def test_restart_device_use_only_after_successful_restore(self):
        """GUI rule: restart_device is only wired to the user prompt which is
        only shown for exit_code == 0. Verify the GUI pipeline runs with
        no_reboot=True and never restarts on a failed restore."""
        logs = []

        def log(text, kind, tag):
            logs.append(text)

        with tempfile.TemporaryDirectory() as d:
            bdir = _write_valid_backup(Path(d) / "SOURCE-UDID")
            info = _device_info()
            with (
                mock.patch(
                    "jamfbreak.rodo_pipeline.device.get_device_info",
                    side_effect=[info, info],
                ),
                mock.patch(
                    "jamfbreak.rodo_pipeline.device.restore_backup",
                    return_value=1,
                ) as restore,
                mock.patch("jamfbreak.device.subprocess.run") as reboot,
            ):
                result = rodo_pipeline.run_rodo_pipeline(
                    log, backup_dir=str(bdir), no_reboot=True
                )
            self.assertEqual(result.exit_code, 3)
            restore.assert_called_once()
            reboot.assert_not_called()
            self.assertTrue(any("will NOT reboot" in line for line in logs))


def _write_manifest_db(
    bdir: Path, entries, *, path_column: str = "relative_path"
) -> None:
    """Create a Manifest.db (SQLite Files index) with the given rows."""
    connection = sqlite3.connect(bdir / "Manifest.db")
    try:
        connection.execute(
            "CREATE TABLE Files ("
            f"fileID TEXT PRIMARY KEY, domain TEXT, {path_column} TEXT)"
        )
        connection.executemany(
            f"INSERT INTO Files (fileID, domain, {path_column}) VALUES (?,?,?)",
            entries,
        )
        connection.commit()
    finally:
        connection.close()


class WallpaperExclusionTest(unittest.TestCase):
    """The donor's wallpaper must never be restored onto the device."""

    def test_wallpaper_entries_removed_normal_entries_kept(self):
        with tempfile.TemporaryDirectory() as d:
            bdir = _write_valid_backup(Path(d) / "SOURCE-UDID")
            _write_manifest_db(
                bdir,
                [
                    ("wpimg0001", "HomeDomain", "Library/Wallpapers/lockup.png"),
                    (
                        "wpstore01",
                        "SysSharedContainerDomain-SystemGroup:com.apple"
                        ".wallpaper.store",
                        "Store/main.store",
                    ),
                    (
                        "photo0001",
                        "CameraRollDomain",
                        "Media/DCIM/IMG_0001.JPG",
                    ),
                    (
                        "prefs0001",
                        "HomeDomain",
                        "Library/Preferences/com.apple.Preferences.plist",
                    ),
                ],
            )
            (bdir / "wpimg0001").write_bytes(b"wallpaper-bytes")
            (bdir / "photo0001").write_bytes(b"photo-bytes")

            info = _device_info()
            logs = []

            def log(text, kind, tag):
                logs.append(text)

            with (
                mock.patch(
                    "jamfbreak.rodo_pipeline.device.get_device_info",
                    side_effect=[info, info],
                ),
                mock.patch(
                    "jamfbreak.rodo_pipeline.device.restore_backup",
                    return_value=0,
                ) as restore,
            ):
                result = rodo_pipeline.run_rodo_pipeline(
                    log,
                    backup_dir=str(bdir),
                    no_reboot=True,
                    keep_backup_copy=True,
                )

            self.assertEqual(result.exit_code, 0)
            restore.assert_called_once()
            self.assertTrue(
                any("Wallpaper excluded from working copy" in line for line in logs)
            )

            retained = next(
                Path(line[len("Patched working copy retained at "):])
                for line in logs
                if line.startswith("Patched working copy retained at ")
            )
            connection = sqlite3.connect(retained / "SOURCE-UDID" / "Manifest.db")
            try:
                remaining = set(
                    connection.execute("SELECT fileID FROM Files").fetchall()
                )
            finally:
                connection.close()
            self.assertEqual(remaining, {("photo0001",), ("prefs0001",)})
            self.assertFalse((retained / "SOURCE-UDID" / "wpimg0001").is_file())
            self.assertTrue((retained / "SOURCE-UDID" / "photo0001").is_file())
            shutil.rmtree(retained, ignore_errors=True)

    def test_wallpaper_entries_removed_with_real_donor_schema(self):
        """Real backups name the path column relativePath, not relative_path."""
        with tempfile.TemporaryDirectory() as d:
            bdir = _write_valid_backup(Path(d) / "SOURCE-UDID")
            _write_manifest_db(
                bdir,
                [
                    ("wpimg0001", "HomeDomain", "Library/Wallpapers/lockup.png"),
                    (
                        "prefs0001",
                        "HomeDomain",
                        "Library/Preferences/com.apple.Preferences.plist",
                    ),
                ],
                path_column="relativePath",
            )

            removed = rodo_pipeline._strip_wallpaper_sqlite(bdir / "Manifest.db")

            self.assertEqual(removed, 1)
            connection = sqlite3.connect(bdir / "Manifest.db")
            try:
                remaining = set(
                    connection.execute("SELECT fileID FROM Files").fetchall()
                )
            finally:
                connection.close()
            self.assertEqual(remaining, {("prefs0001",)})

    def test_donor_without_wallpaper_entries_is_untouched(self):
        """No Manifest.db (legacy mbdb donor): strip is a clean no-op."""
        with tempfile.TemporaryDirectory() as d:
            bdir = _write_valid_backup(Path(d) / "SOURCE-UDID")
            info = _device_info()
            logs = []

            def log(text, kind, tag):
                logs.append(text)

            with (
                mock.patch(
                    "jamfbreak.rodo_pipeline.device.get_device_info",
                    side_effect=[info, info],
                ),
                mock.patch(
                    "jamfbreak.rodo_pipeline.device.restore_backup",
                    return_value=0,
                ) as restore,
            ):
                result = rodo_pipeline.run_rodo_pipeline(
                    log, backup_dir=str(bdir), no_reboot=True
                )

            self.assertEqual(result.exit_code, 0)
            restore.assert_called_once()
            self.assertTrue(
                any("nothing to exclude" in line for line in logs)
            )


class FindBackupDirTest(unittest.TestCase):
    def test_returns_none_when_empty(self):
        result = rodo_pipeline.find_backup_dir()
        if result is not None:
            self.assertTrue(result.is_dir())
            self.assertTrue((result / "Manifest.plist").is_file())


class PublicGuiTest(unittest.TestCase):
    """
    Contract for the compiled React GUI bundle. Source-level checks read
    frontend/src so the guarantees hold where the markup is authored; the
    bundle checks verify what actually ships, title + bridge wiring (which
    survive minification).
    """

    FRONTEND_SRC = Path("frontend") / "src"

    @classmethod
    def setUpClass(cls):
        cls.bundle = HTML

    def test_gui_uses_jamfbreak_brand(self):
        self.assertIn("<title>Jamfbreak</title>", self.bundle)
        # The bundle is minified JSX, so the brand survives as a JS string.
        self.assertIn("JamfBreak", self.bundle)
        app_source = (self.FRONTEND_SRC / "App.tsx").read_text(encoding="utf-8")
        self.assertIn("JamfBreak", app_source)
        self.assertNotIn("MDM Patcher", self.bundle)
        self.assertEqual(device.__package__, "jamfbreak")

    def test_gui_wires_the_pywebview_bridge(self):
        # Compiled code keeps property names for the bridge calls.
        for call in ("get_state", "refresh", "start_bypass", "get_about", "open_github"):
            self.assertIn(call, self.bundle)
        source = (self.FRONTEND_SRC / "api.ts").read_text(encoding="utf-8")
        self.assertIn("start_bypass", source)
        self.assertIn("get_about", source)

    def test_gui_ok_contract_no_legacy_error_shape(self):
        source = (self.FRONTEND_SRC / "App.tsx").read_text(encoding="utf-8")
        self.assertIn("!result.ok", source)
        self.assertNotIn("result.success", source)

    def test_gui_has_no_license_gate(self):
        """The Bypass button must not depend on a license-key workflow."""
        self.assertNotIn("license key", self.bundle.lower())
        self.assertNotIn("validate_key", self.bundle)
        self.assertNotIn("keyValid", self.bundle)

    def test_gui_never_injects_raw_html(self):
        for path in self.FRONTEND_SRC.rglob("*.tsx"):
            self.assertNotIn("dangerouslySetInnerHTML", path.read_text(encoding="utf-8"))
            self.assertNotIn(".innerHTML", path.read_text(encoding="utf-8"))

    def test_gui_states_flow_filters_no_bypass_entry(self):
        # Bypass handler must call the bridge, not gate on license/account.
        source = (self.FRONTEND_SRC / "App.tsx").read_text(encoding="utf-8")
        self.assertIn("startBypass()", source)


class PublicReleaseTest(unittest.TestCase):
    def test_frozen_assets_resolve_beside_executable(self):
        with (
            mock.patch.object(runtime_paths.sys, "frozen", True, create=True),
            mock.patch.object(
                runtime_paths.sys,
                "executable",
                r"C:\Program Files\Jamfbreak\Jamfbreak.exe",
            ),
        ):
            self.assertEqual(
                runtime_paths.asset_dir("backups"),
                Path(r"C:\Program Files\Jamfbreak\backups"),
            )

    def test_release_spec_excludes_private_runtime_assets_and_upx(self):
        spec = Path("Jamfbreak.spec").read_text(encoding="utf-8")
        self.assertEqual(spec.count("datas = webview_datas"), 1)
        self.assertNotIn("datas = webview_datas +", spec)
        self.assertIn("upx=False", spec)
        self.assertIn(
            'icon=str(project_root / "Jamfbreak Logo.ico")', spec
        )

    def test_readme_centers_project_logo(self):
        readme = Path("README.md").read_text(encoding="utf-8")
        self.assertTrue(readme.startswith('<p align="center">'))
        self.assertIn(
            '<img src="Jamfbreak%20Logo.png" alt="Jamfbreak logo" width="180">',
            readme,
        )

    def test_app_icon_contains_required_windows_sizes(self):
        icon = Path("Jamfbreak Logo.ico").read_bytes()
        reserved, image_type, count = struct.unpack_from("<HHH", icon)
        self.assertEqual((reserved, image_type), (0, 1))

        sizes = set()
        for index in range(count):
            offset = 6 + (16 * index)
            width, height = struct.unpack_from("BB", icon, offset)
            sizes.add((width or 256, height or 256))

        required = {16, 24, 32, 48, 64, 128, 256}
        self.assertTrue({(size, size) for size in required}.issubset(sizes))

    def test_public_docs_contain_no_developer_home_path(self):
        readme = Path("README.md").read_text(encoding="utf-8")
        self.assertNotIn("C:" + "\\Users\\", readme)


class PublicTreePrivacyTest(unittest.TestCase):
    def test_accepts_safe_text_candidate(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "README.md").write_text("# Safe project\n", encoding="utf-8")
            self.assertEqual(
                check_public_tree.check_paths(root, ["README.md"]),
                [],
            )

    def test_rejects_private_binary_candidate(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            private_file = root / "jamfbreak" / "bin" / "helper.exe"
            private_file.parent.mkdir(parents=True)
            private_file.write_bytes(b"not a public release asset")
            problems = check_public_tree.check_paths(
                root, ["jamfbreak/bin/helper.exe"]
            )
            self.assertTrue(any("forbidden private/generated path" in p for p in problems))

    def test_rejects_personal_windows_path(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            source = root / "notes.txt"
            source.write_text(
                "Local path: " + "C:" + "\\Users\\" + "developer\\backup",
                encoding="utf-8",
            )
            problems = check_public_tree.check_paths(root, ["notes.txt"])
            self.assertTrue(any("Windows user profile path" in p for p in problems))


def main(argv=None) -> int:
    loader = unittest.TestLoader()
    suite = unittest.TestSuite([
        loader.loadTestsFromTestCase(EditManifestTest),
        loader.loadTestsFromTestCase(ValidateBackupTest),
        loader.loadTestsFromTestCase(VerifyEditTest),
        loader.loadTestsFromTestCase(CompatibilityTest),
        loader.loadTestsFromTestCase(RestoreCommandTest),
        loader.loadTestsFromTestCase(PipelineSafetyTest),
        loader.loadTestsFromTestCase(FindBackupDirTest),
        loader.loadTestsFromTestCase(WallpaperExclusionTest),
        loader.loadTestsFromTestCase(PublicGuiTest),
        loader.loadTestsFromTestCase(PublicReleaseTest),
        loader.loadTestsFromTestCase(PublicTreePrivacyTest),
    ])
    runner = unittest.TextTestRunner(verbosity=2)
    res = runner.run(suite)
    return 0 if res.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(main())
