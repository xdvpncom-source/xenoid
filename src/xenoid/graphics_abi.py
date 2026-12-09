"""Offline producer/consumer ABI checks for optional graphics payloads.

This validates source agreement and ELF linkage inputs. It does not execute an
Android library or claim Vulkan/WebGL support; those require live acceptance.
"""
from contextlib import contextmanager
import hashlib
import mmap
import os
from pathlib import Path
import stat
import struct

GETTER = "gralloc_get_linear_buffer_info_v1"
RETIRED_GETTER = "xenoid_" + GETTER
PRODUCERS = tuple("vendor/lib64/hw/gralloc." + alias + ".so"
                  for alias in ("redroid", "raven", "bluejay"))
CONSUMERS = ("vendor/lib64/egl/libEGL_mesa.so", "vendor/lib64/hw/vulkan.lvp.so")
MAXIMUM = 128 * 1024 * 1024
HEADER_SHA256 = "b7c9076e5c441d0839dcf827e31ba179a560347453196928fdca39c392da7157"


class GraphicsAbiError(ValueError):
    pass


def require(value, code):
    if not value:
        raise GraphicsAbiError("graphics_linear_abi_" + code)


def resolved_equals(path, expected):
    try:
        return path.resolve(strict=True) == expected
    except (OSError, RuntimeError):
        return False


@contextmanager
def snapshot(path, maximum=MAXIMUM):
    requested = Path(path)
    path = Path(os.path.abspath(requested))
    require(resolved_equals(requested, path), "file_alias")
    initial = path.lstat()
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        before = os.fstat(fd)
        identity = lambda value: (value.st_dev, value.st_ino, value.st_size,
                                  value.st_mtime_ns, value.st_ctime_ns)
        require(identity(initial) == identity(before), "file_changed")
        require(stat.S_ISREG(before.st_mode) and 64 <= before.st_size <= maximum,
                "file_invalid")
        require(resolved_equals(path, path)
                and identity(path.lstat()) == identity(before), "file_changed")
        with mmap.mmap(fd, 0, access=mmap.ACCESS_READ) as raw:
            yield raw
        after = os.fstat(fd)
        require(resolved_equals(path, path)
                and identity(before) == identity(after) == identity(path.lstat()),
                "file_changed")
    finally:
        os.close(fd)


def exports(raw):
    """Read defined public function symbols from an ELF64 little-endian DSO."""
    require(len(raw) >= 64 and raw[:7] == b"\x7fELF\x02\x01\x01", "elf_header")
    header = struct.unpack_from("<16sHHIQQQIHHHHHH", raw)
    require(header[1] == 3 and header[2] == 183 and header[8] == 64,
            "elf_not_aarch64_dso")
    offset, entry_size, count = header[6], header[11], header[12]
    require(entry_size == 64 and 0 < count <= 8192
            and offset >= 64 and offset + count * 64 <= len(raw), "elf_sections")
    sections = [struct.unpack_from("<IIQQQQIIQQ", raw, offset + i * 64)
                for i in range(count)]
    found = set()
    dynamic = [section for section in sections if section[1] == 11]
    require(len(dynamic) == 1, "elf_dynamic_symbols")
    for section in dynamic:  # SHT_DYNSYM, not an arbitrary string occurrence.
        start, size, link, symbol_size = section[4], section[5], section[6], section[9]
        require(symbol_size == 24 and size % 24 == 0 and size <= 8 * 1024 * 1024
                and start + size <= len(raw) and link < count, "elf_symbols")
        strings = sections[link]
        require(strings[1] == 3 and strings[4] + strings[5] <= len(raw), "elf_strings")
        for position in range(start, start + size, 24):
            name, info, other, index, value, _ = struct.unpack_from("<IBBHQQ", raw, position)
            if index == 0 or value == 0 or info & 15 != 2 or info >> 4 not in (1, 2) or other & 3:
                continue
            require(index < count, "elf_symbol_section")
            owner = sections[index]
            require(owner[1] == 1 and owner[2] & 6 == 6
                    and owner[3] <= value < owner[3] + owner[5]
                    and owner[4] + owner[5] <= len(raw), "elf_symbol_section")
            require(name < strings[5], "elf_symbol_name")
            first = strings[4] + name
            last = raw.find(b"\0", first, strings[4] + strings[5])
            require(last >= first and last - first <= 4096, "elf_symbol_name")
            found.add(bytes(raw[first:last]))
    return found


def check_producer(raw):
    names = exports(raw)
    require(GETTER.encode() in names and RETIRED_GETTER.encode() not in names,
            "producer_export_mismatch")


def check_consumer(raw):
    exports(raw)  # Architecture/type/section validation also applies to consumers.
    require(raw.find(b"\0" + GETTER.encode() + b"\0") >= 0
            and raw.find(b"\0" + RETIRED_GETTER.encode() + b"\0") < 0,
            "consumer_lookup_mismatch")


def check_headers(producer, consumer):
    """Check actual build headers, not only a declared ABI label."""
    require(producer == consumer and len(producer) <= 65536, "source_headers_differ")
    digest = hashlib.sha256(producer).hexdigest()
    require(digest == HEADER_SHA256, "source_contract_changed")
    return digest


def validate_payload(directory):
    """Fail before payload import if any alias/linked consumer has mixed ABI."""
    directory = Path(directory)
    for relative in PRODUCERS:
        with snapshot(directory / relative) as raw:
            check_producer(raw)
    for relative in CONSUMERS:
        with snapshot(directory / relative) as raw:
            check_consumer(raw)
    return {"getter": GETTER, "producerAliases": len(PRODUCERS),
            "consumerLibraries": len(CONSUMERS), "runtimeTested": False}


def read_header(path):
    with snapshot(path, maximum=65536) as raw:
        return bytes(raw)
