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


IMAGE = "sha256:" + "a" * 64
OTHER_IMAGE = "sha256:" + "b" * 64
UUID = "11111111-2222-3333-4444-555555555555"
ORIGINAL = b"original synthetic rootfs"
PATCHED = b"patched synthetic rootfs"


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
            payload = ("payload " + name).encode()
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
            path.write_bytes(("payload " + row["path"]).encode())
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
        # This transaction fixture has text payloads; the separate ABI suite
        # uses real loader/ELF cases. Keep this test about read-only ordering.
        with patch("xenoid.graphics_abi.validate_payload") as abi_check:
            self.assertEqual(graphics.validate_payload_directory(self.root, directory),
                             {"ok": True, "selected": True, "patchId": self.patch_id})
        abi_check.assert_called_once_with(directory)
        self.assertEqual(self.image.stat().st_ino, inode)
        self.assertEqual(self.image.read_bytes(), ORIGINAL)
        self.assertFalse(self.state.exists())

    def test_matching_hashes_do_not_admit_a_non_elf_graphics_pair(self):
        directory = self.extracted_payload()
        before = {p.relative_to(directory): p.read_bytes()
                  for p in directory.rglob("*") if p.is_file()}
        with self.assertRaisesRegex(graphics.GraphicsPatchError, "graphics_linear_abi_"):
            graphics.validate_payload_directory(self.root, directory)
        self.assertEqual(before, {p.relative_to(directory): p.read_bytes()
                                 for p in directory.rglob("*") if p.is_file()})
        self.assertEqual(self.image.read_bytes(), ORIGINAL)
        self.assertFalse(self.state.exists())

    def test_valid_file_hashes_cannot_admit_an_old_consumer_lookup(self):
        from test_graphics_abi import elf
        from xenoid import graphics_abi

        directory = self.extracted_payload()
        for row in self.rows:
            if row["path"] in (*graphics_abi.PRODUCERS, *graphics_abi.CONSUMERS):
                name = (graphics_abi.RETIRED_GETTER if row["path"] == graphics_abi.CONSUMERS[-1]
                        else graphics_abi.GETTER)
                raw = elf(name)
                (directory / row["path"]).write_bytes(raw)
                row.update(sha256=hashlib.sha256(raw).hexdigest(), bytes=len(raw))
        patch_id = hashlib.sha256(graphics.canonical(self.body)).hexdigest()
        self.descriptor.write_bytes(graphics.canonical({**self.body, "id": patch_id}))
        with self.assertRaisesRegex(graphics.GraphicsPatchError, "consumer_lookup_mismatch"):
            graphics.validate_payload_directory(self.root, directory)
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

    def test_new_manifest_requires_all_25_paths_including_bluejay(self):
        self.assertEqual(len(graphics.TARGETS), 25)
        self.assertEqual(len(graphics.LEGACY_TARGETS), 22)
        self.assertIn("vendor/lib64/hw/gralloc.bluejay.so", graphics.TARGETS)
        self.assertIn("system/lib64/libcutils.so", graphics.TARGETS)
        self.assertIn("system/lib64/libcutils-original.so", graphics.TARGETS)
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
        with patch.object(graphics, "TARGETS", graphics.LEGACY_TARGETS):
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
            payload = ("payload " + name).encode()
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


if __name__ == "__main__":
    unittest.main()
