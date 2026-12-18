#!/usr/bin/env python3
"""Read-only 1-sector FAT16 MBR/VBR/RootDir inspector for FNIRSI DPOS350P (0483:5720).

Writes NOTHING to the oscilloscope. Useful when diagnosing EXE1 recovery mode or
verifying partition geometry before running tools/flash_dpos_iso.py.
"""
import argparse
import pathlib
import struct
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from flash_dpos_iso import UsbMsc1Sector  # noqa: E402


def main():
    ap = argparse.ArgumentParser(description="Read-only FAT16 geometry & root directory inspector for FNIRSI DPOS350P")
    ap.add_argument("--reset", action="store_true", help="Send USB BOMSR reset before handshake (avoid on EXE2)")
    args = ap.parse_args()

    dev = UsbMsc1Sector(do_reset=args.reset)
    try:
        mbr = dev.read_sector(0)
        print("=== MBR (LBA 0) ===")
        print(f"  head: {mbr[:32].hex()}  tail: {mbr[-4:].hex()}")
        part_lba = 0
        for i in range(4):
            off = 446 + i * 16
            boot, _, _, _, ptype, _, _, _, lba_start, nsec = struct.unpack_from("<BBBBBBBBII", mbr, off)
            if ptype:
                print(f"  P{i + 1}: boot={boot:#x} type={ptype:#04x} start={lba_start} sectors={nsec}")
                if i == 0:
                    part_lba = lba_start

        vbr = mbr if part_lba == 0 else dev.read_sector(part_lba)
        print(f"=== VBR (LBA {part_lba}) ===")
        print(f"  head: {vbr[:48].hex()}  tail: {vbr[-4:].hex()}")
        oem = vbr[3:11]
        bps, spc, rsvd, nfats, root_ent, tot16, media, spf = struct.unpack_from("<HBHBHHBH", vbr, 11)
        tot32 = struct.unpack_from("<I", vbr, 32)[0]
        vol_id = struct.unpack_from("<I", vbr, 39)[0]
        label = vbr[43:54]
        fs_type = vbr[54:62]
        print(f"  OEM={oem!r} bps={bps} spc={spc} rsvd={rsvd} nfats={nfats} root_ent={root_ent}")
        print(f"  tot16={tot16} tot32={tot32} media={media:#x} spf={spf} vol_id={vol_id:#010x}")
        print(f"  label={label!r} fs_type={fs_type!r}")

        if bps != 512 or spf == 0:
            print("  [!] Invalid FAT16 VBR (bps != 512 or spf == 0).")
            print("      If all sectors show 01060206..., set quirks=0483:5720:i and power-cycle the scope.")
            print("      If all sectors show 0000...55aa, exit & re-enter USB connect and omit --reset.")
            return

        fat_lba = part_lba + rsvd
        root_lba = fat_lba + nfats * spf
        root_secs = (root_ent * 32 + 511) // 512
        data_lba = root_lba + root_secs
        print(f"  => FAT_LBA={fat_lba} ROOT_LBA={root_lba} ({root_secs} secs) DATA_LBA={data_lba}")

        print("=== Root Directory Entries ===")
        found = 0
        for s in range(root_secs):
            sec = dev.read_sector(root_lba + s)
            for idx in range(16):
                ent = sec[idx * 32 : (idx + 1) * 32]
                if ent[0] == 0x00:
                    if found == 0:
                        print("  (empty root directory)")
                    return
                if ent[0] == 0xE5 or ent[11] == 0x0F:
                    continue
                name = ent[:8].rstrip(b" ").decode("ascii", errors="replace")
                ext = ent[8:11].rstrip(b" ").decode("ascii", errors="replace")
                full = f"{name}.{ext}" if ext else name
                clust = struct.unpack_from("<H", ent, 26)[0]
                size = struct.unpack_from("<I", ent, 28)[0]
                print(f"  [{s * 16 + idx:3d}] {full:16s} attr={ent[11]:#04x} cluster={clust} size={size}")
                found += 1
        if found == 0:
            print("  (empty root directory)")
    finally:
        dev.close()


if __name__ == "__main__":
    main()
