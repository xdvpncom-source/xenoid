"""Apply an immutable graphics payload to a stopped instance's root filesystem."""

from __future__ import annotations

from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile
import xml.etree.ElementTree as ET
from typing import Any


SCHEMA = "dev.xenoid.rootfs-graphics-patch/v1"
STATE_SCHEMA = "dev.xenoid.rootfs-graphics-state/v1"
UPGRADE_SCHEMA = "dev.xenoid.rootfs-graphics-state/v2"
ROLLBACK_SCHEMA = "dev.xenoid.rootfs-graphics-upgrade-rollback/v1"
DEFAULT_SCHEMA = "dev.xenoid.rootfs-graphics-default/v1"
DISABLED_SCHEMA = "dev.xenoid.rootfs-graphics-disabled/v1"
SHA = re.compile(r"[0-9a-f]{64}")
IMAGE = re.compile(r"sha256:[0-9a-f]{64}")
UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
LIBRARIES = {
    "vendor/lib64/egl/" + name for name in
    ("libEGL_mesa.so", "libGLESv1_CM_mesa.so", "libGLESv2_mesa.so")
} | {
    "vendor/lib64/" + name for name in
    ("libgallium_dri.so", "libdrm.so", "libLLVM.so", "libc++_shared.so")
} | {"vendor/lib64/hw/" + name for name in ("vulkan.lvp.so", "gralloc.redroid.so", "gralloc.raven.so")}
PROGRAMS = {"vendor/bin/gpu_config.sh", "system/bin/xenoid-mesa-device-permissions"} | {
    "system/bin/xenoid-" + name for name in
    ("graphics-probe", "vulkan-probe", "vulkan-stage-readback-probe", "vulkan-sync-fd-probe",
     "vulkan-ahb-image-probe", "vulkan-msaa8-probe", "vulkan-etc2-sampling-probe",
     "vulkan-astc-sampling-probe", "vulkan-etc2-mip-probe")
}
TARGETS = LIBRARIES | PROGRAMS | {"system/etc/init/xenoid-mesa-device.rc"}
# Read old transaction records so the original 22-file deployment remains
# recoverable. New manifests must cover the app-visible Bluejay allocator too.
LEGACY_TARGETS = frozenset(TARGETS)
TARGETS = TARGETS | {"vendor/lib64/hw/gralloc.bluejay.so"}
TARGETS = TARGETS | {"system/lib64/libcutils.so", "system/lib64/libcutils-original.so"}
PREVIOUS_TARGETS = frozenset(TARGETS)
INPUT_TARGET = "system/bin/xenoid-input"
UPGRADE_LIBRARIES = frozenset({"vendor/lib64/libgallium_dri.so", "vendor/lib64/hw/vulkan.lvp.so"})
PROGRAMS = PROGRAMS | {INPUT_TARGET}
TARGETS = TARGETS | {INPUT_TARGET}
PRE_MULTITOUCH_TARGETS = frozenset(TARGETS)
MULTITOUCH_TARGET = "system/etc/permissions/xenoid-multitouch.xml"
MULTITOUCH_FEATURES = frozenset({"android.hardware.touchscreen.multitouch",
    "android.hardware.touchscreen.multitouch.distinct", "android.hardware.touchscreen.multitouch.jazzhand"})
TARGETS = TARGETS | {MULTITOUCH_TARGET}
RECEIPT = "graphics-patch.json"
JOURNAL = "graphics-patch-journal.json"
DISABLED = "graphics-patch-disabled.json"


class GraphicsPatchError(RuntimeError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def require(ok: bool, code: str) -> None:
    if not ok:
        raise GraphicsPatchError("graphics_patch_" + code)


def canonical(value: Any) -> bytes:
    return (json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
                       allow_nan=False) + "\n").encode("ascii")


def _decode(raw: bytes) -> dict[str, Any]:
    def unique(pairs):
        result = {}
        for key, value in pairs:
            require(key not in result, "duplicate_key")
            result[key] = value
        return result
    try:
        value = json.loads(raw, object_pairs_hook=unique)
    except (ValueError, UnicodeError):
        raise GraphicsPatchError("graphics_patch_json_invalid") from None
    require(isinstance(value, dict), "json_invalid")
    return value


def _parents(path: Path) -> None:
    require(path.is_absolute(), "path_invalid")
    for parent in reversed(path.parents):
        info = parent.lstat()
        require(stat.S_ISDIR(info.st_mode) and info.st_uid == 0
                and (not info.st_mode & 0o022 or info.st_mode & stat.S_ISVTX),
                "parent_untrusted")


def _regular(path: Path, maximum: int | None = None) -> os.stat_result:
    _parents(path)
    info = path.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_uid == 0 and info.st_nlink == 1
            and not info.st_mode & 0o022 and (maximum is None or info.st_size <= maximum),
            "file_untrusted")
    return info


def _read(path: Path, maximum: int) -> bytes:
    before = _regular(path, maximum)
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        opened = os.fstat(stream.fileno())
        raw = stream.read(maximum + 1)
        after = os.fstat(stream.fileno())
    require(_identity(before) == _identity(opened) == _identity(after)
            and before.st_size == after.st_size == len(raw) <= maximum
            and before.st_mtime_ns == after.st_mtime_ns, "file_changed")
    return raw


def _identity(info: os.stat_result) -> dict[str, int]:
    return {"device": info.st_dev, "inode": info.st_ino, "bytes": info.st_size}


def _sha(path: Path) -> str:
    before = _regular(path)
    digest = hashlib.sha256()
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as stream:
        require(_identity(os.fstat(stream.fileno())) == _identity(before), "file_changed")
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
        after = os.fstat(stream.fileno())
    require(_identity(before) == _identity(after) and before.st_mtime_ns == after.st_mtime_ns,
            "file_changed")
    return digest.hexdigest()


def _present(path: Path) -> bool:
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def selected(root: Path) -> bool:
    return _present(Path(root) / "data/graphics/rootfs-patch.json")


def _disabled(state: Path) -> dict[str, Any] | None:
    path = state / DISABLED
    if not os.path.lexists(path):
        return None
    _directory(state)
    require(stat.S_IMODE(_regular(path).st_mode) == 0o600, "disable_marker_untrusted")
    value = _decode(_read(path, 4096))
    require(set(value) in ({"schema", "enabled", "patchId"},
                          {"schema", "enabled", "patchId", "versionedManifestSha256"})
            and value["schema"] == DISABLED_SCHEMA
            and value["enabled"] is False and isinstance(value["patchId"], str)
            and SHA.fullmatch(value["patchId"]) is not None, "disable_marker_invalid")
    if "versionedManifestSha256" in value:
        require(isinstance(value["versionedManifestSha256"], str)
                and SHA.fullmatch(value["versionedManifestSha256"]), "disable_marker_invalid")
    return value


def enabled(root: Path, state_path: Path) -> bool:
    """Select an imported addon, retaining failed or interrupted installations."""
    root, state = Path(root), Path(state_path)
    # The source-controlled descriptor alone must not change ordinary startup.
    # Retained device records keep the addon selected if its imports are lost.
    if not _present(root / ".xenoid/imports/rootfs-graphics") and not any(
        _present(state / name) for name in (RECEIPT, JOURNAL, DISABLED)
    ):
        return False
    require(selected(root), "manifest_missing")
    if os.path.lexists(state):
        _directory(state)
    if _disabled(state) is not None:
        return False
    if not any(os.path.lexists(state / name) for name in (RECEIPT, JOURNAL)) \
            and os.path.lexists(_default_path(root)):
        manifest(root, state_path=state)  # A pointer alone cannot activate missing payloads.
    return True


def _clear_disabled(state: Path) -> bool:
    if _disabled(state) is None:
        return False
    (state / DISABLED).unlink()
    _sync_directory(state)
    return True


def enable(root: Path, state_path: Path) -> dict[str, Any]:
    """Explicitly re-enable a verified payload for this device's next startup."""
    require(os.geteuid() == 0, "root_required")
    result = preflight(Path(root), state_path=Path(state_path))
    if not result["selected"]:
        return {**result, "enabled": False, "changed": False}
    with _lock(Path(state_path), write=True):
        if _disabled(Path(state_path)) is not None:
            future = _default_manifest(Path(root), Path(root) / "data/graphics/rootfs-patch.json")
            require(future is None or future["id"] == result["patchId"], "enable_default_conflict")
        changed = _clear_disabled(Path(state_path))
    return {**result, "enabled": True, "changed": changed}


def _validate_files(rows: Any, *, allow_legacy: bool = False) -> None:
    require(isinstance(rows, list)
            and all(isinstance(row, dict) for row in rows), "manifest_files")
    paths = [row.get("path") for row in rows]
    require(paths in (sorted(TARGETS), sorted(PRE_MULTITOUCH_TARGETS), sorted(PREVIOUS_TARGETS))
            or allow_legacy and paths == sorted(LEGACY_TARGETS),
            "manifest_files")
    for row in rows:
        require(set(row) == {"path", "sha256", "bytes", "mode", "beforeSha256"}
                and isinstance(row["sha256"], str) and SHA.fullmatch(row["sha256"]) is not None
                and type(row["bytes"]) is int and 0 < row["bytes"] <= 128 * 1024 * 1024
                and row["mode"] == ("0755" if row["path"] in PROGRAMS else "0644"),
                "manifest_file")
        previous = row["beforeSha256"]
        require(isinstance(previous, list) and 0 < len(previous) <= 128
                and all(value is None or isinstance(value, str) and SHA.fullmatch(value)
                        for value in previous) and len(set(previous)) == len(previous),
                "manifest_baseline")


def _manifest_path(path: Path) -> dict[str, Any]:
    raw = _read(path, 65536)
    try:
        document = _decode(raw)
        require(isinstance(document, dict) and set(document) == {"schema", "id", "baseImageIds", "files"}
                and document["schema"] == SCHEMA and isinstance(document["id"], str)
                and SHA.fullmatch(document["id"]) is not None, "manifest_invalid")
        body = {key: value for key, value in document.items() if key != "id"}
        require(hashlib.sha256(canonical(body)).hexdigest() == document["id"], "manifest_digest")
        images = document["baseImageIds"]
        require(isinstance(images, list) and len(images) <= 128 and len(set(images)) == len(images)
                and all(isinstance(value, str) and IMAGE.fullmatch(value) for value in images),
                "manifest_images")
        _validate_files(document["files"])
    except (ValueError, TypeError, KeyError, AttributeError):
        raise GraphicsPatchError("graphics_patch_manifest_invalid") from None
    return document


def _selection_path(state: Path, patch_id: str) -> Path:
    require(isinstance(patch_id, str) and SHA.fullmatch(patch_id) is not None, "upgrade_patch_invalid")
    return state / "manifests" / (patch_id + ".json")


def _default_path(root: Path) -> Path:
    return Path(root) / ".xenoid/imports/rootfs-graphics-default.json"


def _versioned_path(root: Path, patch_id: str) -> Path:
    require(isinstance(patch_id, str) and SHA.fullmatch(patch_id), "default_invalid")
    return Path(root) / ".xenoid/imports/rootfs-graphics-manifests" / (patch_id + ".json")


def _versioned_manifest(root: Path, patch_id: str, expected_sha: str) -> dict[str, Any]:
    require(isinstance(expected_sha, str) and SHA.fullmatch(expected_sha), "versioned_manifest_unbound")
    path = _versioned_path(root, patch_id)
    require(hashlib.sha256(_read(path, 65536)).hexdigest() == expected_sha, "versioned_manifest_changed")
    selected = _manifest_path(path)
    require(selected["id"] == patch_id and [r["path"] for r in selected["files"]] == sorted(TARGETS),
            "versioned_manifest_changed")
    return selected


def _default_pointer(root: Path) -> dict[str, Any] | None:
    path = _default_path(root)
    if not os.path.lexists(path):
        return None
    pointer = _decode(_read(path, 4096))
    require(set(pointer) == {"schema", "patchId", "manifestSha256", "baseManifestSha256"}
            and pointer["schema"] == DEFAULT_SCHEMA
            and all(isinstance(pointer.get(k), str) and SHA.fullmatch(pointer[k])
                    for k in ("patchId", "manifestSha256", "baseManifestSha256")), "default_invalid")
    return pointer


def _default_manifest(root: Path, base_path: Path) -> dict[str, Any] | None:
    pointer = _default_pointer(root)
    if pointer is None:
        return None
    require(hashlib.sha256(_read(base_path, 65536)).hexdigest() == pointer["baseManifestSha256"],
            "default_base_changed")
    selected = _versioned_manifest(root, pointer["patchId"], pointer["manifestSha256"])
    try:
        _payload(root, selected)
    except OSError:
        raise GraphicsPatchError("graphics_patch_payload_unavailable") from None
    return selected


def activate_default(root: Path, *, candidate_manifest_path: Path) -> dict[str, Any]:
    """Explicitly publish a validated default for future, unrecorded instances.

    Existing per-instance receipts/journals take precedence. This function does
    not modify the canonical descriptor, any rootfs, or any device state.
    """
    require(os.geteuid() == 0, "root_required")
    root = Path(root)
    base_path = root / "data/graphics/rootfs-patch.json"
    base_raw = _read(base_path, 65536)
    base = _manifest_path(base_path)
    require([r["path"] for r in base["files"]] == sorted(PREVIOUS_TARGETS), "default_base_invalid")
    selected = _manifest_path(Path(candidate_manifest_path))
    require([r["path"] for r in selected["files"]] == sorted(TARGETS)
            and selected["id"] != base["id"], "default_invalid")
    _payload(root, selected)
    path = _versioned_path(root, selected["id"])
    _directory(path.parent, create=True)
    raw = canonical(selected)
    if os.path.lexists(path):
        require(_read(path, 65536) == raw, "versioned_manifest_changed")
    else:
        _write_bytes(path, raw)
    require(_read(base_path, 65536) == base_raw, "default_base_changed")
    pointer = {"schema": DEFAULT_SCHEMA, "patchId": selected["id"],
               "manifestSha256": hashlib.sha256(raw).hexdigest(),
               "baseManifestSha256": hashlib.sha256(base_raw).hexdigest()}
    _write(_default_path(root), pointer)
    return {"ok": True, "patchId": selected["id"], "futureInstancesOnly": True}


def manifest(root: Path, *, state_path: Path | None = None) -> dict[str, Any]:
    """Select a candidate only through an authenticated per-instance v2 record.

    The canonical descriptor remains the previous 25-file base. An orphaned
    saved candidate manifest never changes selection by itself.
    """
    base_path = Path(root) / "data/graphics/rootfs-patch.json"
    base = _manifest_path(base_path)
    if state_path is None:
        return base
    state = Path(state_path)
    records = [_load(state / name) for name in (JOURNAL, RECEIPT)
               if os.path.lexists(state / name)]
    selected_records = [r for r in records if r["schema"] == UPGRADE_SCHEMA]
    if not selected_records:
        if records:
            record = records[0]
            require(all(r["patchId"] == record["patchId"] and r["files"] == record["files"]
                        and r.get("versionedManifestSha256") == record.get("versionedManifestSha256")
                        for r in records),
                    "state_mismatch")
            if record["patchId"] == base["id"]:
                require(record["files"] == base["files"], "state_mismatch")
                return base
            require("versionedManifestSha256" in record, "state_mismatch")
            selected = _versioned_manifest(root, record["patchId"], record.get("versionedManifestSha256"))
            require(selected["files"] == record["files"], "versioned_manifest_changed")
            return selected
        disabled = _disabled(state) if os.path.lexists(state) else None
        if disabled is not None:
            if disabled["patchId"] == base["id"]:
                return base
            return _versioned_manifest(root, disabled["patchId"], disabled.get("versionedManifestSha256"))
        return _default_manifest(root, base_path) or base
    record = selected_records[0]
    require(all(r["schema"] == UPGRADE_SCHEMA for r in records[:1])
            or not os.path.lexists(state / JOURNAL), "upgrade_selection_conflict")
    require(base["id"] == record["previousPatchId"]
            and hashlib.sha256(_read(base_path, 65536)).hexdigest() == record["baseManifestSha256"],
            "upgrade_base_manifest_changed")
    require(not os.path.lexists(_upgrade_marker(state, record["patchId"])), "upgrade_rollback_recorded")
    previous_raw, previous = _previous_receipt(state, record)
    require(previous["files"] == base["files"], "upgrade_base_manifest_changed")
    _upgrade_state_matches(state, record, previous_raw)
    path = _selection_path(state, record["patchId"])
    require(hashlib.sha256(_read(path, 65536)).hexdigest() == record["selectionManifestSha256"],
            "upgrade_selection_changed")
    selected = _manifest_path(path)
    require(selected["id"] == record["patchId"] and selected["files"] == record["files"]
            and [r["path"] for r in selected["files"]] == sorted(TARGETS), "upgrade_selection_changed")
    return selected


def _run(arguments: list[str], timeout: int = 60, accepted: tuple[int, ...] = (0,)) -> bytes:
    result = subprocess.run(arguments, capture_output=True, timeout=timeout, check=False)
    require(result.returncode in accepted, "command_failed")
    return result.stdout


def _uuid(path: Path) -> str:
    value = _run(["blkid", "-p", "-s", "UUID", "-o", "value", str(path)]).decode().strip().lower()
    require(UUID.fullmatch(value) is not None, "uuid_unavailable")
    return value


def _not_attached(path: Path) -> None:
    for backing in Path("/sys/block").glob("loop*/loop/backing_file"):
        value = backing.read_text().strip()
        if value:
            require(Path("/" + value.lstrip("/")).resolve() != path, "rootfs_attached")


def _directory(path: Path, create: bool = False) -> None:
    _parents(path)
    if create and not path.exists():
        path.mkdir(mode=0o700)
    info = path.lstat()
    require(stat.S_ISDIR(info.st_mode) and info.st_uid == 0
            and stat.S_IMODE(info.st_mode) == 0o700, "state_untrusted")


def _sync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _write(path: Path, value: Any) -> None:
    _write_bytes(path, canonical(value))


def _write_bytes(path: Path, raw: bytes) -> None:
    descriptor, temporary = tempfile.mkstemp(prefix=".graphics-state-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        _sync_directory(path.parent)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


@contextmanager
def _lock(state: Path, write: bool):
    _directory(state, create=write)
    path = state / "graphics-patch.lock"
    flags = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
    if write:
        flags |= os.O_CREAT
    descriptor = os.open(path, flags, 0o600)
    try:
        info = os.fstat(descriptor)
        require(stat.S_ISREG(info.st_mode) and info.st_uid == 0 and info.st_nlink == 1
                and stat.S_IMODE(info.st_mode) == 0o600, "lock_untrusted")
        fcntl.flock(descriptor, fcntl.LOCK_EX if write else fcntl.LOCK_SH)
        yield
    finally:
        os.close(descriptor)


def _file_hashes(image: Path, rows: list[dict[str, Any]], *, check_modes: bool = False) -> dict[str, str | None]:
    result = {}
    with tempfile.TemporaryDirectory(prefix="xenoid-graphics-read-") as directory:
        for index, row in enumerate(rows):
            path = "/" + row["path"]
            details = _run(["debugfs", "-R", "stat " + path, str(image)]).decode(errors="replace")
            if "Inode:" not in details:
                result[row["path"]] = None
                continue
            require("Type: regular" in details, "target_type_invalid")
            size = re.search(r"\bSize:\s*([0-9]+)", details)
            require(size is not None and int(size[1]) <= 128 * 1024 * 1024, "target_size_invalid")
            if check_modes:
                observed_mode = re.search(r"\bMode:\s*([0-7]+)", details)
                require(observed_mode is not None and int(observed_mode[1], 8) & 0o7777 == int(row["mode"], 8),
                        "target_mode_invalid")
            output = Path(directory) / str(index)
            _run(["debugfs", "-R", f"dump {path} {output}", str(image)])
            require(output.is_file(), "target_read_failed")
            result[row["path"]] = hashlib.sha256(output.read_bytes()).hexdigest()
    return result


def _validate_payload(directory: Path, specification: dict[str, Any]) -> Path:
    _parents(directory / "unused")
    actual = set()
    for item in directory.rglob("*"):
        info = item.lstat()
        require(info.st_uid == 0 and not info.st_mode & 0o022
                and (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)), "payload_layout_untrusted")
        if stat.S_ISREG(info.st_mode):
            actual.add(item.relative_to(directory).as_posix())
    expected = {row["path"] for row in specification["files"]}
    require(expected <= actual, "payload_unavailable")
    require(actual == expected, "payload_layout_mismatch")
    for row in specification["files"]:
        path = directory / row["path"]
        info = _regular(path, 128 * 1024 * 1024)
        require(info.st_size == row["bytes"] and stat.S_IMODE(info.st_mode) == int(row["mode"], 8)
                and _sha(path) == row["sha256"], "payload_mismatch")
        if row["path"] == MULTITOUCH_TARGET:
            try:
                tree = ET.fromstring(_read(path, 16384))
            except ET.ParseError:
                raise GraphicsPatchError("graphics_patch_multitouch_contract_invalid") from None
            names = [child.attrib.get("name") for child in tree]
            require(tree.tag == "permissions" and not tree.attrib
                    and all(child.tag == "feature" and set(child.attrib) == {"name"}
                            and not list(child) for child in tree)
                    and len(names) == len(MULTITOUCH_FEATURES) and set(names) == MULTITOUCH_FEATURES,
                    "multitouch_contract_invalid")
    return directory


def _payload(root: Path, specification: dict[str, Any]) -> Path:
    directory = root / ".xenoid/imports/rootfs-graphics" / specification["id"]
    _validate_payload(directory, specification)
    # Versioned/default/upgrade routes must satisfy the same published ABI
    # contract as a canonical payload import, before any graphics mutation.
    from .graphics_abi import GraphicsAbiError, validate_payload
    try:
        validate_payload(directory)
    except GraphicsAbiError as error:
        raise GraphicsPatchError(str(error)) from None
    return directory


def validate_payload_directory(root: Path, directory: Path) -> dict[str, Any]:
    """Check an extracted payload before installing its source or device state."""
    root, directory = Path(root), Path(directory)
    require(selected(root), "not_selected")
    specification = manifest(root)
    try:
        _validate_payload(directory, specification)
        from .graphics_abi import GraphicsAbiError, validate_payload
        try:
            validate_payload(directory)
        except GraphicsAbiError as error:
            raise GraphicsPatchError(str(error)) from None
    except OSError:
        raise GraphicsPatchError("graphics_patch_payload_unavailable") from None
    return {"ok": True, "selected": True, "patchId": specification["id"]}


def preflight(root: Path, *, state_path: Path | None = None) -> dict[str, Any]:
    """Validate the complete immutable payload before stopping a device."""
    root = Path(root)
    if not selected(root):
        return {"ok": True, "selected": False}
    specification = manifest(root, state_path=state_path)
    try:
        _payload(root, specification)
    except OSError:
        raise GraphicsPatchError("graphics_patch_payload_unavailable") from None
    return {"ok": True, "selected": True, "patchId": specification["id"]}


def _recover_mount(image: Path, state: Path) -> None:
    target = state / "graphics-stage-mount"
    for line in Path("/proc/self/mountinfo").read_text().splitlines():
        fields = line.split()
        if len(fields) < 10 or fields[4] != str(target):
            continue
        separator = fields.index("-")
        device = fields[separator + 2]
        require(re.fullmatch(r"/dev/loop[0-9]+", device) is not None, "mount_untrusted")
        backing = Path("/sys/block") / Path(device).name / "loop/backing_file"
        require(Path("/" + backing.read_text().strip().lstrip("/")).resolve() == image,
                "mount_untrusted")
        _run(["umount", str(target)], timeout=120)
    if target.exists():
        _directory(target)
        require(not any(target.iterdir()), "mount_not_empty")
        target.rmdir()


def _populate_stage(image: Path, payload: Path, rows: list[dict[str, Any]], state: Path) -> None:
    _run(["e2fsck", "-pf", str(image)], timeout=120, accepted=(0, 1))
    mount = state / "graphics-stage-mount"
    _recover_mount(image, state)
    before = _file_hashes(image, rows)
    require(all(before[row["path"]] in row["beforeSha256"] for row in rows), "baseline_mismatch")
    mount.mkdir(mode=0o700)
    try:
        _run(["mount", "-t", "ext4", "-o", "loop,nosuid,nodev,noexec", str(image), str(mount)])
        try:
            for row in rows:
                target = mount / row["path"]
                relative_parent = target.parent.relative_to(mount)
                cursor = mount
                for part in relative_parent.parts:
                    cursor /= part
                    require(cursor.is_dir() and not cursor.is_symlink(), "target_parent_invalid")
                if os.path.lexists(target):
                    info = target.lstat()
                    require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "target_type_invalid")
                source = payload / row["path"]
                with os.fdopen(os.open(source, os.O_RDONLY | os.O_NOFOLLOW), "rb") as reader:
                    with os.fdopen(os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW,
                                           int(row["mode"], 8)), "wb") as writer:
                        for chunk in iter(lambda: reader.read(1024 * 1024), b""):
                            writer.write(chunk)
                        writer.flush()
                        os.fchmod(writer.fileno(), int(row["mode"], 8))
                        os.fchown(writer.fileno(), 0, 0)
                        os.fsync(writer.fileno())
                require(_sha(target) == row["sha256"], "payload_changed")
            _run(["sync", "-f", str(mount)])
        finally:
            _run(["umount", str(mount)], timeout=120)
    finally:
        if not os.path.ismount(mount):
            mount.rmdir()
    _run(["e2fsck", "-pf", str(image)], timeout=120, accepted=(0, 1))
    require(_file_hashes(image, rows, check_modes=True) == {row["path"]: row["sha256"] for row in rows}, "readback_failed")


def _request(root: Path, rootfs: Path, base: str, uuid: str, *, allow_missing: bool = False,
             state_path: Path | None = None, specification: dict[str, Any] | None = None) -> dict[str, Any]:
    require(os.geteuid() == 0, "root_required")
    require(isinstance(base, str) and IMAGE.fullmatch(base) is not None
            and isinstance(uuid, str) and UUID.fullmatch(uuid) is not None, "request_invalid")
    if not allow_missing or rootfs.exists():
        _regular(rootfs)
        require(_uuid(rootfs) == uuid, "uuid_mismatch")
    specification = manifest(root, state_path=state_path) if specification is None else specification
    # Empty image lists permit a new verified image when every baseline file agrees.
    require(not specification["baseImageIds"] or base in specification["baseImageIds"], "base_image_mismatch")
    return specification


def _load(path: Path) -> dict[str, Any]:
    value = _decode(_read(path, 65536))
    fields = {"schema", "patchId", "rootfsPath", "baseImageId", "rootfsUuid", "originalIdentity",
              "originalSha256", "stagePath", "backupPath", "stagedSha256", "files"}
    upgraded = value.get("schema") == UPGRADE_SCHEMA
    if upgraded:
        fields |= {"previousReceiptSha256", "previousPatchId", "selectionManifestSha256", "baseManifestSha256"}
        require(all(isinstance(value.get(key), str) and SHA.fullmatch(value[key])
                    for key in ("previousReceiptSha256", "previousPatchId", "selectionManifestSha256", "baseManifestSha256")), "upgrade_link_invalid")
    elif "versionedManifestSha256" in value:
        fields |= {"versionedManifestSha256"}
        require(isinstance(value["versionedManifestSha256"], str)
                and SHA.fullmatch(value["versionedManifestSha256"]), "versioned_manifest_unbound")
    require(set(value) in (fields, fields | {"appliedIdentity"})
            and value.get("schema") in (STATE_SCHEMA, UPGRADE_SCHEMA)
            and isinstance(value.get("patchId"), str) and SHA.fullmatch(value["patchId"]) is not None
            and isinstance(value.get("originalSha256"), str) and SHA.fullmatch(value["originalSha256"]) is not None,
            "state_invalid")
    _validate_files(value["files"], allow_legacy=True)
    if upgraded:
        require([row["path"] for row in value["files"]] == sorted(TARGETS), "upgrade_targets_invalid")
        require(value["previousPatchId"] != value["patchId"], "upgrade_link_invalid")
    elif "versionedManifestSha256" in value:
        require([r["path"] for r in value["files"]] == sorted(TARGETS), "versioned_manifest_changed")
    return value


def _receipt_matches(receipt: dict[str, Any], image: Path, base: str, uuid: str, patch: str) -> None:
    require(receipt.get("rootfsPath") == str(image) and receipt.get("baseImageId") == base
            and receipt.get("rootfsUuid") == uuid and receipt.get("patchId") == patch, "state_mismatch")


def pending(root: Path, state_path: Path) -> bool:
    """Validate an interrupted transaction without touching its rootfs or payload."""
    root, state = Path(root), Path(state_path)
    if not enabled(root, state) or not os.path.lexists(state / JOURNAL):
        return False
    with _lock(state, write=False):
        if not os.path.lexists(state / JOURNAL):
            return False
        _load(state / JOURNAL)
    return True


def _verified(image: Path, receipt: dict[str, Any], rows: list[dict[str, Any]]) -> dict[str, Any]:
    require(_identity(_regular(image)) == receipt["appliedIdentity"], "rootfs_changed")
    require(_uuid(image) == receipt["rootfsUuid"], "uuid_mismatch")
    require(_file_hashes(image, rows, check_modes=True) == {row["path"]: row["sha256"] for row in rows}, "readback_failed")
    return {"ok": True, "selected": True, "state": "applied", "patchId": receipt["patchId"],
            "baseImageId": receipt["baseImageId"], "rootfsUuid": receipt["rootfsUuid"],
            "paths": len(rows), "changed": False, "rootfsOnly": True}


def verify(root: Path, rootfs_path: Path, base_image_id: str, rootfs_uuid: str,
           state_path: Path) -> dict[str, Any]:
    root, image, state = map(Path, (root, rootfs_path, state_path))
    if not enabled(root, state):
        return {"ok": True, "selected": False, "state": "disabled", "changed": False}
    if not (state / RECEIPT).exists():
        return {"ok": False, "selected": True, "error": "graphics_patch_not_applied"}
    with _lock(state, write=False):
        specification = _request(root, image, base_image_id, rootfs_uuid, state_path=state)
        receipt = _load(state / RECEIPT)
        if receipt["schema"] == UPGRADE_SCHEMA:
            require(not os.path.lexists(_upgrade_marker(state, receipt["patchId"])), "upgrade_rollback_recorded")
        _receipt_matches(receipt, image, base_image_id, rootfs_uuid, specification["id"])
        return _verified(image, receipt, specification["files"])


def _finish(image: Path, state: Path, journal: dict[str, Any], rows: list[dict[str, Any]]) -> dict[str, Any]:
    stage, backup = Path(journal["stagePath"]), Path(journal["backupPath"])
    require(stage.parent == backup.parent == image.parent
            and stage.name.startswith(".graphics-stage-")
            and backup.name == image.name + ".graphics-original-" + journal["patchId"], "journal_paths")
    _recover_mount(stage, state)
    _not_attached(stage)
    if image.exists() and _identity(_regular(image)) == journal["originalIdentity"]:
        require(not backup.exists() and _sha(image) == journal["originalSha256"], "baseline_changed")
        require(_sha(stage) == journal["stagedSha256"], "stage_changed")
        os.replace(image, backup)
        _sync_directory(image.parent)
    require(_identity(_regular(backup)) == journal["originalIdentity"]
            and _sha(backup) == journal["originalSha256"], "backup_changed")
    if not image.exists():
        require(_sha(stage) == journal["stagedSha256"], "stage_changed")
        os.replace(stage, image)
        _sync_directory(image.parent)
    require(_sha(image) == journal["stagedSha256"], "published_image_changed")
    receipt = {**journal, "appliedIdentity": _identity(_regular(image))}
    _verified(image, receipt, rows)
    _write(state / RECEIPT, receipt)
    _clear_disabled(state)
    (state / JOURNAL).unlink()
    _sync_directory(state)
    return {"ok": True, "selected": True, "state": "applied", "changed": True,
            "patchId": journal["patchId"], "baseImageId": journal["baseImageId"],
            "rootfsUuid": journal["rootfsUuid"], "paths": len(rows), "rootfsOnly": True,
            "originalInodePreserved": True}


def _stage_transaction(image: Path, state: Path, journal: dict[str, Any],
                       payload: Path, rows: list[dict[str, Any]]) -> dict[str, Any]:
    stage = Path(journal["stagePath"])
    _run(["cp", "--sparse=always", "--reflink=auto", "--preserve=mode,ownership", str(image), str(stage)], 180)
    require(_sha(image) == journal["originalSha256"]
            and _identity(_regular(image)) == journal["originalIdentity"], "baseline_changed")
    _populate_stage(stage, payload, rows, state)
    require(_uuid(stage) == journal["rootfsUuid"], "uuid_changed")
    with stage.open("rb") as stream:
        os.fsync(stream.fileno())
    journal["stagedSha256"] = _sha(stage)
    _write(state / JOURNAL, journal)
    return _finish(image, state, journal, rows)


def _upgrade_history(state: Path, digest: str) -> Path:
    require(isinstance(digest, str) and SHA.fullmatch(digest) is not None, "upgrade_link_invalid")
    return state / "receipt-history" / (digest + ".json")


def _upgrade_marker(state: Path, patch_id: str) -> Path:
    require(isinstance(patch_id, str) and SHA.fullmatch(patch_id) is not None, "upgrade_patch_invalid")
    return state / "upgrade-rollbacks" / (patch_id + ".json")


def _previous_receipt(state: Path, record: dict[str, Any]) -> tuple[bytes, dict[str, Any]]:
    require(record.get("schema") == UPGRADE_SCHEMA, "upgrade_required")
    path = _upgrade_history(state, record["previousReceiptSha256"])
    raw = _read(path, 65536)
    require(hashlib.sha256(raw).hexdigest() == record["previousReceiptSha256"], "upgrade_history_changed")
    previous = _load(path)
    require(previous["schema"] == STATE_SCHEMA and "appliedIdentity" in previous
            and previous["patchId"] == record["previousPatchId"]
            and [row["path"] for row in previous["files"]] == sorted(PREVIOUS_TARGETS)
            and all(previous[key] == record[key] for key in ("rootfsPath", "baseImageId", "rootfsUuid"))
            and previous["appliedIdentity"] == record["originalIdentity"], "upgrade_history_mismatch")
    return raw, previous


def _upgrade_state_matches(state: Path, record: dict[str, Any], previous_raw: bytes) -> None:
    if not os.path.lexists(state / RECEIPT):
        require(os.path.lexists(_upgrade_marker(state, record["patchId"])), "upgrade_receipt_missing")
        return
    raw = _read(state / RECEIPT, 65536)
    if raw == previous_raw:
        return
    current = _load(state / RECEIPT)
    require(current.get("schema") == UPGRADE_SCHEMA
            and all(current.get(key) == value for key, value in record.items() if key != "appliedIdentity"),
            "upgrade_receipt_changed")


def _resume_upgrade(image: Path, state: Path, record: dict[str, Any],
                    payload: Path, rows: list[dict[str, Any]]) -> dict[str, Any]:
    require(record["files"] == rows, "upgrade_payload_changed")
    require(not os.path.lexists(_upgrade_marker(state, record["patchId"])), "upgrade_rollback_recorded")
    previous_raw, _ = _previous_receipt(state, record)
    _upgrade_state_matches(state, record, previous_raw)
    if record.get("stagedSha256"):
        return _finish(image, state, record, rows)
    stage = Path(record["stagePath"])
    require(stage.parent == image.parent and stage.name.startswith(".graphics-stage-"), "journal_paths")
    require(_identity(_regular(image)) == record["originalIdentity"]
            and _sha(image) == record["originalSha256"], "baseline_changed")
    if stage.exists():
        _recover_mount(stage, state)
        _not_attached(stage)
        _regular(stage)
        stage.unlink()
    return _stage_transaction(image, state, record, payload, rows)


def upgrade(root: Path, rootfs_path: Path, base_image_id: str, rootfs_uuid: str,
            state_path: Path, *, previous_receipt_sha256: str,
            previous_patch_id: str, candidate_manifest_path: Path) -> dict[str, Any]:
    """Explicitly upgrade an authenticated 25-file receipt, retaining its inode.

    The separate candidate manifest is copied immutably into this state before
    a v2 journal can select it. Payloads live under the canonical root's import
    directory; its original descriptor and input artifact remain unchanged.
    This does not deploy the separate helper on persistent Android /data and
    does not change the selected Docker image or its artifact manifest.
    """
    root, image, state = map(Path, (root, rootfs_path, state_path))
    require(all(isinstance(value, str) and SHA.fullmatch(value)
                for value in (previous_receipt_sha256, previous_patch_id)), "upgrade_link_invalid")
    with _lock(state, write=True):
        require(_disabled(state) is None, "upgrade_disabled")
        base_path = root / "data/graphics/rootfs-patch.json"
        base_raw = _read(base_path, 65536)
        base_specification = manifest(root)
        require(base_specification["id"] == previous_patch_id
                and [row["path"] for row in base_specification["files"]] == sorted(PREVIOUS_TARGETS),
                "upgrade_base_manifest_changed")
        specification = _manifest_path(Path(candidate_manifest_path))
        specification = _request(root, image, base_image_id, rootfs_uuid,
                                 allow_missing=os.path.lexists(state / JOURNAL), specification=specification)
        require([row["path"] for row in specification["files"]] == sorted(TARGETS), "upgrade_targets_invalid")
        require(specification["id"] != previous_patch_id, "upgrade_patch_unchanged")
        payload = _payload(root, specification)
        _not_attached(image)
        require(not os.path.lexists(_upgrade_marker(state, specification["id"])), "upgrade_rollback_recorded")
        if os.path.lexists(state / JOURNAL):
            require(manifest(root, state_path=state) == specification, "upgrade_selection_changed")
            journal = _load(state / JOURNAL)
            _receipt_matches(journal, image, base_image_id, rootfs_uuid, specification["id"])
            require(journal.get("schema") == UPGRADE_SCHEMA
                    and journal["previousReceiptSha256"] == previous_receipt_sha256
                    and journal["previousPatchId"] == previous_patch_id, "upgrade_link_mismatch")
            return _resume_upgrade(image, state, journal, payload, specification["files"])
        raw = _read(state / RECEIPT, 65536)
        previous = _load(state / RECEIPT)
        if previous.get("schema") == UPGRADE_SCHEMA:
            require(manifest(root, state_path=state) == specification, "upgrade_selection_changed")
            _receipt_matches(previous, image, base_image_id, rootfs_uuid, specification["id"])
            require(previous["previousReceiptSha256"] == previous_receipt_sha256
                    and previous["previousPatchId"] == previous_patch_id, "upgrade_link_mismatch")
            require(previous["files"] == specification["files"], "upgrade_payload_changed")
            _previous_receipt(state, previous)
            return _verified(image, previous, specification["files"])
        require(hashlib.sha256(raw).hexdigest() == previous_receipt_sha256, "upgrade_receipt_changed")
        _receipt_matches(previous, image, base_image_id, rootfs_uuid, previous_patch_id)
        require([row["path"] for row in previous["files"]] == sorted(PREVIOUS_TARGETS), "upgrade_previous_targets")
        require(previous["files"] == base_specification["files"], "upgrade_base_manifest_changed")
        _verified(image, previous, previous["files"])
        before = {row["path"]: row for row in previous["files"]}
        after = {row["path"]: row for row in specification["files"]}
        changed = {path for path in before if any(before[path][key] != after[path][key]
                   for key in ("sha256", "bytes", "mode"))}
        require(changed == UPGRADE_LIBRARIES, "upgrade_unexpected_changes")
        input_row = after[INPUT_TARGET]
        require(len(input_row["beforeSha256"]) == 1 and input_row["beforeSha256"][0] is not None
                and _file_hashes(image, [input_row], check_modes=True)[INPUT_TARGET] == input_row["beforeSha256"][0],
                "upgrade_input_baseline")
        feature_row = after[MULTITOUCH_TARGET]
        require(feature_row["beforeSha256"] == [None]
                and _file_hashes(image, [feature_row])[MULTITOUCH_TARGET] is None,
                "upgrade_multitouch_baseline")
        history = _upgrade_history(state, previous_receipt_sha256)
        _directory(history.parent, create=True)
        if os.path.lexists(history):
            require(_read(history, 65536) == raw, "upgrade_history_changed")
        else:
            _write_bytes(history, raw)
        selection_path = _selection_path(state, specification["id"])
        _directory(selection_path.parent, create=True)
        selection_raw = canonical(specification)
        if os.path.lexists(selection_path):
            require(_read(selection_path, 65536) == selection_raw, "upgrade_selection_changed")
        else:
            _write_bytes(selection_path, selection_raw)
        backup = image.with_name(image.name + ".graphics-original-" + specification["id"])
        require(not os.path.lexists(backup), "backup_exists")
        descriptor, name = tempfile.mkstemp(prefix=".graphics-stage-", dir=image.parent)
        os.close(descriptor)
        journal = {"schema": UPGRADE_SCHEMA, "patchId": specification["id"],
                   "rootfsPath": str(image), "baseImageId": base_image_id, "rootfsUuid": rootfs_uuid,
                   "originalIdentity": _identity(_regular(image)), "originalSha256": _sha(image),
                   "stagePath": name, "backupPath": str(backup), "stagedSha256": None,
                   "files": specification["files"], "previousReceiptSha256": previous_receipt_sha256,
                   "previousPatchId": previous_patch_id,
                   "selectionManifestSha256": hashlib.sha256(selection_raw).hexdigest(),
                   "baseManifestSha256": hashlib.sha256(base_raw).hexdigest()}
        require(_read(base_path, 65536) == base_raw, "upgrade_base_manifest_changed")
        _write(state / JOURNAL, journal)
        return _stage_transaction(image, state, journal, payload, specification["files"])


def apply(root: Path, rootfs_path: Path, base_image_id: str, rootfs_uuid: str,
          state_path: Path) -> dict[str, Any]:
    root, image, state = map(Path, (root, rootfs_path, state_path))
    require(selected(root), "not_selected")
    with _lock(state, write=True):
        _disabled(state)
        specification = _request(root, image, base_image_id, rootfs_uuid,
                                 allow_missing=(state / JOURNAL).is_file(), state_path=state)
        payload = _payload(root, specification)
        _not_attached(image)
        if os.path.lexists(state / JOURNAL):
            journal = _load(state / JOURNAL)
            if journal["schema"] == UPGRADE_SCHEMA:
                _receipt_matches(journal, image, base_image_id, rootfs_uuid, specification["id"])
                return _resume_upgrade(image, state, journal, payload, specification["files"])
        if (state / RECEIPT).exists():
            receipt = _load(state / RECEIPT)
            if receipt["schema"] == UPGRADE_SCHEMA:
                require(not os.path.lexists(_upgrade_marker(state, receipt["patchId"])), "upgrade_rollback_recorded")
            _receipt_matches(receipt, image, base_image_id, rootfs_uuid, specification["id"])
            result = _verified(image, receipt, specification["files"])
            _clear_disabled(state)
            if (state / JOURNAL).exists():
                journal = _load(state / JOURNAL)
                _receipt_matches(journal, image, base_image_id, rootfs_uuid, specification["id"])
                (state / JOURNAL).unlink()
                _sync_directory(state)
            return result
        if (state / JOURNAL).exists():
            journal = _load(state / JOURNAL)
            _receipt_matches(journal, image, base_image_id, rootfs_uuid, specification["id"])
            if journal.get("stagedSha256"):
                return _finish(image, state, journal, specification["files"])
            stage = Path(journal["stagePath"])
            require(stage.parent == image.parent and stage.name.startswith(".graphics-stage-"), "journal_paths")
            require(_identity(_regular(image)) == journal["originalIdentity"]
                    and _sha(image) == journal["originalSha256"], "baseline_changed")
            if stage.exists():
                _recover_mount(stage, state)
                _not_attached(stage)
                _regular(stage)
                stage.unlink()
        versioned_sha = journal.get("versionedManifestSha256") if (state / JOURNAL).exists() else None
        if specification["id"] != _manifest_path(root / "data/graphics/rootfs-patch.json")["id"]:
            if versioned_sha is None:
                disabled = _disabled(state)
                if disabled is not None:
                    require(disabled["patchId"] == specification["id"], "state_mismatch")
                    versioned_sha = disabled.get("versionedManifestSha256")
                else:
                    pointer = _default_pointer(root)
                    require(pointer is not None and pointer["patchId"] == specification["id"], "default_changed")
                    versioned_sha = pointer["manifestSha256"]
            require(_versioned_manifest(root, specification["id"], versioned_sha) == specification,
                    "versioned_manifest_changed")
        original = _identity(_regular(image))
        original_sha = _sha(image)
        backup = image.with_name(image.name + ".graphics-original-" + specification["id"])
        require(not os.path.lexists(backup), "backup_exists")
        descriptor, name = tempfile.mkstemp(prefix=".graphics-stage-", dir=image.parent)
        os.close(descriptor)
        stage = Path(name)
        journal = {"schema": STATE_SCHEMA, "patchId": specification["id"], "rootfsPath": str(image),
                   "baseImageId": base_image_id, "rootfsUuid": rootfs_uuid, "originalIdentity": original,
                   "originalSha256": original_sha, "stagePath": str(stage), "backupPath": str(backup),
                   "stagedSha256": None, "files": specification["files"]}
        if versioned_sha is not None:
            journal["versionedManifestSha256"] = versioned_sha
        _write(state / JOURNAL, journal)
        return _stage_transaction(image, state, journal, payload, specification["files"])


def _restore_image(image: Path, state: Path, receipt: dict[str, Any], rootfs_uuid: str) -> Path:
    stage, backup = Path(receipt["stagePath"]), Path(receipt["backupPath"])
    require(stage.parent == backup.parent == image.parent
            and re.fullmatch(r"\.graphics-stage-[A-Za-z0-9_-]{6,64}", stage.name) is not None
            and backup.name == image.name + ".graphics-original-" + receipt["patchId"]
            and len({stage, backup, image}) == 3, "journal_paths")
    if os.path.lexists(stage):
        _regular(stage)
    _recover_mount(stage, state)
    _not_attached(stage)
    image_is_original = image.exists() and _identity(_regular(image)) == receipt["originalIdentity"]
    if image_is_original:
        require(not os.path.lexists(backup) and _sha(image) == receipt["originalSha256"], "baseline_changed")
    else:
        require(_identity(_regular(backup)) == receipt["originalIdentity"]
                and _sha(backup) == receipt["originalSha256"] and _uuid(backup) == rootfs_uuid, "backup_changed")
        if os.path.lexists(image):
            current_identity = _identity(_regular(image))
            if "appliedIdentity" in receipt:
                require(current_identity == receipt["appliedIdentity"], "rootfs_changed")
            else:
                require(isinstance(receipt["stagedSha256"], str)
                        and _sha(image) == receipt["stagedSha256"], "rootfs_changed")
        os.replace(backup, image)
        _sync_directory(image.parent)
    require(_identity(_regular(image)) == receipt["originalIdentity"]
            and _sha(image) == receipt["originalSha256"] and _uuid(image) == rootfs_uuid, "restore_failed")
    return stage


def _retain_receipt(state: Path, raw: bytes) -> str:
    digest = hashlib.sha256(raw).hexdigest()
    path = _upgrade_history(state, digest)
    _directory(path.parent, create=True)
    if os.path.lexists(path):
        require(_read(path, 65536) == raw, "upgrade_history_changed")
    else:
        _write_bytes(path, raw)
    return digest


def rollback_upgrade(root: Path, rootfs_path: Path, base_image_id: str, rootfs_uuid: str,
                     state_path: Path, *, expected_patch_id: str) -> dict[str, Any]:
    """Undo one explicit upgrade, restoring its preceding applied receipt.

    The retained completion marker makes a repeated call a no-op, never an
    instruction to undo the restored older patch as well. Payload files are not
    required for recovery; their descriptor must be restored before normal up.
    """
    from .functional_prestart import refuse_graphics_rollback
    refuse_graphics_rollback(state_path)
    image, state = map(Path, (rootfs_path, state_path))
    require(os.geteuid() == 0, "root_required")
    require(isinstance(base_image_id, str) and IMAGE.fullmatch(base_image_id) is not None
            and isinstance(rootfs_uuid, str) and UUID.fullmatch(rootfs_uuid) is not None, "request_invalid")
    marker_path = _upgrade_marker(state, expected_patch_id)
    with _lock(state, write=True):
        _not_attached(image)
        require(_disabled(state) is None, "upgrade_disabled")
        if os.path.lexists(marker_path):
            marker = _decode(_read(marker_path, 4096))
            require(set(marker) == {"schema", "patchId", "transactionSha256", "phase"}
                    and marker["schema"] == ROLLBACK_SCHEMA and marker["patchId"] == expected_patch_id
                    and marker["phase"] in ("restoring", "complete"), "upgrade_rollback_invalid")
            record_path = _upgrade_history(state, marker["transactionSha256"])
            raw = _read(record_path, 65536)
            require(hashlib.sha256(raw).hexdigest() == marker["transactionSha256"], "upgrade_history_changed")
            receipt = _load(record_path)
        else:
            candidates = [(path, _load(path)) for path in (state / JOURNAL, state / RECEIPT)
                          if os.path.lexists(path)]
            require(bool(candidates), "not_applied")
            source, receipt = candidates[0]
            require(receipt.get("schema") == UPGRADE_SCHEMA, "upgrade_required")
            raw = _read(source, 65536)
            marker = {"schema": ROLLBACK_SCHEMA, "patchId": expected_patch_id,
                      "transactionSha256": hashlib.sha256(raw).hexdigest(), "phase": "restoring"}
        require(receipt.get("schema") == UPGRADE_SCHEMA, "upgrade_required")
        _receipt_matches(receipt, image, base_image_id, rootfs_uuid, expected_patch_id)
        previous_raw, previous = _previous_receipt(state, receipt)
        if marker["phase"] == "complete":
            require(_read(state / RECEIPT, 65536) == previous_raw and not os.path.lexists(state / JOURNAL),
                    "upgrade_rollback_changed")
            result = _verified(image, previous, previous["files"])
            return {**result, "undonePatchId": expected_patch_id, "originalInodeRestored": True}
        _upgrade_state_matches(state, receipt, previous_raw)
        _retain_receipt(state, raw)
        _directory(marker_path.parent, create=True)
        _write(marker_path, marker)
        stage = _restore_image(image, state, receipt, rootfs_uuid)
        _write_bytes(state / RECEIPT, previous_raw)
        if os.path.lexists(stage):
            require(_identity(_regular(stage)) != receipt["originalIdentity"], "stage_changed")
            stage.unlink()
            _sync_directory(image.parent)
        if os.path.lexists(state / JOURNAL):
            current = _load(state / JOURNAL)
            require(current["schema"] == UPGRADE_SCHEMA and current["patchId"] == expected_patch_id
                    and current["previousReceiptSha256"] == receipt["previousReceiptSha256"], "state_mismatch")
            (state / JOURNAL).unlink()
        _sync_directory(state)
        _write(marker_path, {**marker, "phase": "complete"})
        result = _verified(image, previous, previous["files"])
        return {**result, "changed": True, "undonePatchId": expected_patch_id, "originalInodeRestored": True}


def rollback(root: Path, rootfs_path: Path, base_image_id: str, rootfs_uuid: str,
             state_path: Path) -> dict[str, Any]:
    from .functional_prestart import refuse_graphics_rollback
    refuse_graphics_rollback(state_path)
    image, state = map(Path, (rootfs_path, state_path))
    require(os.geteuid() == 0, "root_required")
    require(isinstance(base_image_id, str) and IMAGE.fullmatch(base_image_id) is not None
            and isinstance(rootfs_uuid, str) and UUID.fullmatch(rootfs_uuid) is not None,
            "request_invalid")
    with _lock(state, write=True):
        _not_attached(image)
        records = [_load(path) for path in (state / RECEIPT, state / JOURNAL) if os.path.lexists(path)]
        require(bool(records), "not_applied")
        require(all(record["schema"] == STATE_SCHEMA for record in records), "explicit_upgrade_rollback_required")
        receipt = records[0]
        _receipt_matches(receipt, image, base_image_id, rootfs_uuid, receipt["patchId"])
        for other in records[1:]:
            require(all(receipt.get(key) == value for key, value in other.items() if key != "appliedIdentity"),
                    "state_mismatch")
        stage = _restore_image(image, state, receipt, rootfs_uuid)
        disabled = {"schema": DISABLED_SCHEMA, "enabled": False, "patchId": receipt["patchId"]}
        if "versionedManifestSha256" in receipt:
            disabled["versionedManifestSha256"] = receipt["versionedManifestSha256"]
        _write(state / DISABLED, disabled)
        if os.path.lexists(stage):
            require(_identity(_regular(stage)) != receipt["originalIdentity"], "stage_changed")
            stage.unlink()
            _sync_directory(image.parent)
        for path in (state / RECEIPT, state / JOURNAL):
            if path.exists():
                path.unlink()
        _sync_directory(state)
        return {"ok": True, "selected": False, "state": "original", "changed": True,
                "patchId": receipt["patchId"], "baseImageId": base_image_id, "rootfsUuid": rootfs_uuid,
                "originalInodeRestored": True}
