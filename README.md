# marvell-91xx-spi

Read, decode and patch the SPI flash of a Marvell 88SE9182 (and its
917x/918x/919x siblings) from Linux, through the controller's own SPI
master. No programmer, no DOS boot.

I wrote it to lift the 3 Gb/s cap of a first-generation LaCie Little Big
Disk Thunderbolt. The box has a Marvell 88SE9182, a SATA 6 Gb/s part, but
LaCie's power-on configuration pins both ports to Gen2. Patching six bytes of
that configuration gets 6 Gb/s:

| Fanxiang S101 1TB in the box | before (3 Gb/s) | after (6 Gb/s) |
|---|---|---|
| sequential read, 1 MiB | 264 MB/s | 505 MB/s |
| sequential write, 30 GiB | 209 MB/s | 327 MB/s |
| random read 4K QD32 | 21.5k IOPS | 25.6k IOPS |
| random write 4K QD32 | 18.5k IOPS | 21.5k IOPS |

Measured with fio on the raw disk, Linux 7.0 (Proxmox), Mac Pro 6,1 over
Thunderbolt 2 (the box itself is Thunderbolt 1). `UDMA_CRC_Error_Count`
stayed 0. One box and one SSD model tested; port 0 was patched too but has
no drive in it yet.

## Usage

Root, and a kernel without lockdown (the tool maps BAR5 through
`/sys/bus/pci/devices/<BDF>/resource5`). The AHCI driver can stay bound.

```
./mv91xx-spi.py info                      # flash id, status, decoded autoload
./mv91xx-spi.py dump flash.bin            # whole flash, read twice and compared
./mv91xx-spi.py autoload flash.bin        # decode a dump offline
./mv91xx-spi.py patch-gen3 --backup orig.bin          # show what would change
./mv91xx-spi.py patch-gen3 --backup orig.bin --yes    # write it
./mv91xx-spi.py write orig.bin --yes      # put sector 0 of a dump back
```

`-d 0000:21:00.0` picks a controller when there is more than one.

The autoload runs at power-on only. After writing, power the controller off
and on (for the LaCie: pull its power and Thunderbolt cable). Changing the
same registers at runtime and doing a COMRESET does not raise the link
speed; I tried.

Writes touch sector 0 (4 KiB) only. The tool erases it, programs it byte by
byte, reads it back, and writes the previous contents again if the readback
differs. If the controller still enumerates after a bad write, `write` can
put a backup back. If it does not, you need a programmer and the backup.

## How it works

Everything below comes from disassembling Marvell's DOS flasher
`mvf_mag.exe` from the 91xx firmware package 2.2.0.1124 (attached to the
[Win-Raid thread on 91xx firmware](https://winraid.level1techs.com/t/discussion-firmware-update-of-the-marvell-91xx-sata-controller/30492)).
The flasher is not included here.

### Register access

The flasher keeps a table of device IDs and an access type for each. All
917x/918x/919x/91a1/91a2 IDs are type 5. For type 5, internal registers are
reached through an index/data pair in BAR5:

| BAR5 offset | |
|---|---|
| 0xa8 | index: internal register number |
| 0xac | data |

For 9171/9172/9181/9182/9179/917a/9189/918a/9191/9192/91a1/91a2 the index is
the plain register number. Older chips (9120/9123/9128...) OR it with
0x06000000 and need the on-chip CPU stopped first ("Turn off CPU access");
this tool does not handle them.

The SPI master sits at internal registers 0x0 to 0x8:

| reg | |
|---|---|
| 0x0 | control; write a command word to start, bit 4 (0x10) = busy |
| 0x4 | flash address |
| 0x8 | data, up to 4 bytes, little endian |

Command word:

```
opcode << 16 | 0x1000 (address phase) | 0x2000 (read data) | nbytes << 8 | 0x30
```

| operation | sequence |
|---|---|
| RDID | ctrl = 0x009f2330, data = reg 0x8 & 0xffffff |
| RDSR | ctrl = 0x00052130, status = reg 0x8 & 0xff |
| READ 4 bytes | reg 0x4 = addr, ctrl = 0x00033430, data = reg 0x8 |
| WREN | ctrl = 0x00060030 |
| sector erase 4K | WREN, reg 0x4 = addr, ctrl = 0x00201030, poll RDSR bit 0 |
| program 1 byte | WREN, reg 0x8 = byte, reg 0x4 = addr, ctrl = 0x00021130, poll RDSR bit 0 |

Wait for bit 4 of reg 0x0 to clear after each command. The flasher reads
the opcodes from `spi_info.txt`; these are the standard ones it ships.

The expansion ROM BAR is no help on this board: it reads all 0xff because
the flash holds no option ROM.

### Autoload

The controller reads a table of register writes from flash offset 0 at
power-on:

```
a5a5a5a5                    signature
<addr> <value>              repeated, 32-bit little endian each
ffffffff                    terminator
<tag>                       LaCie: 12345601, Marvell's own image: 0200060c
```

There is no checksum. Addresses are in the controller's internal map, where
BAR5 starts at 0xd0015000. The LaCie table (`dumps/`, 324 bytes used, rest
of the 512 KiB flash is 0xff) does this:

| writes | meaning |
|---|---|
| d0030030 = 0001ffff | unknown, not reachable from BAR5 |
| d0015178/7c, d00151f8/fc | PHY registers of port 0 / port 1 through the port vendor-specific index/data pair (BAR5+0x178/0x17c, +0x1f8/0x1fc): 0x8d=c962, 0x91=0e75, 0xa2=0046, 0xed=2400, 0xdb=0, 0xa9=5556, 0xd6=0 then 0200 |
| d00150a0/a4: reg 0x0c = 00040202 | global vendor-specific register; its low bytes are the default SPD field of each port's SControl |
| d001512c, d00151ac = 21 then 20 | COMRESET on port 0 and port 1 with SPD=2 (Gen2 limit) |

Marvell's reference image only sets PHY 0x8d and 0x91, so the other PHY
writes are LaCie's. Zeroing each of them at runtime did not change the link
speed, and neither did the patch below until a power cycle.

`patch-gen3` changes reg 0x0c from 0x....0202 to 0x....0303 and the
SControl writes from SPD=2 to SPD=3, and leaves everything else alone. On
the LaCie that is 5 words, 6 bytes; `dumps/*-gen3.bin` is the result.

### Seen at runtime

- PHY index space per port: 0x00-0x0f mirror SStatus/SControl and link
  state, 0x80-0xff are the PHY registers, 0x200+ aliases 0x00+.
- PHY 0xf5 changes constantly; it is not the negotiated speed.

## Files

- `mv91xx-spi.py` - the tool, Python 3, no dependencies
- `dumps/lacie-little-big-disk-tb-sector0-original.bin` - sector 0 as LaCie
  shipped it (Winbond W25X40, JEDEC ef3013)
- `dumps/lacie-little-big-disk-tb-sector0-gen3.bin` - after `patch-gen3`

## License

MIT, for the tool and this text. The dumps are LaCie's configuration data,
included for reference.
