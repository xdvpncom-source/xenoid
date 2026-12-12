#!/usr/bin/env python3
"""Regression contracts for optional graphics changes outside the Docker image.

Run with PYTHONPATH=src:tests so the original transaction fixtures can import
their sibling ELF parser fixtures.
"""
from __future__ import annotations

import copy
from contextlib import nullcontext
import json
import os
from pathlib import Path
import runpy
import stat
import threading
from types import SimpleNamespace
import tempfile
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
contract = runpy.run_path(str(ROOT / "scripts/test-convergence.py"), run_name="graphics_contract")
backend = contract["backend"]
convergence = contract["convergence"]
healthy_snapshot = contract["healthy_snapshot"]
FakeManager = contract["FakeManager"]
PATCH_ID = "a" * 64


def plan_contract(root):
    snapshot = healthy_snapshot()
    baseline = convergence.ConvergencePlanner(FakeManager(root / "base", snapshot)).inspect()
    assert "rootfsGraphicsPatchId" not in baseline.to_dict()
    assert baseline.plan_digest == "9fb8bf32e2bdceceeec20f57792344dc56005b72e0c13e176926651b31c55c75"
    assert convergence.ConvergencePlan.from_dict(baseline.to_dict()).to_dict() == baseline.to_dict()
    snapshot["runtime"]["imageId"] = contract["IMAGE_ID"]
    snapshot["rootfsGraphicsPatchId"] = PATCH_ID
    snapshot["runtime"]["rootfsGraphicsPatchMatches"] = True
    snapshot["runtime"]["rootfsGraphicsImageCompatible"] = True
    manager = FakeManager(root / "selected", snapshot)
    matched = convergence.ConvergencePlanner(manager).inspect()
    assert matched.runtime_action == "reuse"
    assert matched.desired_image_input_sha256 == baseline.desired_image_input_sha256
    assert matched.desired_image_boot_input_sha256 == baseline.desired_image_boot_input_sha256
    assert matched.selected_image_record == baseline.selected_image_record
    assert matched.plan_digest != baseline.plan_digest
    assert convergence.ConvergencePlan.from_dict(matched.to_dict()).to_dict() == matched.to_dict()
    manager.snapshot["runtime"]["rootfsGraphicsPatchMatches"] = False
    missing = convergence.ConvergencePlanner(manager).inspect()
    assert missing.runtime_action == "recreate"
    assert missing.image_action == "reuse-selected"
    assert "rootfs_graphics_patch_required" in missing.recreate_reasons
    assert missing.selected_image_record["imageId"] == contract["IMAGE_ID"]
    manager.snapshot["desiredImageInputSha256"] = "f" * 64
    manager.snapshot["runtime"]["rootfsGraphicsImageCompatible"] = False
    try:
        convergence.ConvergencePlanner(manager).inspect()
    except convergence.ConvergenceError as error:
        assert error.code == "graphics_patch_base_inputs_changed"
    else:
        raise AssertionError("changed image inputs accepted")
    assert not any(name in {"remove", "storage", "create"} for name, _ in manager.calls)
    manager.snapshot["runtime"]["rootfsGraphicsImageCompatible"] = True
    compatible = convergence.ConvergencePlanner(manager).inspect()
    assert compatible.image_action == "reuse-selected"
    assert compatible.desired_image_input_sha256 == "f" * 64
    assert compatible.selected_image_record["inputSha256"] != "f" * 64
    manager.snapshot["runtime"]["state"] = "stopped"
    manager.snapshot["runtime"]["createSpecMatches"] = False
    stopped = convergence.ConvergencePlanner(manager).inspect()
    assert stopped.runtime_action == "recreate" and stopped.image_action == "reuse-selected"
    assert "runtime_image_input_mismatch" not in stopped.recreate_reasons
    manager.snapshot["desiredImageBootInputSha256"] = "9" * 64
    try:
        convergence.ConvergencePlanner(manager).inspect()
    except convergence.ConvergenceError as error:
        assert error.code == "graphics_patch_base_inputs_changed"
    else:
        raise AssertionError("changed boot inputs accepted")


def storage_contract(root):
    recorded = []
    fake = SimpleNamespace(
        context=SimpleNamespace(project_root=root),
        ensure_instance_storage=lambda **kwargs: recorded.append("storage") or {"ok": True},
        _rootfs_graphics_patch=lambda action: recorded.append(action) or {"ok": True},
        lease=object(),
    )
    state = {"state": "committed", "filesystemUuid": contract["DATA_UUID"],
             "rootfsFilesystemUuid": contract["ROOTFS_UUID"]}
    fake._committed_storage_uuids = backend.RuntimeManager._committed_storage_uuids
    with patch.object(backend, "_rootfs_graphics_selected", return_value=True), \
            patch.object(backend, "StorageStateStore") as store:
        store.return_value.load.return_value = state
        result = backend.RuntimeManager.converge_storage(fake)
    assert result["ok"] is True and recorded == ["storage"]
    assert result["dataUuid"] == contract["DATA_UUID"]
    assert result["rootfsUuid"] == contract["ROOTFS_UUID"]
    recorded.clear()
    with patch.object(backend, "_rootfs_graphics_selected", return_value=False), \
            patch.object(backend, "StorageStateStore") as store:
        store.return_value.load.return_value = state
        assert backend.RuntimeManager.converge_storage(fake)["ok"] is True
    assert recorded == ["storage"]


def start_order_contract():
    """Capture a fresh rollback baseline only after the existing host guard."""
    container_id = "b" * 64
    stock = b"stock extra_free_kbytes producer\n"
    guarded = b"existing manager host-memory guard\n"

    def exercise(*, selected=True, running=False, fail=None):
        events = []
        rootfs = {"guard": guarded if running else stock,
                  "graphics": "patched" if running else "original"}
        backup = {}
        owned = {"Id": container_id, "Image": contract["IMAGE_ID"],
                 "State": {"Running": running}}

        def host_guard(expected):
            assert expected == container_id
            events.append("guard")
            if fail == "guard":
                return {"ok": False, "error": "test_guard_failed"}
            # The real Manager normalizes STOCK and leaves GUARD unchanged.
            if rootfs["guard"] == stock:
                assert not owned["State"]["Running"]
                rootfs["guard"] = guarded
            return {"ok": True}

        def graphics(action="verify"):
            events.append(action)
            if fail == action:
                return {"ok": False, "error": "test_" + action + "_failed"}
            if action == "apply":
                assert not owned["State"]["Running"]
                backup.update(copy.deepcopy(rootfs))
                rootfs["graphics"] = "patched"
            elif action == "verify":
                assert rootfs["graphics"] == "patched"
            return {"ok": True}

        def start(command, **kwargs):
            assert "docker start " + container_id in command
            events.append("start")
            owned["State"]["Running"] = True
            return SimpleNamespace(returncode=0, stderr="")

        manager = SimpleNamespace(
            ensure_instance_lease=lambda: None,
            _owned_container_record=lambda: (owned, None),
            _container_matches_lease=lambda value: value is owned,
            _qa_host_vm_isolation=host_guard,
            _rootfs_graphics_patch=graphics,
            proxy_bootstrap_quarantine=lambda: {"ok": True},
            _shared_protection_engine_lock=nullcontext,
            shared_protection_manager=lambda: SimpleNamespace(status=lambda: {"ok": True}),
            _shared_protection_engine_shell=start,
            _qa_memory_headroom=lambda expected: {"ok": True},
            _republish_statfs_fsid_after_start=lambda result: None,
        )
        with patch.object(backend, "_rootfs_graphics_selected", return_value=selected):
            result = backend.RuntimeManager.start_owned_container(
                manager, expected_container_id=container_id, wait=False)
        return result, events, rootfs, backup, host_guard

    result, events, rootfs, backup, host_guard = exercise()
    assert result["ok"] is True
    assert events == ["resume", "guard", "apply", "verify", "start"]
    assert backup == {"guard": guarded, "graphics": "original"}
    # A later cold rollback restores the already-normalized baseline; the
    # ordinary Manager guard then leaves the exact saved content unchanged.
    rootfs.clear()
    rootfs.update(copy.deepcopy(backup))
    before = copy.deepcopy(rootfs)
    assert host_guard(container_id)["ok"] is True and rootfs == before

    for failure, expected in (("resume", ["resume"]),
                              ("guard", ["resume", "guard"]),
                              ("apply", ["resume", "guard", "apply"]),
                              ("verify", ["resume", "guard", "apply", "verify"])):
        result, events, _, _, _ = exercise(fail=failure)
        assert result["ok"] is False and events == expected
        assert "start" not in events

    result, events, rootfs, backup, _ = exercise(running=True)
    assert result["ok"] is True and result["alreadyRunning"] is True
    assert events == ["verify", "guard"] and backup == {}
    assert rootfs == {"guard": guarded, "graphics": "patched"}
    result, events, _, _, _ = exercise(running=True, fail="verify")
    assert result["ok"] is False and events == ["verify"]

    result, events, rootfs, backup, _ = exercise(selected=False)
    assert result["ok"] is True and events == ["guard", "start"]
    assert rootfs == {"guard": guarded, "graphics": "original"} and backup == {}


def interrupted_start_contract():
    """Resume real file publication before a host guard needs the rootfs path."""
    from xenoid import graphics_patch

    fixtures = runpy.run_path(str(ROOT / "tests/test_graphics_patch.py"), run_name="graphics_fixtures")
    for corruption in (None, "invalid", "symlink"):
        fixture = fixtures["GraphicsPatchTests"]()
        fixture.setUp()
        try:
            image = fixture.directory / backend.ROOTFS_IMAGE_NAME
            fixture.image.rename(image)
            fixture.image = image
            fixture.state = fixture.directory / "graphics-patch"
            marker = fixture.directory / "xenoid-rootfs.img.sha256"
            marker.write_text(fixtures["IMAGE"] + "\n")
            inode = image.stat().st_ino
            # The actual transaction renames original -> backup, then fails
            # before stage -> original. Android's expected path is now absent.
            fixture.interrupt_before_stage_publish()
            assert not image.exists()
            journal = fixture.state / graphics_patch.JOURNAL
            if corruption == "invalid":
                journal.write_text("{}")
            elif corruption == "symlink":
                journal.unlink()
                journal.symlink_to(marker)
            events = []
            container_id = "b" * 64
            owned = {"Id": container_id, "Image": fixtures["IMAGE"], "State": {"Running": False}}
            volume = {"Mountpoint": str(fixture.directory)}

            def guard(expected):
                events.append("guard")
                assert image.exists() and image.read_bytes() == fixtures["PATCHED"]
                return {"ok": True}

            def start(command, **kwargs):
                events.append("start")
                owned["State"]["Running"] = True
                return SimpleNamespace(returncode=0, stderr="")

            manager = SimpleNamespace(
                context=SimpleNamespace(project_root=fixture.root, state_root=fixture.directory),
                lease=SimpleNamespace(volume_name="owned-volume"),
                ensure_instance_lease=lambda: None,
                _owned_container_record=lambda: (owned, None),
                _container_matches_lease=lambda value: value is owned,
                rootfs_graphics_patch_identity=lambda: fixture.patch_id,
                _inspect_docker_object=lambda kind, name: (volume, None),
                _volume_matches_lease=lambda value: value is volume,
                rootfs_graphics_image_selection=lambda: {"selected": {"imageId": fixtures["IMAGE"]}},
                _qa_host_vm_isolation=guard,
                proxy_bootstrap_quarantine=lambda: {"ok": True},
                _shared_protection_engine_lock=nullcontext,
                shared_protection_manager=lambda: SimpleNamespace(status=lambda: {"ok": True}),
                _shared_protection_engine_shell=start,
                _qa_memory_headroom=lambda expected: {"ok": True},
                _republish_statfs_fsid_after_start=lambda result: None,
            )

            def graphics(action="verify"):
                events.append(action)
                return backend.RuntimeManager._rootfs_graphics_patch(manager, action)

            manager._rootfs_graphics_patch = graphics
            with patch.object(backend, "_rootfs_graphics_selected", return_value=True), \
                    patch.object(backend, "StorageStateStore") as store:
                store.return_value.load.return_value = {
                    "state": "committed", "rootfsFilesystemUuid": fixtures["UUID"]}
                result = backend.RuntimeManager.start_owned_container(
                    manager, expected_container_id=container_id, wait=False)
            if corruption is not None:
                assert result["ok"] is False and events == ["resume"]
                assert not image.exists()
                continue
            assert result["ok"] is True
            assert events == ["resume", "guard", "apply", "verify", "start"]
            assert fixture.verify()["ok"] is True
            restored = graphics_patch.rollback(
                fixture.root, image, fixtures["IMAGE"], fixtures["UUID"], fixture.state)
            assert restored["ok"] is True and image.stat().st_ino == inode
            assert image.read_bytes() == fixtures["ORIGINAL"]
        finally:
            fixture.doCleanups()


def executor_recovery_contract():
    """Explicit up recovers the real rename gap before its first observation."""
    from xenoid import graphics_patch

    fixtures = runpy.run_path(str(ROOT / "tests/test_graphics_patch.py"), run_name="executor_fixtures")
    for failure in (None, "native-journal", "regeneration-journal", "data"):
        fixture = fixtures["GraphicsPatchTests"]()
        fixture.setUp()
        fixture.enterContext(patch.object(os, "getuid", return_value=0))
        try:
            fixture.image.rename(fixture.directory / backend.ROOTFS_IMAGE_NAME)
            fixture.image = fixture.directory / backend.ROOTFS_IMAGE_NAME
            fixture.state = fixture.directory / "graphics-patch"
            (fixture.directory / "xenoid-rootfs.img.sha256").write_text(fixtures["IMAGE"] + "\n")
            data = fixture.directory / "data-sentinel"
            data.write_bytes(b"same data and inode before and after recovery")
            data_before = (data.stat().st_ino, data.read_bytes())
            fixture.interrupt_before_stage_publish()
            events = []
            owned = {"Id": "b" * 64, "Image": fixtures["IMAGE"], "State": {"Running": False}}
            volume = {"Mountpoint": str(fixture.directory)}
            actual = SimpleNamespace(
                context=SimpleNamespace(project_root=fixture.root, state_root=fixture.directory),
                lease=SimpleNamespace(volume_name="owned-volume"),
                _owned_container_record=lambda: (owned, None),
                rootfs_graphics_patch_identity=lambda: fixture.patch_id,
                _inspect_docker_object=lambda kind, name: (volume, None),
                _volume_matches_lease=lambda value: value is volume,
                _inspect_volume_image=lambda value: {"ok": failure != "data", "filesystemUuid": fixtures["UUID"]},
                rootfs_graphics_image_selection=lambda: {"selected": {"imageId": fixtures["IMAGE"]}},
            )
            actual._rootfs_graphics_patch = lambda action, **kwargs: backend.RuntimeManager._rootfs_graphics_patch(actual, action, **kwargs)
            snapshot = healthy_snapshot()
            snapshot["runtime"]["storageValid"] = False
            manager = FakeManager(fixture.directory, snapshot)

            def recover(**kwargs):
                assert manager.calls[-1] == ("lock", "enter")
                events.append("recover")
                result = backend.RuntimeManager.resume_rootfs_graphics_patch(actual, **kwargs)
                if result.get("ok") is True:
                    manager.snapshot["runtime"]["storageValid"] = True
                return result

            manager.resume_rootfs_graphics_patch = recover
            executor = convergence.ConvergenceExecutor(
                manager, live_acceptance=contract["FakeAcceptance"](manager),
                artifact_builder=contract["FakeArtifacts"](manager))
            with patch.object(backend, "StorageStateStore") as store, \
                    patch.object(backend, "RegenerationJournal") as regeneration:
                store.return_value.load.return_value = {
                    "state": "committed", "filesystemUuid": fixtures["UUID"],
                    "rootfsFilesystemUuid": fixtures["UUID"]}
                regeneration.return_value.load.return_value = None
                dry = executor.run(skip_build=True, dry_run=True)
                assert dry["ok"] is False and events == [] and not fixture.image.exists()
                if failure == "native-journal":
                    executor.journal.path.write_text("{}")
                    executor.journal.path.chmod(0o600)
                if failure == "regeneration-journal":
                    regeneration.return_value.load.side_effect = backend.IdentityError(
                        "device_regeneration_state_invalid", "invalid fixture")
                result = executor.run(skip_build=True)
            if failure is not None:
                assert result["ok"] is False and not fixture.image.exists()
                assert events == ([] if failure == "native-journal" else ["recover"])
            else:
                assert result["ok"] is True and events == ["recover"]
                assert result["before"] == result["after"]
                assert fixture.verify()["ok"] is True
            assert (data.stat().st_ino, data.read_bytes()) == data_before
        finally:
            fixture.doCleanups()


def recovery_binding_contract(root):
    from xenoid import graphics_patch

    manager = SimpleNamespace(context=SimpleNamespace(project_root=root, state_root=root),
                              lease=SimpleNamespace(volume_name="owned-volume"))
    with patch.object(graphics_patch, "pending", return_value=False):
        assert backend.RuntimeManager.resume_rootfs_graphics_patch(manager)["ok"] is True
        assert backend.RuntimeManager._rootfs_graphics_patch(manager, "resume")["resumed"] is False
    owned = {"Id": "b" * 64, "State": {"Running": False}}
    selected = {"imageId": contract["IMAGE_ID"], "inputSha256": "c" * 64, "bootInputSha256": "d" * 64}
    manager._owned_container_record = lambda: (owned, None)
    manager._inspect_docker_object = lambda kind, name: ({}, None)
    manager._volume_matches_lease = lambda value: True
    manager._inspect_volume_image = lambda value: {"ok": True, "filesystemUuid": contract["DATA_UUID"]}
    manager.rootfs_graphics_image_selection = lambda: {"selected": selected}
    manager.rootfs_graphics_patch_identity = lambda: PATCH_ID
    recovered = []
    manager._rootfs_graphics_patch = lambda action, **kwargs: recovered.append(action) or {"ok": True}
    journal = {"plan": {"rootfsGraphicsPatchId": PATCH_ID}, "oldContainerId": owned["Id"],
               "selectedImageInputSha256": selected["inputSha256"],
               "selectedImageBootInputSha256": selected["bootInputSha256"],
               "observedDataUuid": contract["DATA_UUID"], "observedRootfsUuid": contract["ROOTFS_UUID"]}
    with patch.object(graphics_patch, "pending", return_value=True), \
            patch.object(backend, "RegenerationJournal") as regeneration, \
            patch.object(backend, "StorageStateStore") as store:
        regeneration.return_value.load.return_value = None
        store.return_value.load.return_value = {"state": "committed", "filesystemUuid": contract["DATA_UUID"],
                                                "rootfsFilesystemUuid": contract["ROOTFS_UUID"]}
        assert backend.RuntimeManager.resume_rootfs_graphics_patch(manager, journal_state=journal)["ok"] is True
        assert recovered == ["resume"]
        for key in ("oldContainerId", "selectedImageInputSha256", "selectedImageBootInputSha256",
                    "observedDataUuid", "observedRootfsUuid"):
            recovered.clear()
            changed = {**journal, key: "changed"}
            result = backend.RuntimeManager.resume_rootfs_graphics_patch(manager, journal_state=changed)
            assert result["ok"] is False and recovered == []
        recovered.clear()
        owned["State"]["Running"] = True
        result = backend.RuntimeManager.resume_rootfs_graphics_patch(manager, journal_state=journal)
        assert result["error"] == "graphics_patch_runtime_running" and recovered == []


def recovery_heartbeat_contract(root):
    manager = FakeManager(root / "heartbeat", healthy_snapshot())
    signalled = threading.Event()
    recovering = False

    def recover(**kwargs):
        nonlocal recovering
        recovering = True
        try:
            assert signalled.wait(2), "no progress heartbeat during graphics recovery"
        finally:
            recovering = False
        return {"ok": True}

    def progress(record):
        if recovering and record.get("state") == "running":
            signalled.set()

    manager.resume_rootfs_graphics_patch = recover
    with patch.object(convergence, "HEARTBEAT_SECONDS", 0.01):
        result = convergence.ConvergenceExecutor(
            manager, live_acceptance=contract["FakeAcceptance"](manager),
            artifact_builder=contract["FakeArtifacts"](manager)).run(progress=progress, skip_build=True)
    assert result["ok"] is True and signalled.is_set()


def live_contract(root):
    from xenoid import graphics, graphics_patch

    identity = {"event": "gl_identity", "major": 3, "minor": 2, "vendor": "Mesa",
                "renderer": "llvmpipe", "version": "OpenGL ES 3.2"}
    summary = {"event": "summary", "schema": "dev.xenoid.graphics-capabilities/v1", "passed": True,
               "real_es32_context": True, "essl320_geometry_and_tessellation": True,
               "native_fence_export_import_wait_readback": True, "completed_iterations": 4, "no_fd_growth": True}
    gl = "\n".join(map(json.dumps, [{"event": "process_identity", "uid": 2000, "euid": 2000}, identity, summary]))
    vk = {"schema": "dev.xenoid.vulkan-capabilities/v1", "status": "PASS", "uid": 2000, "euid": 2000,
          "driver_path": "/system/lib64/libvulkan.so", "devices": [{"device_name": "llvmpipe",
          "command_buffer_fence_readback": {"status": "PASS", "verified_words": 1024, "mismatches": 0,
                                             "fence_unsignaled_signaled_reset_reuse_verified": True}}]}
    owned = {"Id": "b" * 64, "Image": contract["IMAGE_ID"],
             "State": {"Running": True, "Pid": 101, "StartedAt": "one"}}
    state_root = root / "live-observer-instance"
    state_root.mkdir(mode=0o700)
    manager = SimpleNamespace(context=SimpleNamespace(project_root=ROOT, state_root=state_root),
                              _rootfs_graphics_patch=lambda: {"ok": True},
                              _owned_container_record=lambda: (copy.deepcopy(owned), None))
    calls = []

    def execute(args, **kwargs):
        calls.append((args, kwargs))
        return {"ok": True, "stdout": gl if "graphics-probe" in args[0] else json.dumps(vk)}

    manager.docker_exec = execute
    descriptor = {"id": PATCH_ID, "files": [{"path": "system/bin/xenoid-graphics-probe"},
                                               {"path": "system/bin/xenoid-vulkan-probe"}]}
    with patch.object(graphics_patch, "manifest", return_value=descriptor) as selected_manifest:
        result = graphics.RootfsGraphicsOverlay(manager).observe()
        assert result["ok"] is True and result["backend"] == "mesa-rootfs"
        assert result["baseImageId"] == contract["IMAGE_ID"]
        assert all(kwargs["user"] == "2000:2000" for _, kwargs in calls)
        selected_manifest.assert_called_once_with(ROOT, state_path=state_root / "graphics-patch")
        vk["devices"][0]["command_buffer_fence_readback"]["mismatches"] = 1
        assert graphics.RootfsGraphicsOverlay(manager).observe()["ok"] is False


def local_engine_contract(root):
    from xenoid import graphics_patch

    state_root = root / "preflight-instance"
    state_root.mkdir(mode=0o700)
    manager = SimpleNamespace(
        cfg=SimpleNamespace(docker_context="", graphics_backend="angle"),
        context=SimpleNamespace(project_root=root, instance_name="phone-1", state_root=state_root),
        should_use_colima=lambda: False,
    )
    manager.effective_docker_context = lambda: backend.RuntimeManager.effective_docker_context(manager)
    manager.docker_env = lambda: backend.RuntimeManager.docker_env(manager)
    manager.docker_base_cmd = lambda: backend.RuntimeManager.docker_base_cmd(manager)
    with patch.dict(os.environ, {"DOCKER_HOST": "tcp://example.invalid:2375", "DOCKER_CONTEXT": "remote"}), \
            patch.object(backend, "_rootfs_graphics_selected", return_value=True), \
            patch.object(backend, "host_info", return_value={"system": "Linux"}), \
            patch.object(backend.os, "geteuid", return_value=0), \
            patch.object(backend, "which", return_value="docker"), \
            patch.object(backend, "run", return_value=SimpleNamespace(
                returncode=0, stdout="unix:///var/run/docker.sock\n")) as execute, \
            patch.object(backend.Path, "is_symlink", return_value=False), \
            patch.object(backend.Path, "stat", return_value=SimpleNamespace(st_mode=stat.S_IFCHR)), \
            patch.object(backend.os, "open", return_value=100) as opened, \
            patch.object(backend.os, "close"), \
            patch.object(graphics_patch, "preflight", return_value={"patchId": PATCH_ID}) as preflight:
        assert backend.RuntimeManager.rootfs_graphics_patch_identity(manager) == PATCH_ID
        preflight.assert_called_once_with(root, state_path=state_root / "graphics-patch")
        assert execute.call_args.args[0][:3] == ["docker", "--context", "default"]
        environment = execute.call_args.kwargs["env"]
        assert "DOCKER_HOST" not in environment and environment["DOCKER_CONTEXT"] == "default"
        opened.reset_mock()
        preflight.reset_mock()
        execute.return_value = SimpleNamespace(returncode=0, stdout="ssh://example.invalid\n")
        try:
            backend.RuntimeManager.rootfs_graphics_patch_identity(manager)
        except graphics_patch.GraphicsPatchError as error:
            assert error.code == "graphics_patch_engine_unsupported"
        else:
            raise AssertionError("remote engine accepted for local rootfs mutation")
        opened.assert_not_called()
        preflight.assert_not_called()


def disabled_contract(root):
    from xenoid import graphics_patch

    manager = SimpleNamespace(context=SimpleNamespace(project_root=root, state_root=root / "state"))
    with patch.object(graphics_patch, "enabled", return_value=False) as enabled, \
            patch.object(backend, "run") as execute:
        assert backend._rootfs_graphics_selected(manager) is False
        assert backend.RuntimeManager.rootfs_graphics_patch_identity(manager) is None
        enabled.assert_called_with(root, root / "state/graphics-patch")
        execute.assert_not_called()


def compatible_image_contract(root):
    from xenoid import graphics_patch

    selected = {"inputSha256": "1" * 64, "bootInputSha256": "2" * 64,
                "imageId": contract["IMAGE_ID"], "baseImageId": "sha256:" + "3" * 64,
                "derivedTag": "xenoid:test", "daemonSeedContract": {
                    "packageName": "dev.xenoid.daemon", "sharedUserId": "android.uid.system",
                    "signingLineageSha256": "4" * 64, "versionCode": 1}}
    desired = copy.deepcopy(selected)
    desired["inputSha256"] = "5" * 64
    desired["daemonSeedContract"]["versionCode"] = 2
    current = {"Id": "6" * 64, "Image": selected["imageId"]}
    volume = {"Mountpoint": str(root / "volume")}
    labels = {backend._RUNTIME_SCHEMA_LABEL: "1", backend._RUNTIME_INPUT_LABEL: selected["inputSha256"],
              backend._RUNTIME_BOOT_INPUT_LABEL: selected["bootInputSha256"],
              backend._RUNTIME_BASE_IMAGE_LABEL: selected["baseImageId"]}
    image = {"Id": selected["imageId"], "Architecture": "arm64", "Config": {"Labels": labels}}
    manager = SimpleNamespace(context=SimpleNamespace(project_root=root, state_root=root / "state"),
                              lease=SimpleNamespace(volume_name="volume"), _selected_runtime_image=None,
                              ensure_instance_lease=lambda: None,
                              _owned_container_record=lambda: (current, "" if current else "instance container does not exist"),
                              _volume_matches_lease=lambda value: value == volume,
                              _inspect_docker_object=lambda kind, name: (volume if kind == "volume" else image,
                                                                       SimpleNamespace(returncode=0)),
                              _runtime_image_builder=lambda: SimpleNamespace(lookup=lambda key: selected if key == selected["inputSha256"] else None),
                              _observe_artifact_records=lambda: ([], [], object()),
                              _observe_desired_runtime_image=lambda *args, **kwargs: (desired, selected, None),
                              _runtime_seed_incompatibility=backend.RuntimeManager._runtime_seed_incompatibility)
    manager._select_convergence_image = lambda record: backend.RuntimeManager._select_convergence_image(manager, record)
    invoke = lambda **kwargs: backend.RuntimeManager.rootfs_graphics_image_selection(manager, **kwargs)
    storage = {"state": "committed", "filesystemUuid": contract["DATA_UUID"],
               "rootfsFilesystemUuid": contract["ROOTFS_UUID"]}
    with patch.object(backend, "StorageStateStore") as store, \
            patch.object(graphics_patch, "_read", return_value=(selected["imageId"] + "\n").encode()):
        store.return_value.load.return_value = storage
        result = invoke()
        assert result["selected"]["inputSha256"] == "1" * 64
        assert result["desired"]["inputSha256"] == "5" * 64
        desired["daemonSeedContract"]["versionCode"] = 0
        try:
            invoke()
        except graphics_patch.GraphicsPatchError as error:
            assert error.code == "graphics_patch_base_inputs_changed"
        else:
            raise AssertionError("daemon downgrade accepted")
        desired["daemonSeedContract"]["versionCode"] = 2
        desired["bootInputSha256"] = "7" * 64
        try:
            invoke()
        except graphics_patch.GraphicsPatchError as error:
            assert error.code == "graphics_patch_base_inputs_changed"
        else:
            raise AssertionError("boot drift accepted")
        desired["bootInputSha256"] = selected["bootInputSha256"]
        current = None
        assert invoke()["selected"]["imageId"] == selected["imageId"]
        manager._selected_runtime_image = None
        pending = {"plan": {"rootfsGraphicsPatchId": PATCH_ID},
                   "selectedImageInputSha256": selected["inputSha256"],
                   "selectedImageBootInputSha256": selected["bootInputSha256"],
                   "observedDataUuid": contract["DATA_UUID"], "observedRootfsUuid": contract["ROOTFS_UUID"]}
        with patch.object(convergence.ConvergenceJournal, "for_manager") as journal, \
                patch.object(graphics_patch, "manifest", return_value={"id": PATCH_ID}):
            journal.return_value.load.return_value = pending
            assert invoke()["selected"]["imageId"] == selected["imageId"]
            manager._selected_runtime_image = None
            pending["observedDataUuid"] = "different"
            try:
                invoke()
            except graphics_patch.GraphicsPatchError as error:
                assert error.code == "graphics_patch_image_binding_unavailable"
            else:
                raise AssertionError("detached journal data drift accepted")


def preserve_image_contract(root):
    retained = {"imageId": contract["IMAGE_ID"], "derivedTag": "xenoid:retained",
                "inputSha256": "1" * 64, "bootInputSha256": "2" * 64}
    calls = []
    manager = SimpleNamespace(context=SimpleNamespace(project_root=root), lease=SimpleNamespace(volume_name="data"),
                              cfg=SimpleNamespace(google_services_provider="none"), docker_env=lambda: {},
                              remote_docker_ssh_cmd=lambda: [],
                              selected_runtime_image=lambda **kwargs: (_ for _ in ()).throw(AssertionError("desired image lookup")))
    manager.rootfs_graphics_image_selection = lambda record=None: calls.append(record) or {"selected": retained}
    with patch.object(backend, "_rootfs_graphics_selected", return_value=True), \
            patch.object(backend, "run", return_value=SimpleNamespace(returncode=0, stdout="geometry", stderr="")) as run, \
            patch.object(backend, "parse_storage_result", return_value={"filesystemUuid": contract["DATA_UUID"]}):
        result = backend.RuntimeManager._run_storage_image_action(manager, "preserve")
        assert result["ok"] is True and calls == [None, retained]
        assert run.call_args.args[0][1] == "xenoid:retained"
        calls.clear()
        manager.rootfs_graphics_image_selection = lambda record=None: {"selected": retained if record is None else {**retained, "imageId": "sha256:" + "9" * 64}}
        result = backend.RuntimeManager._run_storage_image_action(manager, "preserve")
        assert result["ok"] is False and result["error"] == "runtime_image_input_changed"


def main():
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        plan_contract(root)
        storage_contract(root)
        start_order_contract()
        interrupted_start_contract()
        executor_recovery_contract()
        recovery_binding_contract(root)
        recovery_heartbeat_contract(root)
        local_engine_contract(root)
        disabled_contract(root)
        compatible_image_contract(root)
        preserve_image_contract(root)
        live_contract(root)
    print(json.dumps({"ok": True, "checks": ["legacy-plan-unchanged", "patch-plan-pinned", "same-image",
                                               "storage-before-start", "fresh-guard-before-patch-backup",
                                               "guard-and-patch-failure-block-start", "running-patch-verify-only",
                                               "interrupted-publication-resumes-before-guard",
                                               "explicit-up-recovery-before-storage-observation",
                                               "recovery-binds-native-journal-and-storage",
                                               "recovery-keeps-progress-heartbeat",
                                               "public-live-probes", "local-engine-preflight",
                                               "disabled-patch-retains-default", "compatible-retained-image-and-journal",
                                               "preserve-retains-verified-image"]}))


if __name__ == "__main__":
    main()
