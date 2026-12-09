"""Offline ELF/header rejection and actual dynamic resolver regression."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest

from xenoid import graphics_abi as abi

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests/graphics-linear-abi"


def elf(name, defined=True):
    """Minimal parser fixture, explicitly not an executable GPU artifact."""
    strings = b"\0" + name.encode() + b"\0"
    text_offset = (320 + len(strings) + 3) & ~3
    sym_offset = (text_offset + 4 + 7) & ~7
    symbol = struct.pack("<IBBHQQ", 1, 0x12, 0, 1 if defined else 0, 0x1000, 4)
    raw = bytearray(sym_offset + 48)
    ident = b"\x7fELF\x02\x01\x01" + bytes(9)
    struct.pack_into("<16sHHIQQQIHHHHHH", raw, 0, ident, 3, 183, 1, 0, 0, 64, 0, 64, 0, 0, 64, 4, 0)
    struct.pack_into("<IIQQQQIIQQ", raw, 128, 0, 1, 6, 0x1000, text_offset, 4, 0, 0, 4, 0)
    struct.pack_into("<IIQQQQIIQQ", raw, 192, 0, 3, 0, 0, 320, len(strings), 0, 0, 1, 0)
    struct.pack_into("<IIQQQQIIQQ", raw, 256, 0, 11, 0, 0, sym_offset, 48, 2, 0, 8, 24)
    raw[320:320+len(strings)] = strings
    raw[text_offset:text_offset+4] = b"\xc0\x03\x5f\xd6"
    raw[sym_offset+24:sym_offset+48] = symbol
    return bytes(raw)


class ElfAndSourceTests(unittest.TestCase):
    def test_matched_neutral_pair_and_actual_headers(self):
        abi.check_producer(elf(abi.GETTER))
        abi.check_consumer(elf(abi.GETTER))
        raw = (FIXTURE / "xenoid_linear_gralloc.h").read_bytes()
        self.assertEqual(abi.check_headers(raw, raw), "b7c9076e5c441d0839dcf827e31ba179a560347453196928fdca39c392da7157")

    def test_producer_fixture_is_the_unchanged_published_source(self):
        raw = (FIXTURE / "linear_metadata.cpp").read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(),
                         "fe9bf27a5925484cddcfeb1d0ddcc54a32d780ff685919eac0d873a22a29ed2f")

    def test_real_package_cli_refuses_mixed_pair_without_private_paths(self):
        with tempfile.TemporaryDirectory() as name:
            directory = Path(name).resolve()
            for path in (*abi.PRODUCERS, *abi.CONSUMERS):
                target = directory / path; target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(elf(abi.GETTER))
            args = [sys.executable, "-B", str(ROOT / "scripts/check-graphics-linear-abi.py"),
                    "--payload", str(directory), "--producer-header", str(FIXTURE / "xenoid_linear_gralloc.h"),
                    "--consumer-header", str(FIXTURE / "xenoid_linear_gralloc.h")]
            passed = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10)
            self.assertEqual(passed.returncode, 0, passed.stderr)
            self.assertTrue(json.loads(passed.stdout)["ok"])
            (directory / abi.CONSUMERS[-1]).write_bytes(elf(abi.RETIRED_GETTER))
            refused = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10)
            self.assertEqual(refused.returncode, 1)
            self.assertEqual(json.loads(refused.stdout),
                             {"ok": False, "error": "graphics_linear_abi_consumer_lookup_mismatch"})
            self.assertEqual(refused.stderr, b"")

    def test_neutral_producer_old_consumer_is_rejected(self):
        abi.check_producer(elf(abi.GETTER))
        with self.assertRaisesRegex(abi.GraphicsAbiError, "consumer_lookup_mismatch"):
            abi.check_consumer(elf(abi.RETIRED_GETTER))

    def test_undefined_getter_is_not_an_export(self):
        with self.assertRaisesRegex(abi.GraphicsAbiError, "producer_export_mismatch"):
            abi.check_producer(elf(abi.GETTER, defined=False))

    def test_wrong_architecture_and_truncated_sections(self):
        raw = bytearray(elf(abi.GETTER)); struct.pack_into("<H", raw, 18, 62)
        with self.assertRaisesRegex(abi.GraphicsAbiError, "aarch64"):
            abi.check_producer(raw)
        with self.assertRaises(abi.GraphicsAbiError):
            abi.check_producer(elf(abi.GETTER)[:100])

    def test_defined_getter_requires_a_real_executable_section(self):
        for invalid in ("index", "strings", "nobits", "not_allocated", "not_executable",
                        "outside_file", "outside_address"):
            raw = bytearray(elf(abi.GETTER))
            dynamic = struct.unpack_from("<IIQQQQIIQQ", raw, 256)
            symbol = dynamic[4] + 24
            if invalid == "index":
                struct.pack_into("<H", raw, symbol + 6, 65534)
            elif invalid == "strings":
                struct.pack_into("<H", raw, symbol + 6, 2)
            elif invalid == "nobits":
                struct.pack_into("<I", raw, 128 + 4, 8)
            elif invalid == "not_allocated":
                struct.pack_into("<Q", raw, 128 + 8, 4)
            elif invalid == "not_executable":
                struct.pack_into("<Q", raw, 128 + 8, 2)
            elif invalid == "outside_file":
                struct.pack_into("<Q", raw, 128 + 24, len(raw))
            else:
                struct.pack_into("<Q", raw, symbol + 8, 0x1004)
            with self.subTest(invalid=invalid), self.assertRaisesRegex(
                    abi.GraphicsAbiError, "elf_symbol_section"):
                abi.check_producer(raw)

    def test_snapshot_rechecks_current_path_after_parent_replacement(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name).resolve()
            directory = root / "payload"; directory.mkdir()
            target = directory / "producer.so"; target.write_bytes(elf(abi.GETTER))
            with self.assertRaisesRegex(abi.GraphicsAbiError, "file_changed"):
                with abi.snapshot(target) as raw:
                    directory.rename(root / "previous")
                    directory.mkdir()
                    target.write_bytes(elf(abi.RETIRED_GETTER))
                    abi.check_producer(raw)

    def test_snapshot_refuses_initial_and_replaced_parent_aliases(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name).resolve()
            directory = root / "payload"; directory.mkdir()
            target = directory / "producer.so"; target.write_bytes(elf(abi.GETTER))
            alias = root / "alias"; alias.symlink_to(directory, target_is_directory=True)
            with self.assertRaisesRegex(abi.GraphicsAbiError, "file_alias"):
                with abi.snapshot(alias / target.name):
                    self.fail("parent alias was accepted")
            leaf = root / "leaf.so"; leaf.symlink_to(target)
            with self.assertRaisesRegex(abi.GraphicsAbiError, "file_alias"):
                with abi.snapshot(leaf):
                    self.fail("file alias was accepted")
            elsewhere = root / "elsewhere"; elsewhere.mkdir()
            child = elsewhere / "child"; child.mkdir()
            (elsewhere / target.name).write_bytes(elf(abi.RETIRED_GETTER))
            traversed = root / "traversed"; traversed.symlink_to(child, target_is_directory=True)
            with self.assertRaisesRegex(abi.GraphicsAbiError, "file_alias"):
                with abi.snapshot(traversed / ".." / target.name):
                    self.fail("symlink traversal was normalized into another file")
            loop = root / "loop"; loop.symlink_to(loop)
            with self.assertRaisesRegex(abi.GraphicsAbiError, "file_alias"):
                with abi.snapshot(loop):
                    self.fail("symlink cycle was accepted")
            with self.assertRaisesRegex(abi.GraphicsAbiError, "file_changed"):
                with abi.snapshot(target) as raw:
                    moved = root / "previous"; directory.rename(moved)
                    directory.symlink_to(moved, target_is_directory=True)
                    abi.check_producer(raw)

    def test_snapshot_accepts_a_stable_relative_path(self):
        with tempfile.TemporaryDirectory() as name:
            target = Path(name).resolve() / "producer.so"
            target.write_bytes(elf(abi.GETTER))
            with abi.snapshot(os.path.relpath(target)) as raw:
                abi.check_producer(raw)

    def test_mixed_build_headers_are_rejected(self):
        raw = (FIXTURE / "xenoid_linear_gralloc.h").read_bytes()
        old = raw.replace(abi.GETTER.encode(), abi.RETIRED_GETTER.encode())
        for producer, consumer in ((raw, old), (old, old)):
            with self.assertRaises(abi.GraphicsAbiError):
                abi.check_headers(producer, consumer)

    def test_payload_validates_every_alias_and_consumer(self):
        with tempfile.TemporaryDirectory() as name:
            directory = Path(name).resolve()
            for path in (*abi.PRODUCERS, *abi.CONSUMERS):
                target = directory / path; target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(elf(abi.GETTER))
            self.assertFalse(abi.validate_payload(directory)["runtimeTested"])
            (directory / abi.CONSUMERS[-1]).write_bytes(elf(abi.RETIRED_GETTER))
            with self.assertRaisesRegex(abi.GraphicsAbiError, "consumer_lookup_mismatch"):
                abi.validate_payload(directory)


@unittest.skipUnless(shutil.which("c++"), "host C++ compiler required for resolver regression")
class ActualResolverTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory(prefix="graphics-linear-abi-")
        cls.addClassCleanup(cls.temporary.cleanup)
        cls.directory = Path(cls.temporary.name)
        cxx = shutil.which("c++")
        common = [cxx, "-std=c++17", "-O1", "-I"+str(ROOT/"native/xenoid-gralloc")]
        cls.provider = cls.directory / "producer.so"
        cls.command([*common, "-I"+str(FIXTURE), "-DXENOID_MESA_LINEAR_GRALLOC_V1",
                     "-dynamiclib" if sys.platform == "darwin" else "-shared", "-fPIC",
                     str(FIXTURE/"linear_metadata.cpp"), str(FIXTURE/"module.cpp"), "-o", str(cls.provider)])
        foreign_source = cls.directory / "foreign.cpp"
        foreign_source.write_text('#include "android_compat.h"\n#include "xenoid_linear_gralloc.h"\n'
                                  'extern "C" { gralloc_module_t HMI{}; }\n'
                                  'extern "C" void* dependency(){return reinterpret_cast<void*>(&gralloc_get_linear_buffer_info_v1);}\n')
        cls.foreign = cls.directory / "foreign.so"
        cls.command([*common, "-I"+str(FIXTURE),
                     "-dynamiclib" if sys.platform == "darwin" else "-shared", "-fPIC",
                     str(foreign_source), str(cls.provider), "-o", str(cls.foreign)])
        old = cls.directory / "headers-old"; old.mkdir()
        (old/"xenoid_linear_gralloc.h").write_bytes((FIXTURE/"xenoid_linear_gralloc.h").read_bytes().replace(
            abi.GETTER.encode(), abi.RETIRED_GETTER.encode()))
        cls.programs = {}
        for variant, include in (("neutral", FIXTURE), ("old", old)):
            program = cls.directory / variant
            # Quoted include searches resolve.cpp's directory first. Compile an
            # unchanged temporary copy so the ACTUAL supplied header is chosen.
            source = cls.directory / (variant+".cpp")
            source.write_bytes((FIXTURE/"resolve.cpp").read_bytes())
            cls.command([*common, "-I"+str(include), str(source), "-ldl", "-o", str(program)])
            cls.programs[variant] = program

    @staticmethod
    def command(args):
        value = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
        if value.returncode:
            raise AssertionError(value.stderr.decode("utf-8", "replace")[:4096])
        return value.stdout

    def test_actual_producer_neutral_consumer_resolves_and_returns_metadata(self):
        result = json.loads(self.command([str(self.programs["neutral"]), str(self.provider)]))
        self.assertEqual(result, {"sameElf": True, "accepted": True, "getterRc": 0})

    def test_getter_from_another_loaded_elf_is_rejected(self):
        result = json.loads(self.command([str(self.programs["neutral"]), str(self.foreign)]))
        self.assertFalse(result["sameElf"])
        self.assertFalse(result["accepted"])

    def test_actual_producer_retired_lookup_fails_without_weakening_getter(self):
        result = json.loads(self.command([str(self.programs["old"]), str(self.provider)]))
        self.assertFalse(result["sameElf"])
        self.assertFalse(result["accepted"])


if __name__ == "__main__":
    unittest.main()
