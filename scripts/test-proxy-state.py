#!/usr/bin/env python3
"""Run the JVM-only ProxyStateStore transaction and recovery contracts."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import sys
import time


import argparse
_parser = argparse.ArgumentParser(description=__doc__)
_parser.add_argument('--project-root', type=Path)
_arguments = _parser.parse_args()
ROOT = (_arguments.project_root or Path(__file__).resolve().parents[1]).resolve(strict=True)
DAEMON = ROOT / "daemon"
TEST_CLASS = "dev.xenoid.daemon.ProxyStateStoreTest"
sys.path.insert(0, str(ROOT / "src"))
from xenoid.process import run_bounded  # noqa: E402


def _gradle_command() -> list[str] | None:
    # Test-only explicit launcher; never change PATH or the daemon build inputs.
    explicit = os.environ.get("XENOID_PROXY_STATE_GRADLE")
    if explicit:
        import stat
        path = Path(explicit)
        if not path.is_absolute() or path.resolve(strict=True) != path:
            raise ValueError("gradle_test_launcher_must_be_absolute_canonical")
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or info.st_nlink != 1 or info.st_mode & 0o022
                or not os.access(path, os.X_OK)):
            raise ValueError("gradle_test_launcher_untrusted")
        return [str(path)]
    wrapper = DAEMON / "gradlew"
    if wrapper.is_file() and os.access(wrapper, os.X_OK):
        return [str(wrapper)]
    gradle = shutil.which("gradle")
    return [gradle] if gradle else None


def main() -> int:
    command = _gradle_command()
    if command is None:
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": "gradle_unavailable",
                    "testClass": TEST_CLASS,
                },
                sort_keys=True,
                separators=(",", ":"),
            )
        )
        return 2
    completed = run_bounded(
        [
            *command,
            "--no-daemon",
            "--console=plain",
            ":app:testDebugUnitTest",
            "--tests",
            TEST_CLASS,
        ],
        cwd=DAEMON,
        deadline=time.monotonic() + 300.0,
        env={
            **os.environ,
            "LC_ALL": "C",
            "TZ": "UTC",
        },
        project_root=ROOT,
    )
    ok = completed.ok
    print(
        json.dumps(
            {
                "ok": ok,
                "error": (
                    None
                    if ok
                    else completed.error_code
                    or "proxy_state_contract_failed"
                ),
                "returncode": completed.returncode,
                **(
                    {}
                    if ok
                    else {
                        "detail": (
                            completed.stderr_tail
                            or completed.stdout_tail
                        )[-1024:]
                    }
                ),
            },
            sort_keys=True,
            separators=(",", ":"),
        )
    )
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
