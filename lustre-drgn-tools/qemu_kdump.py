"""Make QEMU dump-guest-memory kdump files readable by drgn.

QEMU's kdump formats (kdump-zlib, kdump-raw-zlib and the lzo and
snappy ones) leave the header's utsname blank apart from machine,
which it sets to "Unknown".  libkdumpfile takes the architecture from
that utsname, so drgn fails to open the file with
"kdump_get_string_attr(KDUMP_ATTR_ARCH_NAME): Key has no value";
crash, built for one architecture, does not care.

prepare_vmcore() spots such a file and writes a copy whose utsname
names Linux, the release from VMCOREINFO and the architecture of the
vmlinux.  A flattened file (what kdump-zlib writes) is reassembled
on the way, which also spares libkdumpfile its slow flattened path.
Any other file is returned unchanged.  The copy goes to
$LUSTRE_CRASH_CACHE (default ~/.cache/lustre-crash) and is reused
while the original keeps its size and mtime.
"""

import os
import struct
import sys

FLAT_SIGNATURE = b"makedumpfile\0"
FLAT_HEADER_SIZE = 4096
KDUMP_SIGNATURES = (b"KDUMP   ", b"DISKDUMP")
UTS_OFFSET = 12
UTS_LEN = 65
# disk_dump_header_64: utsname, 6 bytes of padding, a 16 byte timestamp,
# status, then block_size.
BLOCK_SIZE_OFFSET = UTS_OFFSET + 6 * UTS_LEN + 6 + 16 + 4
# kdump_sub_header_64: offset_vmcoreinfo and size_vmcoreinfo.
SUB_VMCOREINFO_OFFSET = 32

# ELF e_machine to the utsname machine libkdumpfile recognises.
ELF_MACHINES = {
    62: "x86_64",
    183: "aarch64",
    21: "ppc64",
    22: "s390x",
    243: "riscv64",
}


class QemuKdumpError(RuntimeError):
    pass


def _flat_records(f):
    """Yield (offset, size) of each record of a flattened file, with f
    positioned at the record's data."""
    f.seek(FLAT_HEADER_SIZE)
    while True:
        hdr = f.read(16)
        if len(hdr) < 16:
            raise QemuKdumpError("flattened dump ends without its end marker")
        off, size = struct.unpack(">qq", hdr)
        if off < 0:
            return
        pos = f.tell()
        yield off, size
        f.seek(pos + size)


def _read_header(path):
    """Return (flattened, first bytes of the reassembled file)."""
    with open(path, "rb") as f:
        head = f.read(FLAT_HEADER_SIZE)
        if not head.startswith(FLAT_SIGNATURE):
            return False, head
        for off, size in _flat_records(f):
            if off == 0:
                return True, f.read(min(size, FLAT_HEADER_SIZE))
    return True, b""


def _is_qemu_kdump(head):
    if head[:8] not in KDUMP_SIGNATURES:
        return False
    sysname = head[UTS_OFFSET:UTS_OFFSET + UTS_LEN].split(b"\0")[0]
    return sysname != b"Linux"


def _vmlinux_arch(vmlinux):
    with open(vmlinux, "rb") as f:
        ident = f.read(20)
    if ident[:4] != b"\x7fELF":
        raise QemuKdumpError(f"{vmlinux} is not an ELF file")
    if ident[4] != 2:
        raise QemuKdumpError(f"{vmlinux} is not 64-bit; only 64-bit "
                             "QEMU kdump files are handled")
    endian = "<" if ident[5] == 1 else ">"
    machine = struct.unpack(endian + "H", ident[18:20])[0]
    name = ELF_MACHINES.get(machine)
    if not name:
        raise QemuKdumpError(f"{vmlinux}: unknown ELF machine {machine}")
    if name == "ppc64" and endian == "<":
        name = "ppc64le"
    return name, endian


def _cache_path(vmcore):
    st = os.stat(vmcore)
    cache = os.environ.get("LUSTRE_CRASH_CACHE") or os.path.join(
        os.path.expanduser("~"), ".cache", "lustre-crash")
    os.makedirs(cache, exist_ok=True)
    name = "%s.%d.%d.kdump" % (os.path.basename(vmcore), st.st_size,
                               st.st_mtime_ns)
    return os.path.join(cache, name)


def _copy(vmcore, dst, flattened):
    with open(vmcore, "rb") as src, open(dst, "wb") as out:
        if not flattened:
            while chunk := src.read(1 << 20):
                out.write(chunk)
            return
        for off, size in _flat_records(src):
            out.seek(off)
            while size:
                chunk = src.read(min(size, 1 << 20))
                if not chunk:
                    raise QemuKdumpError("flattened dump is truncated")
                out.write(chunk)
                size -= len(chunk)


def _fix_utsname(path, machine, endian):
    with open(path, "r+b") as f:
        f.seek(BLOCK_SIZE_OFFSET)
        block_size = struct.unpack(endian + "i", f.read(4))[0]
        f.seek(block_size + SUB_VMCOREINFO_OFFSET)
        vi_off, vi_size = struct.unpack(endian + "QQ", f.read(16))
        if not vi_off or not vi_size:
            raise QemuKdumpError(
                "this QEMU dump carries no VMCOREINFO, so drgn cannot "
                "read it: start the guest with '-device vmcoreinfo' "
                "and dump again, or use crash")
        f.seek(vi_off)
        release = "unknown"
        for line in f.read(vi_size).decode("ascii", "replace").splitlines():
            if line.startswith("OSRELEASE="):
                release = line.split("=", 1)[1]
        for i, value in ((0, "Linux"), (2, release), (3, "#1"),
                         (4, machine)):
            f.seek(UTS_OFFSET + i * UTS_LEN)
            f.write(value.encode()[:UTS_LEN - 1].ljust(UTS_LEN, b"\0"))


def prepare_vmcore(vmcore, vmlinux):
    """Return a path drgn can open for *vmcore*: the file itself, or a
    fixed copy of a QEMU kdump file."""
    flattened, head = _read_header(vmcore)
    if not _is_qemu_kdump(head):
        return vmcore
    if not vmlinux:
        raise QemuKdumpError("a QEMU kdump file needs --vmlinux to name "
                             "its architecture")
    machine, endian = _vmlinux_arch(vmlinux)
    dst = _cache_path(vmcore)
    if os.path.exists(dst):
        return dst
    tmp = dst + ".tmp%d" % os.getpid()
    try:
        _copy(vmcore, tmp, flattened)
        _fix_utsname(tmp, machine, endian)
        os.replace(tmp, dst)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    print(f"QEMU kdump file without an architecture; drgn reads the "
          f"fixed copy {dst}", file=sys.stderr)
    return dst
