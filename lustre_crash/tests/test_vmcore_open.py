"""Tests for lustre-drgn-tools/vmcore_open.py on synthetic dump files."""

import importlib.util
import struct
import sys
import types
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[2] / "lustre-drgn-tools" / "vmcore_open.py"
_spec = importlib.util.spec_from_file_location("vmcore_open", _SRC)
vo = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(vo)

BLOCK = 4096


def _kdump_image(machine=b"Unknown"):
    """A raw kdump file as QEMU writes it: utsname blank but machine."""
    hdr = bytearray(BLOCK)
    hdr[:8] = b"KDUMP   "
    m = 12 + 4 * 65
    hdr[m:m + len(machine)] = machine
    return bytes(hdr) + b"\0" * BLOCK


def _flatten(image, chunk=1000):
    """The makedumpfile flattened form of *image*, header record last."""
    out = bytearray(vo.FLAT_HEADER_SIZE)
    out[:len(vo.FLAT_SIGNATURE)] = vo.FLAT_SIGNATURE
    pieces = [(o, image[o:o + chunk]) for o in range(0, len(image), chunk)]
    for off, data in pieces[1:] + pieces[:1]:
        out += struct.pack(">qq", off, len(data)) + data
    out += struct.pack(">qq", -1, -1)
    return bytes(out)


def _vmlinux(path, machine=62, little=True):
    e = "<" if little else ">"
    ident = b"\x7fELF\x02" + (b"\x01" if little else b"\x02") + b"\x01" + b"\0" * 9
    path.write_bytes(ident + struct.pack(e + "HH", 2, machine) + b"\0" * 44)
    return str(path)


class FakeProgram:
    def __init__(self, platform=None):
        self.platform = platform
        self.core = None

    def set_core_dump(self, path):
        self.core = path


class FakePlatform:
    def __init__(self, arch, flags):
        self.arch = arch
        self.flags = flags


@pytest.fixture
def fake_drgn(monkeypatch):
    """A stand-in drgn module, so the tests need no drgn install."""
    mod = types.ModuleType("drgn")
    mod.Program = FakeProgram
    mod.Platform = FakePlatform
    mod.Architecture = {n: n for n in ("X86_64", "AARCH64", "PPC64",
                                       "S390X", "RISCV64")}

    class Flags:
        IS_64_BIT = 1
        IS_LITTLE_ENDIAN = 2
    mod.PlatformFlags = Flags
    monkeypatch.setitem(sys.modules, "drgn", mod)
    monkeypatch.delenv(vo.ARCH_ENV, raising=False)
    return mod


@pytest.fixture
def elf_core(tmp_path):
    core = tmp_path / "vmcore.elf"
    core.write_bytes(b"\x7fELF\x02\x01\x01" + b"\0" * 200)
    return str(core)


@pytest.mark.parametrize("flat", [False, True])
def test_is_kdump(tmp_path, flat):
    core = tmp_path / "vmcore"
    image = _kdump_image()
    core.write_bytes(_flatten(image) if flat else image)
    assert vo.is_kdump(str(core))


def test_diskdump_signature(tmp_path):
    core = tmp_path / "vmcore"
    core.write_bytes(b"DISKDUMP" + _kdump_image()[8:])
    assert vo.is_kdump(str(core))


def test_elf_is_not_kdump(elf_core):
    assert not vo.is_kdump(elf_core)


@pytest.mark.parametrize("machine,arch", [(62, "X86_64"), (183, "AARCH64"),
                                          (22, "S390X")])
def test_vmlinux_arch(tmp_path, machine, arch):
    assert vo.vmlinux_arch(_vmlinux(tmp_path / "v", machine)) == (arch, True)


def test_vmlinux_big_endian(tmp_path):
    assert vo.vmlinux_arch(_vmlinux(tmp_path / "v", 21, little=False)) == \
        ("PPC64", False)


def test_vmlinux_not_elf(tmp_path):
    v = tmp_path / "v"
    v.write_bytes(b"not an elf file at all")
    with pytest.raises(vo.VmcoreOpenError, match="not an ELF"):
        vo.vmlinux_arch(str(v))


def test_vmlinux_unknown_machine(tmp_path):
    with pytest.raises(vo.VmcoreOpenError, match="--arch"):
        vo.vmlinux_arch(_vmlinux(tmp_path / "v", 9999))


def test_override_names():
    assert vo.override_arch("arm64") == ("AARCH64", True)
    assert vo.override_arch("X86_64") == ("X86_64", True)
    assert vo.override_arch("ppc64") == ("PPC64", False)
    with pytest.raises(vo.VmcoreOpenError, match="unknown architecture"):
        vo.override_arch("vax")


@pytest.mark.parametrize("flat", [False, True])
def test_kdump_gets_vmlinux_platform(tmp_path, fake_drgn, flat):
    core = tmp_path / "vmcore"
    image = _kdump_image()
    core.write_bytes(_flatten(image) if flat else image)
    prog = vo.open_vmcore(str(core), _vmlinux(tmp_path / "v"))
    assert prog.core == str(core)
    assert prog.platform.arch == "X86_64"
    assert prog.platform.flags == 3


def test_kdump_aarch64_vmlinux(tmp_path, fake_drgn):
    core = tmp_path / "vmcore"
    core.write_bytes(_kdump_image())
    prog = vo.open_vmcore(str(core), _vmlinux(tmp_path / "v", 183))
    assert prog.platform.arch == "AARCH64"


def test_kdump_without_vmlinux(tmp_path, fake_drgn):
    core = tmp_path / "vmcore"
    core.write_bytes(_kdump_image())
    with pytest.raises(vo.VmcoreOpenError, match="--vmlinux"):
        vo.open_vmcore(str(core), None)


def test_override_beats_vmlinux(tmp_path, fake_drgn):
    core = tmp_path / "vmcore"
    core.write_bytes(_kdump_image())
    prog = vo.open_vmcore(str(core), _vmlinux(tmp_path / "v"), arch="aarch64")
    assert prog.platform.arch == "AARCH64"


def test_override_from_env(tmp_path, fake_drgn, monkeypatch):
    core = tmp_path / "vmcore"
    core.write_bytes(_kdump_image())
    monkeypatch.setenv(vo.ARCH_ENV, "aarch64")
    prog = vo.open_vmcore(str(core), _vmlinux(tmp_path / "v"))
    assert prog.platform.arch == "AARCH64"


def test_elf_dump_unchanged(elf_core, fake_drgn):
    prog = vo.open_vmcore(elf_core, "/nonexistent/vmlinux")
    assert prog.platform is None
    assert prog.core == elf_core


def test_elf_dump_with_override(elf_core, fake_drgn):
    prog = vo.open_vmcore(elf_core, None, arch="x86_64")
    assert prog.platform.arch == "X86_64"


def test_missing_vmcoreinfo_is_explained(tmp_path, fake_drgn):
    class NoInfo(FakeProgram):
        def set_core_dump(self, path):
            raise Exception("VMCOREINFO not found")
    fake_drgn.Program = NoInfo
    core = tmp_path / "vmcore"
    core.write_bytes(_kdump_image())
    with pytest.raises(vo.VmcoreOpenError, match="-device vmcoreinfo"):
        vo.open_vmcore(str(core), _vmlinux(tmp_path / "v"))
