#!/usr/bin/env python3
"""Read and patch the SPI flash of a Marvell 88SE917x/918x/919x SATA controller
from Linux, through the controller's own SPI master (no programmer, no DOS).

The register protocol was taken from Marvell's DOS flasher mvf_mag.exe
(91xx package 2.2.0.1124), which calls this family "type 5". See README.md.

Needs root and an unlocked kernel (no lockdown): it maps BAR5 through
/sys/bus/pci/devices/<BDF>/resource5.
"""
import argparse
import glob
import mmap
import os
import struct
import sys
import time

VENDOR = 0x1B4B
# Chips for which mvf_mag uses this access path without the 0x06000000
# index flag and without stopping an on-chip CPU (it has a list of exactly
# these IDs). Older 91xx chips (9120/9123/9128/...) need more than this
# tool does; it refuses them.
DEVICES = {0x9171, 0x9172, 0x9181, 0x9182, 0x9179, 0x917A, 0x9189, 0x918A,
           0x9191, 0x9192, 0x91A1, 0x91A2}

# Index/data window into the controller's internal registers.
IDX, DATA = 0xA8, 0xAC
# SPI master registers (internal index space).
SPI_CTRL, SPI_ADDR, SPI_DATA = 0x0, 0x4, 0x8
SPI_BUSY = 0x10

# Command word written to SPI_CTRL:
#   opcode << 16 | 0x1000 (address phase) | 0x2000 (read data) | len << 8 | 0x30 (go)
def spi_cmd(opcode, addr=False, read=False, length=0):
    return (opcode << 16) | (0x1000 if addr else 0) | (0x2000 if read else 0) | (length << 8) | 0x30

OP_WREN, OP_RDSR, OP_READ, OP_PROG, OP_SE4K, OP_RDID = 0x06, 0x05, 0x03, 0x02, 0x20, 0x9F

AUTOLOAD_SIG = 0xA5A5A5A5
SECTOR = 0x1000

# Internal addresses seen in autoload tables. 0xd0015000 is where BAR5 sits
# in the controller's internal address map.
BAR5_INTERNAL = 0xD0015000
NAMES = {
    0xD00150A0: "global VS index (BAR5+0xa0)",
    0xD00150A4: "global VS data  (BAR5+0xa4)",
    0xD0015178: "port0 PHY index (BAR5+0x178)",
    0xD001517C: "port0 PHY data  (BAR5+0x17c)",
    0xD00151F8: "port1 PHY index (BAR5+0x1f8)",
    0xD00151FC: "port1 PHY data  (BAR5+0x1fc)",
    0xD001512C: "port0 SControl  (BAR5+0x12c)",
    0xD00151AC: "port1 SControl  (BAR5+0x1ac)",
}


def find_device(bdf):
    if bdf:
        cands = [os.path.join("/sys/bus/pci/devices", bdf)]
    else:
        cands = sorted(glob.glob("/sys/bus/pci/devices/*"))
    found = []
    for path in cands:
        try:
            ven = int(open(os.path.join(path, "vendor")).read(), 16)
            dev = int(open(os.path.join(path, "device")).read(), 16)
        except OSError:
            continue
        if ven == VENDOR and dev in DEVICES:
            found.append((path, dev))
        elif bdf:
            sys.exit("%s is %04x:%04x, not a supported Marvell controller" % (bdf, ven, dev))
    if not found:
        sys.exit("no supported Marvell controller found (ids: %s)" % " ".join("%04x" % d for d in sorted(DEVICES)))
    if len(found) > 1:
        sys.exit("several controllers found, pick one with -d: " + " ".join(os.path.basename(p) for p, _ in found))
    return found[0]


class Flash:
    def __init__(self, devpath):
        fd = os.open(os.path.join(devpath, "resource5"), os.O_RDWR | os.O_SYNC)
        self.m = mmap.mmap(fd, 0x200, mmap.MAP_SHARED, mmap.PROT_READ | mmap.PROT_WRITE)
        self.saved_idx = self._r32(IDX)

    def close(self):
        self._w32(IDX, self.saved_idx)

    def _r32(self, off):
        return struct.unpack_from("<I", self.m, off)[0]

    def _w32(self, off, val):
        struct.pack_into("<I", self.m, off, val)

    def ir(self, reg):
        self._w32(IDX, reg)
        return self._r32(DATA)

    def iw(self, reg, val):
        self._w32(IDX, reg)
        self._w32(DATA, val)

    def cmd(self, word):
        self.iw(SPI_CTRL, word)
        t = time.time()
        while self.ir(SPI_CTRL) & SPI_BUSY:
            if time.time() - t > 2:
                raise TimeoutError("SPI master busy (ctrl=%08x)" % self.ir(SPI_CTRL))
        return self.ir(SPI_DATA)

    def rdid(self):
        v = self.cmd(spi_cmd(OP_RDID, read=True, length=3)) & 0xFFFFFF
        return bytes([v & 0xFF, (v >> 8) & 0xFF, (v >> 16) & 0xFF])

    def rdsr(self):
        return self.cmd(spi_cmd(OP_RDSR, read=True, length=1)) & 0xFF

    def size(self):
        mfr, typ, cap = self.rdid()
        if mfr in (0x00, 0xFF) or not 0x10 <= cap <= 0x18:
            raise RuntimeError("no usable SPI flash (JEDEC id %s)" % self.rdid().hex())
        return 1 << cap

    def read(self, length, start=0):
        out = bytearray()
        for a in range(start, start + length, 4):
            self.iw(SPI_ADDR, a)
            out += struct.pack("<I", self.cmd(spi_cmd(OP_READ, addr=True, read=True, length=4)))
        return bytes(out[:length])

    def _wip_wait(self, timeout):
        t = time.time()
        while self.rdsr() & 1:
            if time.time() - t > timeout:
                raise TimeoutError("flash stays busy")

    def _wren(self):
        self.cmd(spi_cmd(OP_WREN))
        sr = self.rdsr()
        if not sr & 2:
            raise RuntimeError("write enable did not latch (SR=%02x)" % sr)

    def erase_sector(self, addr):
        self._wip_wait(1)
        self._wren()
        self.iw(SPI_ADDR, addr)
        self.cmd(spi_cmd(OP_SE4K, addr=True))
        self._wip_wait(5)

    def program_byte(self, addr, val):
        # mvf_mag programs one byte per command on this chip family.
        self._wip_wait(1)
        self._wren()
        self.iw(SPI_DATA, val)
        self.iw(SPI_ADDR, addr)
        self.cmd(spi_cmd(OP_PROG, addr=True, length=1))
        self._wip_wait(1)

    def write_sector0(self, img):
        self.erase_sector(0)
        for a, b in enumerate(img):
            if b != 0xFF:
                self.program_byte(a, b)
        return self.read(SECTOR) == img


def parse_autoload(blob):
    """Return [(offset, addr, value)] and the offset of the terminator."""
    if struct.unpack_from("<I", blob, 0)[0] != AUTOLOAD_SIG:
        raise ValueError("no autoload signature (a5a5a5a5) at offset 0")
    entries, off = [], 4
    while off + 8 <= len(blob):
        addr, val = struct.unpack_from("<II", blob, off)
        if addr == 0xFFFFFFFF:
            return entries, off
        entries.append((off, addr, val))
        off += 8
    raise ValueError("autoload has no terminator")


def show_autoload(blob):
    entries, end = parse_autoload(blob)
    print("autoload: %d writes, terminator at 0x%x, tag after it: %08x"
          % (len(entries), end, struct.unpack_from("<I", blob, end + 4)[0]))
    for off, addr, val in entries:
        note = NAMES.get(addr, "")
        if addr in (0xD001512C, 0xD00151AC):
            note += "  SPD=%d DET=%d" % ((val >> 4) & 0xF, val & 0xF)
        print("  %03x: %08x <- %08x  %s" % (off, addr, val, note))


def gen3_patch(blob):
    """Lift LaCie-style Gen2 caps: global VS reg 0x0c 0x..0202 -> 0x..0303,
    and SControl writes with SPD=2 -> SPD=3. Returns (new blob, changes)."""
    out = bytearray(blob)
    entries, _ = parse_autoload(blob)
    changes, last_index = [], None
    for off, addr, val in entries:
        new = val
        if addr == 0xD00150A0:
            last_index = val
        elif addr == 0xD00150A4 and last_index == 0x0C and val & 0xFFFF == 0x0202:
            new = (val & ~0xFFFF) | 0x0303
        elif addr in (0xD001512C, 0xD00151AC) and (val >> 4) & 0xF == 2:
            new = (val & ~0xF0) | 0x30
        if new != val:
            struct.pack_into("<I", out, off + 4, new)
            changes.append((off + 4, addr, val, new))
    return bytes(out), changes


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("-d", "--device", help="PCI address, e.g. 0000:21:00.0 (default: the only supported one)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("info", help="flash id, status, autoload table")
    p = sub.add_parser("dump", help="read the whole flash to a file")
    p.add_argument("file")
    p = sub.add_parser("autoload", help="decode the autoload table of a dump file")
    p.add_argument("file")
    p = sub.add_parser("write", help="write a 4 KiB autoload sector (sector 0) and verify")
    p.add_argument("image")
    p.add_argument("--yes", action="store_true", help="really write")
    p = sub.add_parser("patch-gen3", help="patch the live autoload to allow 6 Gb/s")
    p.add_argument("--backup", required=True, help="where to save the current flash first (must not exist)")
    p.add_argument("--yes", action="store_true", help="really write")
    a = ap.parse_args()

    if a.cmd == "autoload":
        show_autoload(open(a.file, "rb").read())
        return

    path, dev = find_device(a.device)
    f = Flash(path)
    try:
        jid = f.rdid()
        print("%s: 88SE%04x, flash JEDEC id %s, %d KiB, SR=%02x"
              % (os.path.basename(path), dev, jid.hex(), f.size() >> 10, f.rdsr()))
        if a.cmd == "info":
            show_autoload(f.read(SECTOR))
        elif a.cmd == "dump":
            data = f.read(f.size())
            if f.read(f.size()) != data:
                sys.exit("two reads differ, not writing %s" % a.file)
            open(a.file, "wb").write(data)
            print("wrote %s (%d bytes, read twice, identical)" % (a.file, len(data)))
        elif a.cmd in ("write", "patch-gen3"):
            current = f.read(SECTOR)
            if a.cmd == "write":
                img = open(a.image, "rb").read()[:SECTOR]
                img += b"\xff" * (SECTOR - len(img))
                parse_autoload(img)
            else:
                if os.path.exists(a.backup):
                    sys.exit("%s exists, not overwriting a backup" % a.backup)
                full = f.read(f.size())
                open(a.backup, "wb").write(full)
                print("backup: %s" % a.backup)
                img, changes = gen3_patch(current)
                if not changes:
                    print("nothing to patch: no Gen2 caps in the autoload")
                    return
                for off, addr, old, new in changes:
                    print("  %03x: %08x: %08x -> %08x  %s" % (off, addr, old, new, NAMES.get(addr, "")))
            if img == current:
                print("flash already holds this image")
                return
            if not a.yes:
                print("dry run: add --yes to write sector 0")
                return
            if f.write_sector0(img):
                print("written and verified; power-cycle the controller (its autoload runs at power-on)")
            else:
                ok = f.write_sector0(current)
                sys.exit("VERIFY FAILED; restored the previous sector 0: %s" % ("ok" if ok else "FAILED, use a programmer"))
    finally:
        f.close()


if __name__ == "__main__":
    main()
