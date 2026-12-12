#!/usr/bin/env python3
"""Offline cold-boot contracts. All guest tools operate on disposable fixtures."""
from pathlib import Path
import json
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from xenoid import device_identity as identity
from xenoid.operation_lock import instance_operation_lock
from xenoid.util import command_timeout

# Exercise the generated shell without Android privileges or a Docker daemon.
TOOLS = r"""
getprop() {
    case "$1" in
      sys.boot_completed) echo "$BOOT" ;;
      -T) echo '[sys.boot_completed]: [string]'
          for n in ro.serialno ro.boot.serialno net.hostname; do
            if [ -f "$n" ]; then echo "[$n]: [string]"; fi
          done
          if [ -n "$EXTRA" ]; then echo "$EXTRA"; fi ;;
      *) if [ -f "$1" ]; then cat "$1"; fi; echo ;;
    esac
}
setprop() {
    [ ! -e "$1" ] && [ "$1" != "$DENY" ] || return 1
    printf '%s' "$2" > "$1"
    echo "$1" >> calls
}
stat() {
    if [ "$3" = . ]; then echo '0:0:700'; return; fi
    size=$(wc -c < "$3" | tr -d ' ')
    meta=0:0:600:1
    if [ "$3" = serial ]; then meta=$META; fi
    case "$2" in
      %s) echo "$size" ;;
      %u:%g:%a:%h) echo "$meta" ;;
      *) echo "1:2:$meta:$size:3:4" ;;
    esac
}
if ! command -v sha256sum >/dev/null; then sha256sum() { shasum -a 256 "$@"; }; fi
"""


class StagedBoot(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.context = SimpleNamespace(instance_id=self.root.name, state_root=self.root)
        self.cfg = SimpleNamespace(cold_profile={"build": {"device": "bluejay"}})
        self.cid = "a" * 64
        self.started = "first"
        store = identity.DeviceIdentityStore(self.context)
        self.serial = store.initialize()["stable"]["serial"]
        _, boot = store.prepare_epoch(self.cid)
        store.mark_applied(boot["containerEpoch"])
        self.leaves = {"serial": self.serial + "\n", "hostname": "fixture-host\n",
                       "effective.json": json.dumps({"ids": {"serial": self.serial},
                                                     "usb": {"serial": self.serial}}) + "\n"}
        for k, v in self.leaves.items():
            (self.root / k).write_text(v)
        self.env = {"PATH": "/bin:/usr/bin:/sbin:/usr/sbin", "META": "0:0:644:1",
                    "EXTRA": "", "DENY": "", "BOOT": "1"}
        self.auth = self.cleared = 0
        self.on_write = None

    def _owned_container_record(self, **kw):
        return {"Id": self.cid, "State": {"Running": True, "Paused": False,
                                          "StartedAt": self.started}}, ""

    def execute(self, script):
        script = script.replace("/system/bin/setprop ", "setprop ").replace("PATH=/system/bin", "")
        script = script.replace("d=/data/local/tmp/xenoid-profile", "d=.")
        self.assertNotIn("/system/bin", script)
        self.assertNotIn("/data/", script)
        proc = subprocess.run(["/bin/sh", "-c", TOOLS + script], cwd=self.root, env=self.env,
                              text=True, capture_output=True, timeout=10)
        return {"ok": proc.returncode == 0, "exit": proc.returncode,
                "stdout": proc.stdout.strip(), "stderr": proc.stderr.strip()}

    def docker_exec(self, argv, **kw):
        self.assertEqual(argv, ["/system/bin/sh", "-c", identity._BOOT_READ])
        return self.execute(argv[-1])

    def daemon_client(self, **kw):
        self.auth += 1
        return self

    def _clear_token(self):
        self.cleared += 1

    def root_exec(self, command):
        self.assertNotIn(self.serial, command)
        self.assertNotIn("fixture-host", command)
        self.assertLess(len(command.encode()), 3800)
        if self.on_write:
            response = self.on_write()
            if response is not None:
                return response
        return self.execute(command)

    def restore(self, **kw):
        with instance_operation_lock(self.root):
            result = identity.restore_staged_boot(self, **kw)
        self.assertEqual(self.auth, self.cleared)
        self.assertNotIn(self.serial, str(result))
        self.assertNotIn("fixture-host", str(result))
        return result

    def test_same_container_restart_idempotence_and_observation(self):
        state = (self.root / identity.STATE_FILENAME).read_bytes()
        status = identity.staged_boot_status(self)
        self.assertFalse(status["ok"])
        self.assertEqual(status["missingCount"], 3)
        self.assertEqual(self.auth, 0)
        self.assertTrue(self.restore()["ok"])
        self.assertTrue(identity.staged_boot_status(self)["ok"])
        self.assertFalse(self.restore()["changed"])
        self.assertEqual(self.auth, 1)
        self.started = "second"
        for name in identity._BOOT_PROPERTIES:
            (self.root / name).unlink()
        self.assertFalse(identity.staged_boot_status(self)["ok"])
        self.assertTrue(self.restore()["ok"])
        self.assertEqual((self.root / "calls").read_text().splitlines(), list(identity._BOOT_PROPERTIES)*2)
        self.assertEqual((self.root / identity.STATE_FILENAME).read_bytes(), state)
        for k, v in self.leaves.items():
            self.assertEqual((self.root / k).read_text(), v)

    def test_only_absent(self):
        (self.root / "ro.serialno").write_text(self.serial)
        self.assertTrue(self.restore()["ok"])
        self.assertEqual((self.root / "calls").read_text().splitlines(), ["ro.boot.serialno", "net.hostname"])

    def test_conflict_and_defined_empty(self):
        for k in identity._BOOT_PROPERTIES:
            for v in ("other", ""):
                (self.root / k).write_text(v)
                self.assertFalse(self.restore()["ok"])
                (self.root / k).unlink()
        self.assertEqual(self.auth, 0)

    def test_missing_invalid_or_duplicate_stage(self):
        for k, bad in (("serial", "different"), ("hostname", "a;exit"),
                       ("hostname", "bad\nname"), ("effective.json", '{"ids": {}, "ids": {}}'),
                       ("effective.json", self.leaves["effective.json"].replace(self.serial, "wrong", 1))):
            (self.root / k).write_text(bad)
            self.assertFalse(self.restore()["ok"])
            (self.root / k).unlink()
            self.assertFalse(self.restore()["ok"])
            (self.root / k).write_text(self.leaves[k])
        self.assertEqual(self.auth, 0)

    def test_no_owner_or_regeneration(self):
        self.assertFalse(identity.restore_staged_boot(self)["ok"])
        self.assertFalse(self.restore(timeout=1)["ok"])
        with command_timeout(1):
            self.assertFalse(self.restore()["ok"])
        for name in (identity.REGENERATE_FILENAME, *identity._LEGACY_JOURNAL_MARKERS):
            (self.root / name).touch()
            self.assertTrue(self.restore()["skipped"])
            (self.root / name).unlink()
        (self.root / identity.STATE_FILENAME).unlink()
        self.assertTrue(self.restore()["skipped"])
        self.assertEqual(self.auth, 0)

    def test_fresh_guest_and_new_owner_defer_to_existing_lifecycle(self):
        self.cid = "b" * 64
        self.assertEqual(self.restore()["reason"], "new_container")
        self.cid = "a" * 64
        store = identity.DeviceIdentityStore(self.context)
        state = store.load()
        store.save({**state, "active": None})
        self.assertEqual(self.restore()["reason"], "identity_owner_pending")
        self.cfg.cold_profile = None
        self.assertEqual(self.restore()["reason"], "not_configured")
        self.assertEqual(self.auth, 0)

    def test_interrupted_read_or_restarted_container(self):
        original = self.docker_exec

        def interrupted(argv, **kwargs):
            result = original(argv, **kwargs)
            result["stdout"] = result["stdout"][3:]
            return result
        self.docker_exec = interrupted
        self.assertFalse(self.restore()["ok"])

        def restarted(argv, **kwargs):
            result = original(argv, **kwargs)
            self.started = "restarted"
            return result
        self.docker_exec = restarted
        self.assertFalse(self.restore()["ok"])
        self.assertEqual(self.auth, 0)

    def test_staged_file_changed_during_attempt(self):
        def changed():
            (self.root / "hostname").write_text("different")
        self.on_write = changed
        self.assertFalse(self.restore()["ok"])
        self.assertFalse((self.root / "calls").exists())

    def test_denial_partial_and_unknown_result(self):
        self.on_write = lambda: {"ok": True}
        self.assertFalse(self.restore()["ok"])
        self.on_write = lambda: {"ok": True, "exit": 0, "stdout": "boot-restored"}
        self.assertFalse(self.restore()["ok"])
        self.on_write = lambda: (_ for _ in ()).throw(TimeoutError(self.serial))
        self.assertFalse(self.restore()["ok"])
        self.on_write = None
        self.env["DENY"] = "ro.boot.serialno"
        self.assertFalse(self.restore()["ok"])
        self.assertEqual((self.root / "calls").read_text().splitlines(), ["ro.serialno"])

    def test_race_before_first_setter(self):
        def changed():
            (self.root / "net.hostname").write_text("different")
        self.on_write = changed
        self.assertFalse(self.restore()["ok"])
        self.assertFalse((self.root / "calls").exists())

    def test_invalid_listing_and_early_boot(self):
        for row in ("[net.hostname] : [string]", "[ro.serialno]: truncated"):
            self.env["EXTRA"] = row
            self.assertFalse(self.restore()["ok"])
        self.assertEqual(self.auth, 0)
        self.env.update(EXTRA="", BOOT="0")
        self.assertFalse(self.restore()["ok"])
        self.assertFalse((self.root / "calls").exists())

    def test_metadata_and_duplicate_properties(self):
        for meta in ("1:0:644:1", "0:0:666:1", "0:0:644:2"):
            self.env["META"] = meta
            self.assertFalse(self.restore()["ok"])
        self.env.update(META="0:0:600:1", EXTRA="[ro.serialno]: [string]")
        (self.root / "ro.serialno").write_text(self.serial)
        self.assertFalse(self.restore()["ok"])
        self.assertEqual(self.auth, 0)


if __name__ == "__main__":
    unittest.main()
