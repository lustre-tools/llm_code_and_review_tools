"""Tests for lustre-drgn-tools/qemu_kdump.py on synthetic dump files."""

import importlib.util
import struct
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[2] / "lustre-drgn-tools" / "qemu_kdump.py"
_spec = importlib.util.spec_from_file_location("qemu_kdump", _SRC)
qk = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(qk)

BLOCK = 4096
VMCOREINFO = b"OSRELEASE=5.14.0-test\nPAGESIZE=4096\n"


def _kdump_image(sysname=b"", machine=b"Unknown", vmcoreinfo=VMCOREINFO):
    """A raw kdump file: header block, sub-header block, VMCOREINFO."""
    hdr = bytearray(BLOCK)
    hdr[:8] = b"KDUMP   "
    struct.pack_into("<i", hdr, 8, 6)
    hdr[qk.UTS_OFFSET:qk.UTS_OFFSET + len(sysname)] = sysname
    m = qk.UTS_OFFSET + 4 * qk.UTS_LEN
    hdr[m:m + len(machine)] = machine
    struct.pack_into("<i", hdr, qk.BLOCK_SIZE_OFFSET, BLOCK)
    sub = bytearray(BLOCK)
    if vmcoreinfo:
        struct.pack_into("<QQ", sub, qk.SUB_VMCOREINFO_OFFSET,
                         2 * BLOCK, len(vmcoreinfo))
    return bytes(hdr) + bytes(sub) + vmcoreinfo.ljust(BLOCK, b"\0")


def _flatten(image, chunk=1000):
    """The makedumpfile flattened form of *image*, records out of order."""
    out = bytearray(qk.FLAT_HEADER_SIZE)
    out[:len(qk.FLAT_SIGNATURE)] = qk.FLAT_SIGNATURE
    pieces = [(o, image[o:o + chunk]) for o in range(0, len(image), chunk)]
    for off, data in pieces[1:] + pieces[:1]:
        out += struct.pack(">qq", off, len(data)) + data
    out += struct.pack(">qq", -1, -1)
    return bytes(out)


def _vmlinux(path, machine=62):
    ident = b"\x7fELF\x02\x01\x01" + b"\0" * 9
    path.write_bytes(ident + struct.pack("<HH", 2, machine) + b"\0" * 44)
    return str(path)


def _uts(data, i):
    off = qk.UTS_OFFSET + i * qk.UTS_LEN
    return data[off:off + qk.UTS_LEN].split(b"\0")[0]


@pytest.fixture(autouse=True)
def cache(tmp_path, monkeypatch):
    monkeypatch.setenv("LUSTRE_CRASH_CACHE", str(tmp_path / "cache"))


@pytest.mark.parametrize("flat", [False, True])
def test_qemu_dump_gets_fixed_copy(tmp_path, flat):
    image = _kdump_image()
    core = tmp_path / "vmcore"
    core.write_bytes(_flatten(image) if flat else image)
    vmlinux = _vmlinux(tmp_path / "vmlinux")

    fixed = qk.prepare_vmcore(str(core), vmlinux)

    assert fixed != str(core)
    data = Path(fixed).read_bytes()
    assert len(data) == len(image)
    assert _uts(data, 0) == b"Linux"
    assert _uts(data, 2) == b"5.14.0-test"
    assert _uts(data, 4) == b"x86_64"
    assert data[qk.FLAT_HEADER_SIZE:] == image[qk.FLAT_HEADER_SIZE:]
    assert qk.prepare_vmcore(str(core), vmlinux) == fixed


def test_aarch64_from_vmlinux(tmp_path):
    core = tmp_path / "vmcore"
    core.write_bytes(_kdump_image())
    fixed = qk.prepare_vmcore(str(core), _vmlinux(tmp_path / "v", 183))
    assert _uts(Path(fixed).read_bytes(), 4) == b"aarch64"


def test_makedumpfile_dump_untouched(tmp_path):
    core = tmp_path / "vmcore"
    core.write_bytes(_kdump_image(sysname=b"Linux", machine=b"x86_64"))
    assert qk.prepare_vmcore(str(core), "/nonexistent") == str(core)


def test_elf_dump_untouched(tmp_path):
    core = tmp_path / "vmcore"
    core.write_bytes(b"\x7fELF" + b"\0" * 100)
    assert qk.prepare_vmcore(str(core), None) == str(core)


def test_no_vmcoreinfo_is_explained(tmp_path):
    core = tmp_path / "vmcore"
    core.write_bytes(_kdump_image(vmcoreinfo=b""))
    with pytest.raises(qk.QemuKdumpError, match="-device vmcoreinfo"):
        qk.prepare_vmcore(str(core), _vmlinux(tmp_path / "vmlinux"))
    assert not list((tmp_path / "cache").iterdir())


def test_needs_vmlinux(tmp_path):
    core = tmp_path / "vmcore"
    core.write_bytes(_kdump_image())
    with pytest.raises(qk.QemuKdumpError, match="--vmlinux"):
        qk.prepare_vmcore(str(core), None)
