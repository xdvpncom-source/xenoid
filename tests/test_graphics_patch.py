"""Exercise rootfs transaction and recovery with a synthetic filesystem runner."""

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from xenoid import graphics_patch as graphics
from xenoid import graphics_abi
from test_graphics_abi import elf


IMAGE = "sha256:" + "a" * 64
OTHER_IMAGE = "sha256:" + "b" * 64
UUID = "11111111-2222-3333-4444-555555555555"
ORIGINAL = b"original synthetic rootfs"
PATCHED = b"patched synthetic rootfs"
MULTITOUCH_XML = b'''<?xml version="1.0" encoding="utf-8"?>
<permissions>
    <feature name="android.hardware.touchscreen.multitouch" />
    <feature name="android.hardware.touchscreen.multitouch.distinct" />
    <feature name="android.hardware.touchscreen.multitouch.jazzhand" />
</permissions>
'''


def synthetic_payload(name):
    # These are parser fixtures, not executable Android graphics libraries.
    if name == graphics.MULTITOUCH_TARGET:
        return MULTITOUCH_XML
    if name in (*graphics_abi.PRODUCERS, *graphics_abi.CONSUMERS):
        return elf(graphics_abi.GETTER)
    return ("payload " + name).encode()


class RootStat:
    def __init__(self, actual):
        self.actual = actual

    def __getattr__(self, name):
        return 0 if name == "st_uid" else getattr(self.actual, name)


class GraphicsPatchTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name).resolve()
        self.root = self.directory / "source"
        self.root.mkdir()
        (self.root / "data/graphics").mkdir(parents=True)
        self.image = self.directory / "rootfs.img"
        self.image.write_bytes(ORIGINAL)
        self.image.chmod(0o600)
        self.state = self.directory / "state"
        self.descriptor = self.root / "data/graphics/rootfs-patch.json"
        self.rows = []
        for name in sorted(graphics.TARGETS):
            payload = synthetic_payload(name)
            self.rows.append({"path": name, "sha256": hashlib.sha256(payload).hexdigest(),
                              "bytes": len(payload), "mode": "0755" if name in graphics.PROGRAMS else "0644",
                              "beforeSha256": [None]})
        self.body = {"schema": graphics.SCHEMA, "baseImageIds": [], "files": self.rows}
        self.save_descriptor()
        original_lstat = Path.lstat
        original_fstat = os.fstat
        self.enterContext(patch.object(Path, "lstat", lambda p: RootStat(original_lstat(p))))
        self.enterContext(patch.object(os, "fstat", lambda fd: RootStat(original_fstat(fd))))
        self.enterContext(patch.object(os, "geteuid", return_value=0))
        self.enterContext(patch.object(graphics, "_uuid", return_value=UUID))
        self.enterContext(patch.object(graphics, "_not_attached"))
        self.enterContext(patch.object(graphics, "_recover_mount"))
        self.enterContext(patch.object(graphics, "_run", side_effect=self.run_command))
        self.populate = self.enterContext(patch.object(graphics, "_populate_stage", side_effect=self.populate_stage))
        self.enterContext(patch.object(graphics, "_file_hashes", side_effect=self.hashes))

    def save_descriptor(self):
        self.patch_id = hashlib.sha256(graphics.canonical(self.body)).hexdigest()
        self.descriptor.write_bytes(graphics.canonical({**self.body, "id": self.patch_id}))
        self.descriptor.chmod(0o600)
        payload_root = self.root / ".xenoid/imports/rootfs-graphics" / self.patch_id
        for row in self.rows:
            path = payload_root / row["path"]
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(synthetic_payload(row["path"]))
            path.chmod(int(row["mode"], 8))

    def run_command(self, args, timeout=60, accepted=(0,)):
        self.assertEqual(args[0], "cp")
        self.assertIn("--sparse=always", args)
        shutil.copyfile(args[-2], args[-1])
        return b""

    def populate_stage(self, image, payload, rows, state):
        self.assertNotEqual(image, self.image)
        self.assertEqual(self.image.read_bytes(), ORIGINAL)
        image.write_bytes(PATCHED)

    def hashes(self, image, rows, *, check_modes=False):
        patched = image.read_bytes() == PATCHED
        return {row["path"]: row["sha256"] if patched else None for row in rows}

    def apply(self, image=IMAGE):
        return graphics.apply(self.root, self.image, image, UUID, self.state)

    def verify(self):
        return graphics.verify(self.root, self.image, IMAGE, UUID, self.state)

    def test_disabled_requires_no_rootfs_or_state(self):
        self.descriptor.unlink()
        shutil.rmtree(self.root / ".xenoid")
        self.assertFalse(graphics.selected(self.root))
        self.assertEqual(graphics.preflight(self.root), {"ok": True, "selected": False})
        self.assertEqual(self.verify(), {"ok": True, "selected": False, "state": "disabled", "changed": False})

    def test_new_device_defaults_enabled_without_creating_state(self):
        self.assertTrue(graphics.enabled(self.root, self.state))
        self.assertFalse(self.state.exists())

    def test_bare_checkout_skips_graphics_engine_and_privileged_state_checks(self):
        from xenoid.backend import RuntimeManager

        shutil.rmtree(self.root / ".xenoid")
        operator_state = self.directory / "operator-state"
        (operator_state / "graphics-patch").mkdir(parents=True, mode=0o755)
        manager = SimpleNamespace(context=SimpleNamespace(
            project_root=self.root, state_root=operator_state))
        with patch.object(graphics, "_directory", side_effect=AssertionError("private state")), \
                patch.object(graphics, "manifest", side_effect=AssertionError("manifest")), \
                patch("xenoid.backend.host_info", side_effect=AssertionError("graphics engine")):
            self.assertFalse(graphics.enabled(self.root, self.state))
            self.assertIsNone(RuntimeManager.rootfs_graphics_patch_identity(manager))
        self.assertFalse(self.state.exists())
        self.assertEqual(self.image.read_bytes(), ORIGINAL)

    def test_manager_patch_identity_passes_its_instance_state_to_preflight(self):
        from xenoid import backend
        manager = SimpleNamespace(context=SimpleNamespace(project_root=self.root,state_root=self.state),
            cfg=SimpleNamespace(graphics_backend="angle"),should_use_colima=lambda:False,
            docker_base_cmd=lambda:[],effective_docker_context=lambda:"default",docker_env=lambda:{})
        with patch.object(backend,"_rootfs_graphics_selected",return_value=True), \
             patch.object(backend,"host_info",return_value={"system":"Linux"}), \
             patch.object(backend,"run",return_value=SimpleNamespace(returncode=0,stdout="unix:///var/run/docker.sock\n")), \
             patch.object(Path,"is_symlink",return_value=False), \
             patch.object(Path,"stat",return_value=SimpleNamespace(st_mode=stat.S_IFCHR)), \
             patch.object(os,"open",return_value=12345),patch.object(os,"close"), \
             patch.object(graphics,"preflight",return_value={"patchId":"a"*64}) as preflight:
            self.assertEqual(backend.RuntimeManager.rootfs_graphics_patch_identity(manager),"a"*64)
        preflight.assert_called_once_with(self.root,state_path=self.state/"graphics-patch")

    def test_empty_import_store_does_not_silently_disable_addon(self):
        shutil.rmtree(self.root / ".xenoid/imports/rootfs-graphics" / self.patch_id)
        self.assertTrue(graphics.enabled(self.root, self.state))
        with self.assertRaisesRegex(graphics.GraphicsPatchError, "payload_unavailable"):
            graphics.preflight(self.root)

    def test_receipt_keeps_addon_selected_after_import_store_loss(self):
        self.apply()
        shutil.rmtree(self.root / ".xenoid")
        self.assertTrue(graphics.enabled(self.root, self.state))
        with self.assertRaisesRegex(graphics.GraphicsPatchError, "payload_unavailable"):
            graphics.preflight(self.root)

    def test_journal_recovery_still_selected_after_import_store_loss(self):
        self.interrupt_before_stage_publish()
        shutil.rmtree(self.root / ".xenoid")
        with patch.object(graphics, "_payload", side_effect=AssertionError("payload request")):
            self.assertTrue(graphics.enabled(self.root, self.state))
            self.assertTrue(graphics.pending(self.root, self.state))

    def test_activated_addon_rejects_missing_descriptor(self):
        self.descriptor.unlink()
        with self.assertRaisesRegex(graphics.GraphicsPatchError, "manifest_missing"):
            graphics.enabled(self.root, self.state)

    def test_import_store_symlink_does_not_silently_disable_addon(self):
        store = self.root / ".xenoid/imports/rootfs-graphics"
        shutil.rmtree(store)
        store.symlink_to(self.directory / "missing-payload")
        self.assertTrue(graphics.enabled(self.root, self.state))
        with self.assertRaisesRegex(graphics.GraphicsPatchError, "parent_untrusted"):
            graphics.preflight(self.root)

    def test_activation_probe_propagates_permission_errors(self):
        with patch.object(Path, "lstat", side_effect=PermissionError("unreadable activation")):
            with self.assertRaises(PermissionError):
                graphics.enabled(self.root, self.state)

    def test_no_pending_journal_does_not_touch_image_payload_or_create_state(self):
        self.image.unlink()
        shutil.rmtree(self.root / ".xenoid")
        with patch.object(graphics, "_request", side_effect=AssertionError("rootfs request")), \
                patch.object(graphics, "_payload", side_effect=AssertionError("payload request")):
            self.assertFalse(graphics.pending(self.root, self.state))
        self.assertFalse(self.state.exists())

    def test_pending_journal_is_read_only_even_when_image_is_missing(self):
        self.interrupt_before_stage_publish()
        before = (self.state / graphics.JOURNAL).read_bytes()
        self.assertFalse(self.image.exists())
        with patch.object(graphics, "_request", side_effect=AssertionError("rootfs request")), \
                patch.object(graphics, "_payload", side_effect=AssertionError("payload request")):
            self.assertTrue(graphics.pending(self.root, self.state))
        self.assertEqual((self.state / graphics.JOURNAL).read_bytes(), before)
        self.assertFalse(self.image.exists())

    def test_corrupt_or_symlink_pending_journal_is_rejected(self):
        self.interrupt_before_stage_publish()
        journal = self.state / graphics.JOURNAL
        journal.write_text("{}")
        with self.assertRaisesRegex(graphics.GraphicsPatchError, "state_invalid"):
            graphics.pending(self.root, self.state)
        journal.unlink()
        journal.symlink_to(self.descriptor)
        with self.assertRaisesRegex(graphics.GraphicsPatchError, "file_untrusted"):
            graphics.pending(self.root, self.state)
        self.assertFalse(self.image.exists())

    def test_rollback_persists_disable_only_for_its_device(self):
        self.apply()
        graphics.rollback(self.root, self.image, IMAGE, UUID, self.state)
        self.assertTrue(graphics.selected(self.root))
        self.assertFalse(graphics.enabled(self.root, self.state))
        self.assertTrue(graphics.enabled(self.root, self.directory / "other-device-state"))
        self.assertEqual(self.verify(), {"ok": True, "selected": False, "state": "disabled", "changed": False})
        marker = json.loads((self.state / graphics.DISABLED).read_text())
        self.assertEqual(marker, {"schema": graphics.DISABLED_SCHEMA, "enabled": False, "patchId": self.patch_id})

    def test_explicit_enable_reinstates_only_the_requested_device(self):
        self.apply()
        graphics.rollback(self.root, self.image, IMAGE, UUID, self.state)
        result = graphics.enable(self.root, self.state)
        self.assertTrue(result["enabled"])
        self.assertTrue(result["changed"])
        self.assertTrue(graphics.enabled(self.root, self.state))
        self.assertEqual(self.image.read_bytes(), ORIGINAL)
        self.assertEqual(self.verify()["error"], "graphics_patch_not_applied")

    def test_explicit_apply_clears_disable_after_success(self):
        self.apply()
        graphics.rollback(self.root, self.image, IMAGE, UUID, self.state)
        self.assertFalse(graphics.enabled(self.root, self.state))
        self.assertTrue(self.apply()["ok"])
        self.assertTrue(graphics.enabled(self.root, self.state))
        self.assertFalse((self.state / graphics.DISABLED).exists())

    def test_failed_reenable_leaves_disable_marker(self):
        self.apply()
        graphics.rollback(self.root, self.image, IMAGE, UUID, self.state)
        path = self.root / ".xenoid/imports/rootfs-graphics" / self.patch_id / self.rows[0]["path"]
        path.unlink()
        with self.assertRaisesRegex(graphics.GraphicsPatchError, "payload_unavailable"):
            graphics.enable(self.root, self.state)
        self.assertFalse(graphics.enabled(self.root, self.state))

    def test_malformed_disable_marker_is_rejected(self):
        self.state.mkdir(mode=0o700)
        marker = self.state / graphics.DISABLED
        marker.write_text('{"schema":"unknown","enabled":false,"patchId":"' + self.patch_id + '"}')
        marker.chmod(0o600)
        with self.assertRaisesRegex(graphics.GraphicsPatchError, "disable_marker_invalid"):
            graphics.enabled(self.root, self.state)
        with self.assertRaisesRegex(graphics.GraphicsPatchError, "disable_marker_invalid"):
            self.apply()
        self.assertEqual(self.image.read_bytes(), ORIGINAL)

    def test_preflight_validates_payload_without_touching_rootfs_or_state(self):
        before = self.image.stat().st_ino
        self.assertEqual(graphics.preflight(self.root),
                         {"ok": True, "selected": True, "patchId": self.patch_id})
        self.assertEqual(self.image.stat().st_ino, before)
        self.assertEqual(self.image.read_bytes(), ORIGINAL)
        self.assertFalse(self.state.exists())

    def extracted_payload(self):
        directory = self.directory / "extracted-payload"
        original = self.root / ".xenoid/imports/rootfs-graphics" / self.patch_id
        shutil.copytree(original, directory)
        return directory

    def test_arbitrary_payload_validation_is_read_only(self):
        directory = self.extracted_payload()
        inode = self.image.stat().st_ino
        self.assertEqual(graphics.validate_payload_directory(self.root, directory),
                         {"ok": True, "selected": True, "patchId": self.patch_id})
        self.assertEqual(self.image.stat().st_ino, inode)
        self.assertEqual(self.image.read_bytes(), ORIGINAL)
        self.assertFalse(self.state.exists())

    def test_arbitrary_payload_rejects_missing_and_extra_files(self):
        directory = self.extracted_payload()
        target = directory / self.rows[0]["path"]
        data = target.read_bytes()
        target.unlink()
        with self.assertRaisesRegex(graphics.GraphicsPatchError, "payload_unavailable"):
            graphics.validate_payload_directory(self.root, directory)
        target.write_bytes(data)
        target.chmod(int(self.rows[0]["mode"], 8))
        (directory / "undeclared-file").write_bytes(b"extra")
        with self.assertRaisesRegex(graphics.GraphicsPatchError, "payload_layout_mismatch"):
            graphics.validate_payload_directory(self.root, directory)
        self.assertFalse(self.state.exists())

    def test_arbitrary_payload_rejects_symlinks(self):
        directory = self.extracted_payload()
        target = directory / self.rows[0]["path"]
        target.unlink()
        target.symlink_to(self.image)
        with self.assertRaisesRegex(graphics.GraphicsPatchError, "payload_layout_untrusted"):
            graphics.validate_payload_directory(self.root, directory)
        self.assertFalse(self.state.exists())

    def test_preflight_rejects_missing_payload_before_state_changes(self):
        path = self.root / ".xenoid/imports/rootfs-graphics" / self.patch_id / self.rows[0]["path"]
        path.unlink()
        with self.assertRaisesRegex(graphics.GraphicsPatchError, "payload_unavailable"):
            graphics.preflight(self.root)
        self.assertEqual(self.image.read_bytes(), ORIGINAL)
        self.assertFalse(self.state.exists())

    def test_preflight_rejects_changed_payload_before_state_changes(self):
        path = self.root / ".xenoid/imports/rootfs-graphics" / self.patch_id / self.rows[0]["path"]
        path.write_bytes(b"changed")
        with self.assertRaisesRegex(graphics.GraphicsPatchError, "payload_mismatch"):
            graphics.preflight(self.root)
        self.assertEqual(self.image.read_bytes(), ORIGINAL)
        self.assertFalse(self.state.exists())

    def test_apply_verify_idempotence_and_exact_inode_rollback(self):
        before = self.image.stat()
        self.assertEqual(self.verify()["error"], "graphics_patch_not_applied")
        self.assertTrue(self.apply()["changed"])
        self.assertEqual(self.image.read_bytes(), PATCHED)
        self.assertTrue(self.verify()["ok"])
        self.assertFalse(self.apply()["changed"])
        self.assertEqual(self.populate.call_count, 1)
        backup = self.image.with_name(self.image.name + ".graphics-original-" + self.patch_id)
        self.assertEqual(backup.stat().st_ino, before.st_ino)
        result = graphics.rollback(self.root, self.image, IMAGE, UUID, self.state)
        self.assertTrue(result["originalInodeRestored"])
        self.assertEqual(self.image.stat().st_ino, before.st_ino)
        self.assertEqual(self.image.read_bytes(), ORIGINAL)
        self.assertFalse(backup.exists())

    def test_unrelated_image_accepted_only_by_empty_base_list(self):
        self.assertTrue(self.apply(OTHER_IMAGE)["ok"])
        receipt = json.loads((self.state / graphics.RECEIPT).read_text())
        self.assertEqual(receipt["baseImageId"], OTHER_IMAGE)

    def test_restricted_base_image_rejects_mismatch(self):
        self.body["baseImageIds"] = [IMAGE]
        self.save_descriptor()
        with self.assertRaisesRegex(graphics.GraphicsPatchError, "base_image_mismatch"):
            self.apply(OTHER_IMAGE)
        self.assertEqual(self.image.read_bytes(), ORIGINAL)

    def test_payload_drift_is_rejected_before_copy(self):
        path = self.root / ".xenoid/imports/rootfs-graphics" / self.patch_id / self.rows[0]["path"]
        path.write_bytes(b"changed")
        with self.assertRaisesRegex(graphics.GraphicsPatchError, "payload_mismatch"):
            self.apply()
        self.populate.assert_not_called()

    def test_symlinked_rootfs_and_payload_are_rejected(self):
        real = self.image.with_name("real.img")
        self.image.rename(real)
        self.image.symlink_to(real)
        with self.assertRaisesRegex(graphics.GraphicsPatchError, "file_untrusted"):
            self.apply()

    def test_unsafe_manifest_targets_and_missing_files_are_rejected(self):
        self.rows.pop()
        self.save_descriptor()
        with self.assertRaisesRegex(graphics.GraphicsPatchError, "manifest_files"):
            self.apply()
        self.rows.append({"path": "../outside", "sha256": "c" * 64,
                          "bytes": 1, "mode": "0644", "beforeSha256": [None]})
        self.body["files"] = sorted(self.rows, key=lambda row: row["path"])
        self.save_descriptor()
        with self.assertRaisesRegex(graphics.GraphicsPatchError, "manifest_files"):
            self.apply()

    def test_manifest_accepts_exact_25_26_or_27_paths_including_bluejay(self):
        self.assertEqual(len(graphics.TARGETS), 27)
        self.assertEqual(len(graphics.PRE_MULTITOUCH_TARGETS), 26)
        self.assertEqual(len(graphics.PREVIOUS_TARGETS), 25)
        self.assertEqual(len(graphics.LEGACY_TARGETS), 22)
        self.assertIn("vendor/lib64/hw/gralloc.bluejay.so", graphics.TARGETS)
        self.assertIn("system/lib64/libcutils.so", graphics.TARGETS)
        self.assertIn("system/lib64/libcutils-original.so", graphics.TARGETS)
        self.assertEqual(len(graphics.manifest(self.root)["files"]), 27)
        self.rows[:] = [row for row in self.rows if row["path"] in graphics.PRE_MULTITOUCH_TARGETS]
        self.save_descriptor()
        self.assertEqual(len(graphics.manifest(self.root)["files"]), 26)
        self.rows[:] = [row for row in self.rows if row["path"] in graphics.PREVIOUS_TARGETS]
        self.save_descriptor()
        self.assertEqual(len(graphics.manifest(self.root)["files"]), 25)
        self.rows[:] = [row for row in self.rows if row["path"] in graphics.LEGACY_TARGETS]
        self.save_descriptor()
        with self.assertRaisesRegex(graphics.GraphicsPatchError, "manifest_files"):
            graphics.manifest(self.root)
        self.assertFalse(self.state.exists())
        self.assertEqual(self.image.read_bytes(), ORIGINAL)

    def install_legacy_receipt(self, *, interrupted=False):
        self.rows[:] = [row for row in self.rows if row["path"] in graphics.LEGACY_TARGETS]
        self.save_descriptor()
        original = self.image.stat().st_ino
        # Construct a historical 22-file receipt using its original two-alias
        # producer contract; current public imports still require all three.
        with patch.object(graphics, "TARGETS", graphics.LEGACY_TARGETS), \
                patch.object(graphics_abi, "PRODUCERS", tuple(
                    p for p in graphics_abi.PRODUCERS if p in graphics.LEGACY_TARGETS)):
            if interrupted:
                self.interrupt_before_stage_publish()
            else:
                self.apply()
        return original

    def test_legacy_22_file_receipt_still_restores_original_without_manifest(self):
        original = self.install_legacy_receipt()
        self.descriptor.unlink()
        shutil.rmtree(self.root / ".xenoid")
        result = graphics.rollback(self.root, self.image, IMAGE, UUID, self.state)
        self.assertTrue(result["originalInodeRestored"])
        self.assertEqual(self.image.stat().st_ino, original)
        self.assertEqual(self.image.read_bytes(), ORIGINAL)
        self.assertFalse((self.state / graphics.RECEIPT).exists())

    def test_legacy_22_file_journal_still_restores_interrupted_original(self):
        original = self.install_legacy_receipt(interrupted=True)
        self.descriptor.unlink()
        shutil.rmtree(self.root / ".xenoid")
        result = graphics.rollback(self.root, self.image, IMAGE, UUID, self.state)
        self.assertTrue(result["originalInodeRestored"])
        self.assertEqual(self.image.stat().st_ino, original)
        self.assertEqual(self.image.read_bytes(), ORIGINAL)
        self.assertFalse((self.state / graphics.JOURNAL).exists())

    def test_legacy_record_accepts_only_exact_old_path_set(self):
        self.install_legacy_receipt()
        path = self.state / graphics.RECEIPT
        record = json.loads(path.read_text())
        record["files"][0]["path"] = "vendor/lib64/hw/gralloc.bluejay.so"
        path.write_bytes(graphics.canonical(record))
        with self.assertRaisesRegex(graphics.GraphicsPatchError, "manifest_files"):
            graphics.rollback(self.root, self.image, IMAGE, UUID, self.state)
        self.assertEqual(self.image.read_bytes(), PATCHED)

    def test_new_descriptor_does_not_silently_upgrade_old_receipt(self):
        self.install_legacy_receipt()
        for name in ("vendor/lib64/hw/gralloc.bluejay.so", "system/lib64/libcutils.so",
                     "system/lib64/libcutils-original.so"):
            payload = synthetic_payload(name)
            self.rows.append({"path": name, "sha256": hashlib.sha256(payload).hexdigest(),
                              "bytes": len(payload), "mode": "0644", "beforeSha256": [None]})
        self.rows.sort(key=lambda row: row["path"])
        self.save_descriptor()
        with self.assertRaisesRegex(graphics.GraphicsPatchError, "state_mismatch"):
            self.apply()
        self.assertEqual(self.image.read_bytes(), PATCHED)

    def test_mounted_original_is_rejected_before_staging(self):
        with patch.object(graphics, "_not_attached", side_effect=graphics.GraphicsPatchError("graphics_patch_rootfs_attached")):
            with self.assertRaisesRegex(graphics.GraphicsPatchError, "rootfs_attached"):
                self.apply()
        self.assertEqual(self.image.read_bytes(), ORIGINAL)

    def test_failed_population_keeps_original_and_retries(self):
        self.populate.side_effect = graphics.GraphicsPatchError("graphics_patch_test_failure")
        with self.assertRaisesRegex(graphics.GraphicsPatchError, "test_failure"):
            self.apply()
        self.assertEqual(self.image.read_bytes(), ORIGINAL)
        self.assertTrue((self.state / graphics.JOURNAL).exists())
        self.populate.side_effect = self.populate_stage
        self.assertTrue(self.apply()["ok"])

    def test_crash_between_original_and_stage_publish_recovers(self):
        replace = os.replace
        failed = False
        def interrupt(source, destination):
            nonlocal failed
            if str(Path(source).name).startswith(".graphics-stage-") and Path(destination) == self.image and not failed:
                failed = True
                raise OSError("simulated interruption")
            return replace(source, destination)
        with patch.object(os, "replace", side_effect=interrupt):
            with self.assertRaises(OSError):
                self.apply()
        self.assertFalse(self.image.exists())
        self.assertTrue(self.apply()["ok"])
        self.assertTrue(self.verify()["ok"])

    def interrupt_before_stage_publish(self):
        replace = os.replace
        def interrupt(source, destination):
            if str(Path(source).name).startswith(".graphics-stage-") and Path(destination) == self.image:
                raise OSError("simulated interruption")
            return replace(source, destination)
        with patch.object(os, "replace", side_effect=interrupt):
            with self.assertRaises(OSError):
                self.apply()
        self.assertFalse(self.image.exists())
        self.assertFalse((self.state / graphics.RECEIPT).exists())

    def test_journal_only_rollback_restores_original_with_missing_payload(self):
        original_inode = self.image.stat().st_ino
        self.interrupt_before_stage_publish()
        shutil.rmtree(self.root / ".xenoid")
        self.descriptor.unlink()
        result = graphics.rollback(self.root, self.image, IMAGE, UUID, self.state)
        self.assertTrue(result["originalInodeRestored"])
        self.assertEqual(self.image.stat().st_ino, original_inode)
        self.assertEqual(self.image.read_bytes(), ORIGINAL)
        self.assertFalse((self.state / graphics.JOURNAL).exists())
        self.assertFalse(list(self.directory.glob(".graphics-stage-*")))

    def test_journal_only_rollback_restores_original_with_corrupt_payload(self):
        original_inode = self.image.stat().st_ino
        self.interrupt_before_stage_publish()
        payload = self.root / ".xenoid/imports/rootfs-graphics" / self.patch_id / self.rows[0]["path"]
        payload.write_bytes(b"corrupt payload")
        self.descriptor.write_bytes(b"invalid json")
        graphics.rollback(self.root, self.image, IMAGE, UUID, self.state)
        self.assertEqual(self.image.stat().st_ino, original_inode)
        self.assertEqual(self.image.read_bytes(), ORIGINAL)

    def test_journal_only_rollback_before_rename_cleans_stage(self):
        original_inode = self.image.stat().st_ino
        self.populate.side_effect = graphics.GraphicsPatchError("graphics_patch_test_failure")
        with self.assertRaises(graphics.GraphicsPatchError):
            self.apply()
        shutil.rmtree(self.root / ".xenoid")
        result = graphics.rollback(self.root, self.image, IMAGE, UUID, self.state)
        self.assertTrue(result["originalInodeRestored"])
        self.assertEqual(self.image.stat().st_ino, original_inode)
        self.assertEqual(self.image.read_bytes(), ORIGINAL)
        self.assertFalse((self.state / graphics.JOURNAL).exists())
        self.assertFalse(list(self.directory.glob(".graphics-stage-*")))

    def test_journal_only_rollback_refuses_other_base_and_backup_tampering(self):
        self.interrupt_before_stage_publish()
        with self.assertRaisesRegex(graphics.GraphicsPatchError, "state_mismatch"):
            graphics.rollback(self.root, self.image, OTHER_IMAGE, UUID, self.state)
        journal = json.loads((self.state / graphics.JOURNAL).read_text())
        Path(journal["backupPath"]).write_bytes(b"corrupt original")
        with self.assertRaisesRegex(graphics.GraphicsPatchError, "backup_changed"):
            graphics.rollback(self.root, self.image, IMAGE, UUID, self.state)
        self.assertFalse(self.image.exists())
        self.assertTrue((self.state / graphics.JOURNAL).exists())

    def test_backup_tampering_is_rejected_by_rollback(self):
        self.apply()
        receipt = json.loads((self.state / graphics.RECEIPT).read_text())
        Path(receipt["backupPath"]).write_bytes(b"tampered backup")
        with self.assertRaisesRegex(graphics.GraphicsPatchError, "backup_changed"):
            graphics.rollback(self.root, self.image, IMAGE, UUID, self.state)
        self.assertEqual(self.image.read_bytes(), PATCHED)

    def test_concurrent_apply_publishes_once(self):
        entered = threading.Event()
        proceed = threading.Event()
        def populate(*arguments):
            entered.set()
            self.assertTrue(proceed.wait(3))
            self.populate_stage(*arguments)
        self.populate.side_effect = populate
        with ThreadPoolExecutor(max_workers=2) as executor:
            first = executor.submit(self.apply)
            self.assertTrue(entered.wait(3))
            second = executor.submit(self.apply)
            proceed.set()
            results = [first.result(), second.result()]
        self.assertEqual(sum(result["changed"] for result in results), 1)
        self.assertEqual(self.populate.call_count, 1)


class GraphicsUpgradeTests(unittest.TestCase):
    def setUp(self):
        # Reuse the same synthetic filesystem runner, including real inode
        # renames and all original root-owned path guards.
        h = GraphicsPatchTests()
        h.setUp()
        self.addCleanup(h.doCleanups)
        self.h = h
        h.rows[:] = [row for row in h.rows if row["path"] in graphics.PREVIOUS_TARGETS]
        h.save_descriptor()
        h.apply()
        self.old_id = h.patch_id
        self.base_manifest_raw = h.descriptor.read_bytes()
        self.candidate_descriptor = h.directory / "candidate-manifest.json"
        self.old_rows = json.loads(json.dumps(h.rows))
        self.old_hashes = {row["path"]: row["sha256"] for row in h.rows}
        self.old_input = hashlib.sha256(b"original input helper").hexdigest()
        self.old_hashes[graphics.INPUT_TARGET] = self.old_input
        self.old_inode = h.image.stat().st_ino
        self.old_backup = h.image.with_name(h.image.name + ".graphics-original-" + self.old_id)
        self.older_inode = self.old_backup.stat().st_ino
        # Preserve noncanonical whitespace too, not only the decoded document.
        previous = json.loads((h.state / graphics.RECEIPT).read_bytes())
        self.old_raw = (json.dumps(previous, indent=1) + "\n").encode()
        (h.state / graphics.RECEIPT).write_bytes(self.old_raw)
        self.old_sha = hashlib.sha256(self.old_raw).hexdigest()
        self.new_bytes = b"upgraded synthetic rootfs"
        self.new_payloads = {}
        for row in h.rows:
            row["beforeSha256"] = [self.old_hashes[row["path"]]]
            if row["path"] in graphics.UPGRADE_LIBRARIES:
                raw = synthetic_payload(row["path"]) + b" candidate-build"
                row.update(sha256=hashlib.sha256(raw).hexdigest(), bytes=len(raw))
                self.new_payloads[row["path"]] = raw
        raw = b"new compatible input helper"
        h.rows.append({"path": graphics.INPUT_TARGET, "sha256": hashlib.sha256(raw).hexdigest(),
                       "bytes": len(raw), "mode": "0755", "beforeSha256": [self.old_input]})
        self.new_payloads[graphics.INPUT_TARGET] = raw
        h.rows.append({"path": graphics.MULTITOUCH_TARGET, "sha256": hashlib.sha256(MULTITOUCH_XML).hexdigest(),
                       "bytes": len(MULTITOUCH_XML), "mode": "0644", "beforeSha256": [None]})
        self.new_payloads[graphics.MULTITOUCH_TARGET] = MULTITOUCH_XML
        h.rows.sort(key=lambda row: row["path"])
        self.save_candidate()
        self.enterContext(patch.object(graphics, "_file_hashes", side_effect=self.hashes))
        self.populate = self.enterContext(patch.object(graphics, "_populate_stage", side_effect=self.populate_stage))

    def save_candidate(self):
        self.h.save_descriptor()
        self.new_id = self.h.patch_id
        self.candidate_descriptor.write_bytes(self.h.descriptor.read_bytes())
        self.candidate_descriptor.chmod(0o600)
        self.h.descriptor.write_bytes(self.base_manifest_raw)
        root = self.h.root / ".xenoid/imports/rootfs-graphics" / self.new_id
        for path, raw in self.new_payloads.items():
            (root / path).write_bytes(raw)

    def hashes(self, image, rows, *, check_modes=False):
        if image.read_bytes() == PATCHED:
            return {row["path"]: self.old_hashes.get(row["path"]) for row in rows}
        if image.read_bytes() == self.new_bytes:
            values = {row["path"]: row["sha256"] for row in self.h.rows}
            return {row["path"]: values.get(row["path"]) for row in rows}
        return {row["path"]: None for row in rows}

    def populate_stage(self, image, payload, rows, state):
        self.assertNotEqual(image, self.h.image)
        self.assertEqual(self.h.image.read_bytes(), PATCHED)
        image.write_bytes(self.new_bytes)

    def upgrade(self, **kwargs):
        return graphics.upgrade(self.h.root, self.h.image, IMAGE, UUID, self.h.state,
                                previous_receipt_sha256=kwargs.get("previous_receipt_sha256", self.old_sha),
                                previous_patch_id=kwargs.get("previous_patch_id", self.old_id),
                                candidate_manifest_path=self.candidate_descriptor)

    def rollback(self, **kwargs):
        return graphics.rollback_upgrade(self.h.root, self.h.image, IMAGE, UUID, self.h.state,
                                         expected_patch_id=kwargs.get("expected_patch_id", self.new_id))

    def test_explicit_upgrade_retains_previous_inode_receipt_and_older_backup(self):
        self.assertTrue(self.upgrade()["changed"])
        backup = self.h.image.with_name(self.h.image.name + ".graphics-original-" + self.new_id)
        self.assertEqual(backup.stat().st_ino, self.old_inode)
        self.assertEqual(self.old_backup.stat().st_ino, self.older_inode)
        self.assertEqual(self.old_backup.read_bytes(), ORIGINAL)
        receipt = json.loads((self.h.state / graphics.RECEIPT).read_bytes())
        self.assertEqual(receipt["schema"], graphics.UPGRADE_SCHEMA)
        self.assertEqual(receipt["previousReceiptSha256"], self.old_sha)
        self.assertEqual(graphics._upgrade_history(self.h.state, self.old_sha).read_bytes(), self.old_raw)
        self.assertFalse(self.upgrade()["changed"])
        self.assertFalse(self.h.apply()["changed"])
        self.assertEqual(self.populate.call_count, 1)

    def test_ordinary_apply_never_silently_upgrades_previous_receipt(self):
        result = self.h.apply()
        self.assertFalse(result["changed"])
        self.assertEqual(result["patchId"], self.old_id)
        self.assertEqual(self.h.image.stat().st_ino, self.old_inode)
        self.populate.assert_not_called()

    def test_instance_selection_retains_canonical_base_and_ignores_orphan_manifest(self):
        self.assertEqual(graphics.manifest(self.h.root, state_path=self.h.state)["id"], self.old_id)
        self.upgrade()
        self.assertEqual(self.h.descriptor.read_bytes(), self.base_manifest_raw)
        self.assertEqual(graphics.manifest(self.h.root)["id"], self.old_id)
        self.assertEqual(graphics.manifest(self.h.root, state_path=self.h.state)["id"], self.new_id)
        other = self.h.directory / "other-state"
        self.assertEqual(graphics.manifest(self.h.root, state_path=other)["id"], self.old_id)
        self.assertEqual(graphics.preflight(self.h.root, state_path=self.h.state)["patchId"], self.new_id)
        self.assertEqual(graphics.preflight(self.h.root, state_path=other)["patchId"], self.old_id)

    def test_missing_or_changed_candidate_manifest_refuses_normal_selection(self):
        self.upgrade()
        path = graphics._selection_path(self.h.state, self.new_id)
        original = path.read_bytes();path.unlink()
        with self.assertRaises(OSError): graphics.manifest(self.h.root, state_path=self.h.state)
        path.write_bytes(original+b" ")
        with self.assertRaisesRegex(graphics.GraphicsPatchError,"upgrade_selection_changed"):
            graphics.manifest(self.h.root, state_path=self.h.state)

    def test_changed_canonical_manifest_and_missing_candidate_payload_refuse(self):
        self.upgrade()
        self.h.descriptor.write_bytes(self.base_manifest_raw+b" ")
        with self.assertRaisesRegex(graphics.GraphicsPatchError,"upgrade_base_manifest_changed"):
            graphics.manifest(self.h.root,state_path=self.h.state)
        self.h.descriptor.write_bytes(self.base_manifest_raw)
        payload = self.h.root/".xenoid/imports/rootfs-graphics"/self.new_id/graphics.INPUT_TARGET
        payload.unlink()
        with self.assertRaises(graphics.GraphicsPatchError):
            graphics.preflight(self.h.root,state_path=self.h.state)

    def test_pending_upgrade_selects_candidate_and_rollback_selects_base(self):
        self.populate.side_effect = graphics.GraphicsPatchError("graphics_patch_synthetic_failure")
        with self.assertRaises(graphics.GraphicsPatchError):self.upgrade()
        self.assertEqual(graphics.manifest(self.h.root,state_path=self.h.state)["id"],self.new_id)
        self.assertEqual(graphics.preflight(self.h.root,state_path=self.h.state)["patchId"],self.new_id)
        self.assertTrue(self.rollback()["ok"])
        self.assertEqual(graphics.manifest(self.h.root,state_path=self.h.state)["id"],self.old_id)

    def test_wrong_previous_hash_or_id_is_refused_before_staging(self):
        for kwargs in ({"previous_receipt_sha256": "0" * 64}, {"previous_patch_id": "0" * 64}):
            with self.subTest(kwargs=kwargs), self.assertRaises(graphics.GraphicsPatchError):
                self.upgrade(**kwargs)
        self.assertFalse((self.h.state / graphics.JOURNAL).exists())
        self.populate.assert_not_called()

    def test_extra_changed_target_and_bad_input_baseline_are_refused(self):
        original = json.loads(json.dumps(self.h.rows))
        row = next(r for r in self.h.rows if r["path"] not in graphics.UPGRADE_LIBRARIES | {graphics.INPUT_TARGET})
        raw = b"unexpected payload";row.update(sha256=hashlib.sha256(raw).hexdigest(), bytes=len(raw))
        self.new_payloads[row["path"]] = raw;self.save_candidate()
        with self.assertRaisesRegex(graphics.GraphicsPatchError, "upgrade_unexpected_changes"):
            self.upgrade()
        self.h.rows[:] = original;self.new_payloads.pop(row["path"])
        next(r for r in self.h.rows if r["path"] == graphics.INPUT_TARGET)["beforeSha256"] = [None]
        self.save_candidate()
        with self.assertRaisesRegex(graphics.GraphicsPatchError, "upgrade_input_baseline"):
            self.upgrade()
        self.populate.assert_not_called()

    def test_multitouch_target_must_be_absent_and_declare_only_three_features(self):
        self.old_hashes[graphics.MULTITOUCH_TARGET] = "a"*64
        with self.assertRaisesRegex(graphics.GraphicsPatchError,"upgrade_multitouch_baseline"):
            self.upgrade()
        self.old_hashes.pop(graphics.MULTITOUCH_TARGET)
        bad = MULTITOUCH_XML.replace(b"</permissions>",b'<feature name="android.hardware.nfc" /></permissions>')
        self.new_payloads[graphics.MULTITOUCH_TARGET] = bad
        row=next(r for r in self.h.rows if r["path"]==graphics.MULTITOUCH_TARGET)
        row.update(sha256=hashlib.sha256(bad).hexdigest(),bytes=len(bad))
        self.save_candidate()
        with self.assertRaisesRegex(graphics.GraphicsPatchError,"multitouch_contract_invalid"):
            self.upgrade()
        self.assertFalse((self.h.state/graphics.JOURNAL).exists())
        self.populate.assert_not_called()

    def test_multitouch_declarations_do_not_relax_base_feature_gate(self):
        import importlib.util
        path=Path(__file__).resolve().parents[1]/"scripts/smoke-hardware-features.py"
        spec=importlib.util.spec_from_file_location("base_features_gate",path)
        gate=importlib.util.module_from_spec(spec);spec.loader.exec_module(gate)
        gate.validate_observed(set(gate.REQUIRED_FEATURES)|set(graphics.MULTITOUCH_FEATURES))
        with self.assertRaises(gate.ContractError):
            gate.validate_observed(set(gate.REQUIRED_FEATURES)|set(graphics.MULTITOUCH_FEATURES)|{"android.hardware.nfc"})

    def test_rollback_restores_exact_previous_receipt_and_is_idempotent(self):
        self.upgrade()
        with self.assertRaisesRegex(graphics.GraphicsPatchError, "explicit_upgrade_rollback_required"):
            graphics.rollback(self.h.root, self.h.image, IMAGE, UUID, self.h.state)
        self.h.descriptor.unlink()
        self.assertTrue(self.rollback()["changed"])
        self.assertEqual(self.h.image.stat().st_ino, self.old_inode)
        self.assertEqual((self.h.state / graphics.RECEIPT).read_bytes(), self.old_raw)
        self.assertFalse((self.h.state / graphics.DISABLED).exists())
        self.assertFalse(self.rollback()["changed"])
        self.assertEqual(self.old_backup.stat().st_ino, self.older_inode)

    def test_wrong_rollback_id_and_changed_history_are_refused(self):
        self.upgrade()
        with self.assertRaisesRegex(graphics.GraphicsPatchError, "state_mismatch"):
            self.rollback(expected_patch_id="0" * 64)
        graphics._upgrade_history(self.h.state, self.old_sha).write_bytes(b"corrupt")
        with self.assertRaisesRegex(graphics.GraphicsPatchError, "upgrade_history_changed"):
            self.rollback()
        self.assertEqual(self.h.image.read_bytes(), self.new_bytes)

    def test_upgrade_crash_between_renames_resumes_with_old_receipt_present(self):
        replace = os.replace
        def fail(source, destination):
            if Path(source).name.startswith(".graphics-stage-") and Path(destination) == self.h.image:
                raise OSError("interrupted")
            return replace(source, destination)
        with patch.object(os, "replace", side_effect=fail), self.assertRaises(OSError):
            self.upgrade()
        self.assertFalse(self.h.image.exists())
        self.assertEqual((self.h.state / graphics.RECEIPT).read_bytes(), self.old_raw)
        self.assertTrue(self.h.apply()["ok"])
        self.assertEqual(self.populate.call_count, 1)

    def test_failed_stage_rolls_back_without_original_rename(self):
        self.populate.side_effect = graphics.GraphicsPatchError("graphics_patch_synthetic_failure")
        with self.assertRaises(graphics.GraphicsPatchError): self.upgrade()
        self.assertTrue(self.rollback()["ok"])
        self.assertEqual(self.h.image.stat().st_ino, self.old_inode)
        self.assertEqual((self.h.state / graphics.RECEIPT).read_bytes(), self.old_raw)
        self.assertFalse((self.h.state / graphics.JOURNAL).exists())

    def test_rollback_crash_after_restore_resumes_without_double_undo(self):
        self.upgrade();write = graphics._write_bytes
        def fail(path, raw):
            if path == self.h.state / graphics.RECEIPT and raw == self.old_raw:
                raise OSError("interrupted receipt restore")
            return write(path, raw)
        with patch.object(graphics, "_write_bytes", side_effect=fail), self.assertRaises(OSError):
            self.rollback()
        self.assertEqual(self.h.image.stat().st_ino, self.old_inode)
        with self.assertRaisesRegex(graphics.GraphicsPatchError,"upgrade_rollback_recorded"):
            graphics.manifest(self.h.root,state_path=self.h.state)
        self.assertTrue(self.rollback()["ok"])
        self.assertFalse(self.rollback()["changed"])
        self.assertEqual(graphics.manifest(self.h.root,state_path=self.h.state)["id"],self.old_id)
        self.assertEqual(self.old_backup.stat().st_ino, self.older_inode)

    def test_committed_receipt_with_pending_journal_resumes_once(self):
        unlink = Path.unlink
        def fail(path, *args, **kwargs):
            if path == self.h.state / graphics.JOURNAL:
                raise OSError("interrupted journal cleanup")
            return unlink(path, *args, **kwargs)
        with patch.object(Path, "unlink", side_effect=fail, autospec=True), self.assertRaises(OSError):
            self.upgrade()
        self.assertEqual(self.h.image.read_bytes(), self.new_bytes)
        self.assertTrue(self.h.apply()["ok"])
        self.assertFalse((self.h.state / graphics.JOURNAL).exists())
        self.assertEqual(self.populate.call_count, 1)

    def test_rollback_completion_write_failure_replays_only_same_restore(self):
        self.upgrade();write = graphics._write
        def fail(path, value):
            if path == graphics._upgrade_marker(self.h.state, self.new_id) and value.get("phase") == "complete":
                raise OSError("interrupted completion record")
            return write(path, value)
        with patch.object(graphics, "_write", side_effect=fail), self.assertRaises(OSError):
            self.rollback()
        self.assertEqual((self.h.state / graphics.RECEIPT).read_bytes(), self.old_raw)
        self.assertEqual(self.h.image.stat().st_ino, self.old_inode)
        self.assertEqual(graphics.manifest(self.h.root,state_path=self.h.state)["id"],self.old_id)
        self.assertTrue(self.rollback()["ok"])
        self.assertFalse(self.rollback()["changed"])

    def test_changed_upgrade_journal_rows_are_not_authority(self):
        self.populate.side_effect = graphics.GraphicsPatchError("graphics_patch_synthetic_failure")
        with self.assertRaises(graphics.GraphicsPatchError): self.upgrade()
        path = self.h.state / graphics.JOURNAL
        value = json.loads(path.read_bytes());value["files"][0]["sha256"] = "0" * 64
        path.write_bytes(graphics.canonical(value))
        with self.assertRaisesRegex(graphics.GraphicsPatchError, "upgrade_selection_changed"):
            self.h.apply()
        self.assertEqual(self.h.image.stat().st_ino, self.old_inode)

    def test_changed_upgrade_backup_never_restores(self):
        self.upgrade()
        backup = self.h.image.with_name(self.h.image.name + ".graphics-original-" + self.new_id)
        backup.write_bytes(b"corrupt previous image")
        with self.assertRaisesRegex(graphics.GraphicsPatchError, "backup_changed"):
            self.rollback()
        self.assertEqual(self.h.image.read_bytes(), self.new_bytes)
        self.assertEqual(self.old_backup.read_bytes(), ORIGINAL)


class GraphicsDefaultTests(unittest.TestCase):
    def setUp(self):
        fixture = GraphicsUpgradeTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.f = fixture
        self.root = fixture.h.root
        self.state = fixture.h.directory / "fresh-state"
        self.image = fixture.h.directory / "fresh.img"
        self.image.write_bytes(ORIGINAL)
        self.image.chmod(0o600)

    def activate(self):
        return graphics.activate_default(self.root, candidate_manifest_path=self.f.candidate_descriptor)

    def apply(self):
        return graphics.apply(self.root,self.image,IMAGE,UUID,self.state)

    def second_default(self):
        document = json.loads(self.f.candidate_descriptor.read_bytes())
        document["baseImageIds"] = [IMAGE]
        body = {k:v for k,v in document.items() if k != "id"}
        document["id"] = hashlib.sha256(graphics.canonical(body)).hexdigest()
        path = self.f.h.directory / "second-default.json"
        path.write_bytes(graphics.canonical(document));path.chmod(0o600)
        imports = self.root / ".xenoid/imports/rootfs-graphics"
        shutil.copytree(imports / self.f.new_id, imports / document["id"])
        graphics.activate_default(self.root,candidate_manifest_path=path)
        return document["id"]

    def test_default_is_opt_in_and_old_receipts_ignore_it(self):
        self.assertFalse(graphics._default_path(self.root).exists())
        self.assertEqual(graphics.manifest(self.root,state_path=self.state)["id"],self.f.old_id)
        self.activate()
        self.assertEqual(graphics.manifest(self.root)["id"],self.f.old_id)
        self.assertEqual(graphics.manifest(self.root,state_path=self.state)["id"],self.f.new_id)
        self.assertEqual(graphics.manifest(self.root,state_path=self.f.h.state)["id"],self.f.old_id)
        self.assertEqual(self.f.h.descriptor.read_bytes(),self.f.base_manifest_raw)

    def test_fresh_v1_remains_bound_after_default_changes_or_disappears(self):
        self.activate();self.assertTrue(self.apply()["ok"])
        receipt=graphics._load(self.state/graphics.RECEIPT)
        self.assertEqual(receipt["schema"],graphics.STATE_SCHEMA)
        self.assertIn("versionedManifestSha256",receipt)
        second=self.second_default()
        self.assertNotEqual(second,self.f.new_id)
        self.assertEqual(graphics.manifest(self.root,state_path=self.state)["id"],self.f.new_id)
        self.assertEqual(graphics.manifest(self.root,state_path=self.f.h.directory/"another-new")["id"],second)
        graphics._default_path(self.root).unlink()
        self.assertEqual(graphics.verify(self.root,self.image,IMAGE,UUID,self.state)["patchId"],self.f.new_id)

    def test_interrupted_fresh_apply_resumes_original_default(self):
        self.activate();self.f.populate.side_effect=RuntimeError("interrupted")
        with self.assertRaises(RuntimeError):self.apply()
        self.assertTrue((self.state/graphics.JOURNAL).exists())
        self.second_default()
        self.assertEqual(graphics.manifest(self.root,state_path=self.state)["id"],self.f.new_id)
        self.f.populate.side_effect=self.f.populate_stage
        self.assertEqual(self.apply()["patchId"],self.f.new_id)

    def test_missing_or_changed_versioned_manifest_does_not_follow_new_default(self):
        self.activate();self.apply();self.second_default()
        path=graphics._versioned_path(self.root,self.f.new_id)
        raw=path.read_bytes();path.unlink()
        with self.assertRaises(OSError):graphics.manifest(self.root,state_path=self.state)
        path.write_bytes(raw+b" ")
        with self.assertRaisesRegex(graphics.GraphicsPatchError,"versioned_manifest_changed"):
            graphics.manifest(self.root,state_path=self.state)

    def test_orphan_default_or_missing_payload_never_activates(self):
        self.activate()
        shutil.rmtree(self.root/".xenoid/imports/rootfs-graphics")
        self.assertFalse(graphics.enabled(self.root,self.state))
        with self.assertRaises(graphics.GraphicsPatchError):
            graphics.preflight(self.root,state_path=self.state)
        self.assertFalse(self.state.exists())

    def test_fresh_rollback_refuses_enable_into_changed_default(self):
        self.activate();self.apply();self.second_default()
        self.assertTrue(graphics.rollback(self.root,self.image,IMAGE,UUID,self.state)["ok"])
        self.assertFalse(graphics.enabled(self.root,self.state))
        self.assertEqual(graphics.manifest(self.root,state_path=self.state)["id"],self.f.new_id)
        before=(self.state/graphics.DISABLED).read_bytes()
        image_before=self.image.read_bytes()
        with self.assertRaisesRegex(graphics.GraphicsPatchError,"enable_default_conflict"):
            graphics.enable(self.root,self.state)
        self.assertEqual((self.state/graphics.DISABLED).read_bytes(),before)
        self.assertEqual(self.image.read_bytes(),image_before)

    def test_v2_upgrade_ignores_changed_default(self):
        self.f.upgrade();self.activate();self.second_default()
        self.assertEqual(graphics.manifest(self.root,state_path=self.f.h.state)["id"],self.f.new_id)

    def test_invalid_default_refuses_new_state_but_not_existing_base(self):
        self.activate()
        pointer=json.loads(graphics._default_path(self.root).read_bytes());pointer["manifestSha256"]="0"*64
        graphics._default_path(self.root).write_bytes(graphics.canonical(pointer))
        with self.assertRaisesRegex(graphics.GraphicsPatchError,"versioned_manifest_changed"):
            graphics.manifest(self.root,state_path=self.state)
        self.assertEqual(graphics.manifest(self.root,state_path=self.f.h.state)["id"],self.f.old_id)

    def test_activation_rejects_missing_payload_before_publishing_pointer(self):
        (self.root/".xenoid/imports/rootfs-graphics"/self.f.new_id/graphics.INPUT_TARGET).unlink()
        with self.assertRaises(graphics.GraphicsPatchError):self.activate()
        self.assertFalse(graphics._default_path(self.root).exists())
        self.assertFalse(graphics._versioned_path(self.root,self.f.new_id).exists())

    def test_conflicting_fresh_receipt_and_journal_hashes_refuse(self):
        self.activate();self.apply()
        value=graphics._load(self.state/graphics.RECEIPT)
        value.pop("appliedIdentity")
        value["versionedManifestSha256"]="0"*64
        (self.state/graphics.JOURNAL).write_bytes(graphics.canonical(value))
        with self.assertRaisesRegex(graphics.GraphicsPatchError,"state_mismatch"):
            graphics.manifest(self.root,state_path=self.state)

    def test_old_base_disable_marker_is_not_retargeted_by_new_default(self):
        graphics.rollback(self.root,self.f.h.image,IMAGE,UUID,self.f.h.state)
        self.activate()
        raw=(self.f.h.state/graphics.DISABLED).read_bytes()
        with self.assertRaisesRegex(graphics.GraphicsPatchError,"enable_default_conflict"):
            graphics.enable(self.root,self.f.h.state)
        self.assertEqual((self.f.h.state/graphics.DISABLED).read_bytes(),raw)


class GraphicsAbiSelectionTests(unittest.TestCase):
    """New selection paths use the real, unchanged public ELF checker.

    Files, hashes, XML, renames, journals and backup inodes are real TempFS.
    Android mounting/population/UUID probes remain explicitly controlled by
    the original transaction fixture; no runtime qualification is inferred.
    """

    def setUp(self):
        self.f = GraphicsUpgradeTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)

    def candidate_consumer(self, raw):
        path = graphics_abi.CONSUMERS[-1]
        row = next(r for r in self.f.h.rows if r['path'] == path)
        row.update(sha256=hashlib.sha256(raw).hexdigest(), bytes=len(raw))
        self.f.new_payloads[path] = raw
        self.f.save_candidate()

    def test_hash_matching_non_elf_import_stays_read_only(self):
        h = self.f.h
        directory = h.extracted_payload()
        row = next(r for r in h.rows if r['path'] == graphics_abi.PRODUCERS[0])
        raw = b'not an ELF producer despite matching manifest hash'
        (directory / row['path']).write_bytes(raw)
        row.update(sha256=hashlib.sha256(raw).hexdigest(), bytes=len(raw))
        h.body['files'] = h.rows
        h.descriptor.write_bytes(graphics.canonical({**h.body,
            'id': hashlib.sha256(graphics.canonical(h.body)).hexdigest()}))
        image = h.image.read_bytes(); inode = h.image.stat().st_ino
        state = {p.name:p.read_bytes() for p in h.state.iterdir() if p.is_file()}
        with self.assertRaisesRegex(graphics.GraphicsPatchError, 'graphics_linear_abi_'):
            graphics.validate_payload_directory(h.root, directory)
        self.assertEqual(h.image.read_bytes(), image)
        self.assertEqual(h.image.stat().st_ino, inode)
        self.assertEqual(state, {p.name:p.read_bytes() for p in h.state.iterdir() if p.is_file()})

    def test_retired_consumer_cannot_be_imported_upgraded_or_defaulted(self):
        self.candidate_consumer(elf(graphics_abi.RETIRED_GETTER))
        h = self.f.h
        root = h.root / '.xenoid/imports/rootfs-graphics' / self.f.new_id
        before = h.image.read_bytes(); inode = h.image.stat().st_ino
        for operation in (self.f.upgrade,
                          lambda: graphics.activate_default(h.root,
                              candidate_manifest_path=self.f.candidate_descriptor)):
            with self.subTest(operation=operation), self.assertRaisesRegex(
                    graphics.GraphicsPatchError, 'consumer_lookup_mismatch'):
                operation()
        # Canonical import also retains its original ABI rejection.
        old = h.descriptor.read_bytes()
        h.descriptor.write_bytes(self.f.candidate_descriptor.read_bytes())
        with self.assertRaisesRegex(graphics.GraphicsPatchError, 'consumer_lookup_mismatch'):
            graphics.validate_payload_directory(h.root, root)
        h.descriptor.write_bytes(old)
        self.assertEqual(h.image.read_bytes(), before)
        self.assertEqual(h.image.stat().st_ino, inode)
        self.assertFalse((h.state / graphics.JOURNAL).exists())
        self.assertFalse(graphics._default_path(h.root).exists())
        self.assertFalse(graphics._versioned_path(h.root, self.f.new_id).exists())
        self.f.populate.assert_not_called()

    def test_prior_v2_is_readable_and_owned_undoable_but_not_abi_exempt(self):
        self.candidate_consumer(elf(graphics_abi.RETIRED_GETTER))
        # Construct historical state from an engine without the public import
        # check; this controlled endpoint is not a candidate admission path.
        with patch.object(graphics_abi, 'validate_payload'):
            self.f.upgrade()
        h = self.f.h
        self.assertEqual(graphics.manifest(h.root, state_path=h.state)['id'], self.f.new_id)
        with self.assertRaisesRegex(graphics.GraphicsPatchError, 'consumer_lookup_mismatch'):
            graphics.preflight(h.root, state_path=h.state)
        with self.assertRaisesRegex(graphics.GraphicsPatchError, 'consumer_lookup_mismatch'):
            h.apply()
        with patch.object(graphics, '_payload', side_effect=AssertionError('undo imported payload')):
            result = self.f.rollback()
        self.assertTrue(result['originalInodeRestored'])
        self.assertEqual(h.image.stat().st_ino, self.f.old_inode)
        self.assertEqual((h.state / graphics.RECEIPT).read_bytes(), self.f.old_raw)
        self.assertEqual(self.f.old_backup.stat().st_ino, self.f.older_inode)

    def test_bad_default_cannot_retarget_an_existing_canonical_receipt(self):
        h = self.f.h
        old = (h.state / graphics.RECEIPT).read_bytes()
        self.candidate_consumer(elf(graphics_abi.RETIRED_GETTER))
        with self.assertRaisesRegex(graphics.GraphicsPatchError, 'consumer_lookup_mismatch'):
            graphics.activate_default(h.root, candidate_manifest_path=self.f.candidate_descriptor)
        self.assertEqual(graphics.manifest(h.root, state_path=h.state)['id'], self.f.old_id)
        self.assertEqual((h.state / graphics.RECEIPT).read_bytes(), old)
        self.assertTrue(graphics.verify(h.root, h.image, IMAGE, UUID, h.state)['ok'])


if __name__ == "__main__":
    unittest.main()
