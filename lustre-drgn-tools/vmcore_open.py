"""Open a vmcore in drgn, naming its architecture when the dump does not.

libkdumpfile, which drgn uses for kdump-format (diskdump) files, takes
the architecture from the machine name in the dump header's utsname.
QEMU's dump-guest-memory (kdump-zlib, kdump-raw-zlib and the lzo and
snappy formats) leaves that name blank or "Unknown", so drgn refuses
the file with "kdump_get_string_attr(KDUMP_ATTR_ARCH_NAME): Key has no
value" unless the Program is made with a Platform.  crash, built for
one architecture, opens such a file anyway.

open_vmcore() gives every kdump-format file the platform of its
vmlinux (from the vmlinux's ELF header), or the one named by the
override (--arch, or $LUSTRE_CRASH_ARCH).  An ELF vmcore names its own
machine and is opened as before unless an override is given.
"""

import os
import struct

FLAT_SIGNATURE = b"makedumpfile\0"
FLAT_HEADER_SIZE = 4096
KDUMP_SIGNATURES = (b"KDUMP   ", b"DISKDUMP")
ARCH_ENV = "LUSTRE_CRASH_ARCH"

# ELF e_machine to drgn.Architecture member name.
ELF_MACHINES = {
    62: "X86_64",
    183: "AARCH64",
    21: "PPC64",
    22: "S390X",
    243: "RISCV64",
}

# Names accepted for an override, to drgn.Architecture member name.
ARCH_NAMES = {
    "x86_64": "X86_64",
    "amd64": "X86_64",
    "aarch64": "AARCH64",
    "arm64": "AARCH64",
    "ppc64le": "PPC64",
    "ppc64": "PPC64",
    "s390x": "S390X",
    "riscv64": "RISCV64",
}


class VmcoreOpenError(RuntimeError):
    pass


def is_kdump(vmcore):
    """Whether *vmcore* is a kdump-format file, flattened or not."""
    with open(vmcore, "rb") as f:
        head = f.read(FLAT_HEADER_SIZE)
        if not head.startswith(FLAT_SIGNATURE):
            return head[:8] in KDUMP_SIGNATURES
        # makedumpfile's flattened form: records of (offset, size,
        # data); the record at offset 0 holds the real header.
        while True:
            rec = f.read(16)
            if len(rec) < 16:
                return False
            off, size = struct.unpack(">qq", rec)
            if off < 0:
                return False
            if off == 0:
                return f.read(8) in KDUMP_SIGNATURES
            f.seek(size, os.SEEK_CUR)


def vmlinux_arch(vmlinux):
    """(arch, little_endian) from the ELF header of *vmlinux*; arch is
    a drgn.Architecture member name."""
    with open(vmlinux, "rb") as f:
        ident = f.read(20)
    if len(ident) < 20 or ident[:4] != b"\x7fELF":
        raise VmcoreOpenError(f"{vmlinux} is not an ELF file")
    little = ident[5] == 1
    machine = struct.unpack(("<" if little else ">") + "H", ident[18:20])[0]
    arch = ELF_MACHINES.get(machine)
    if arch is None:
        raise VmcoreOpenError(f"{vmlinux}: unknown ELF machine {machine}; "
                              f"name the architecture with --arch")
    return arch, little


def override_arch(arch):
    """(arch, little_endian) for an override name such as "aarch64"."""
    name = ARCH_NAMES.get(arch.lower())
    if name is None:
        raise VmcoreOpenError(f"unknown architecture {arch!r}; use one of "
                              f"{', '.join(sorted(ARCH_NAMES))}")
    return name, arch.lower() != "ppc64"


def dump_platform(vmcore, vmlinux, arch=None):
    """The drgn.Platform to open *vmcore* with, or None to let drgn
    read it from the dump."""
    import drgn

    arch = arch or os.environ.get(ARCH_ENV) or None
    if arch:
        name, little = override_arch(arch)
    elif is_kdump(vmcore):
        if not vmlinux:
            raise VmcoreOpenError("a kdump-format vmcore needs --vmlinux "
                                  "(or --arch) to name its architecture")
        name, little = vmlinux_arch(vmlinux)
    else:
        return None
    flags = drgn.PlatformFlags.IS_64_BIT
    if little:
        flags |= drgn.PlatformFlags.IS_LITTLE_ENDIAN
    return drgn.Platform(drgn.Architecture[name], flags)


def open_vmcore(vmcore, vmlinux, arch=None):
    """A drgn.Program with *vmcore* set as its core dump."""
    import drgn

    platform = dump_platform(vmcore, vmlinux, arch)
    prog = drgn.Program(platform) if platform else drgn.Program()
    try:
        prog.set_core_dump(vmcore)
    except Exception as e:
        if platform and "vmcoreinfo" in str(e).lower():
            raise VmcoreOpenError(
                f"{e}: a QEMU dump-guest-memory file carries VMCOREINFO "
                "only when the guest ran with '-device vmcoreinfo'; "
                "dump again from such a guest, or use crash") from e
        raise
    return prog
