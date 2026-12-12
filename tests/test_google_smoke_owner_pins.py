"""Portable Google smoke source-owner regressions; no runtime/device endpoints.

Positive imports execute the actual repository config/Google modules in a clean
child interpreter. Negative import objects are explicitly controlled endpoints.
"""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
HELPER = ROOT / "scripts/google_services_smoke_contract.py"
OWNER_PATHS = {"src/xenoid/config.py", "src/xenoid/google_services.py",
               "src/xenoid/backend.py", "src/xenoid/cli.py"}


def load_helper():
    name = "_test_google_smoke_owner_contract"
    spec = importlib.util.spec_from_file_location(name, HELPER)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # Required by the real dataclass decorator.
    spec.loader.exec_module(module)
    return module


class GoogleSmokeOwnerPins(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.helper = load_helper()
        cls.sources = {name: (ROOT / name).read_bytes() for name in OWNER_PATHS}

    def fixture(self, root):
        for name, raw in self.sources.items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(raw)

    def test_exact_four_repository_sources_and_real_owned_imports(self):
        self.assertEqual(set(self.helper.OWNER_PINS), OWNER_PATHS)
        for name, raw in self.sources.items():
            with self.subTest(path=name):
                self.assertFalse((ROOT / name).is_symlink())
                self.assertEqual(hashlib.sha256(raw).hexdigest(), self.helper.OWNER_PINS[name])
        child = r'''
import importlib.util,json,pathlib,sys
root=pathlib.Path(sys.argv[1]).resolve()
spec=importlib.util.spec_from_file_location("_isolated_google_owner",root/"scripts/google_services_smoke_contract.py")
helper=importlib.util.module_from_spec(spec);sys.modules[spec.name]=helper;spec.loader.exec_module(helper)
config,google=helper.owner_modules(root)
assert config.__name__=="xenoid.config" and google.__name__=="xenoid.google_services"
assert pathlib.Path(config.__file__).resolve()==root/"src/xenoid/config.py"
assert pathlib.Path(google.__file__).resolve()==root/"src/xenoid/google_services.py"
print(json.dumps({"configOwned":True,"googleOwned":True,"fourPinsChecked":len(helper.OWNER_PINS)}))
'''
        environment = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
        environment.pop("PYTHONPATH", None)
        result = subprocess.run([sys.executable, "-B", "-c", child, str(ROOT)],
                                check=True, capture_output=True, text=True,
                                env=environment, timeout=30)
        self.assertEqual(result.stderr, "")
        self.assertEqual(json.loads(result.stdout),
                         {"configOwned": True, "googleOwned": True, "fourPinsChecked": 4})

    def test_each_changed_or_missing_owner_refuses_before_import(self):
        for name in sorted(OWNER_PATHS):
            for kind in ("changed", "missing"):
                with self.subTest(path=name, kind=kind), tempfile.TemporaryDirectory() as directory:
                    root = Path(directory).resolve()
                    self.fixture(root)
                    target = root / name
                    if kind == "changed":
                        target.write_bytes(self.sources[name] + b"\n# changed owner source\n")
                    else:
                        target.unlink()
                    before_path = list(sys.path)
                    with patch.object(self.helper.importlib, "import_module",
                                      side_effect=AssertionError("must refuse before import")) as imported:
                        with self.assertRaisesRegex(self.helper.ContractFailure,
                                                    "^google_test_owner_source_mismatch$"):
                            self.helper.owner_modules(root)
                    imported.assert_not_called()
                    self.assertEqual(sys.path, before_path)

    def test_same_bytes_symlink_owner_refuses_before_import(self):
        for name in sorted(OWNER_PATHS):
            with self.subTest(path=name), tempfile.TemporaryDirectory() as directory:
                root = Path(directory).resolve()
                self.fixture(root)
                target = root / name
                actual = target.with_name(target.name + ".actual")
                target.rename(actual)
                target.symlink_to(actual.name)
                self.assertEqual(hashlib.sha256(target.read_bytes()).hexdigest(),
                                 self.helper.OWNER_PINS[name])
                with patch.object(self.helper.importlib, "import_module",
                                  side_effect=AssertionError("must refuse symlink before import")):
                    with self.assertRaisesRegex(self.helper.ContractFailure,
                                                "^google_test_owner_source_mismatch$"):
                        self.helper.owner_modules(root)

    def test_foreign_cached_import_ownership_refuses_without_fallback(self):
        for foreign_name in ("config", "google_services"):
            modules = []
            for name in ("config", "google_services"):
                module = types.ModuleType("xenoid." + name)
                module.__file__ = str(ROOT / ("foreign/" if name == foreign_name
                                             else "src/xenoid/") / (name + ".py"))
                modules.append(module)
            before_path = list(sys.path)
            try:
                with patch.object(self.helper.importlib, "import_module", side_effect=modules) as imported:
                    with self.assertRaisesRegex(self.helper.ContractFailure,
                                                "^google_test_owner_import_mismatch$"):
                        self.helper.owner_modules(ROOT)
                    self.assertEqual([call.args for call in imported.call_args_list],
                                     [("xenoid.config",), ("xenoid.google_services",)])
            finally:
                sys.path[:] = before_path


if __name__ == "__main__":
    unittest.main()
