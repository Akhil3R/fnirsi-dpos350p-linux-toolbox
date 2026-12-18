#!/usr/bin/env python3
"""Safe 1-sector USB Bulk-Only FAT16 flasher & recovery tool for FNIRSI DPOS350P (0483:5720).

Bypasses Linux's kernel `usb-storage` multi-sector readahead (which wedges the DPOS350P's
EXE1 stock recovery updater) by sending strictly 1-sector (512-byte) SCSI READ(10)/WRITE(10)
transfers over libusb-1.0, verifying every written sector by read-back SHA-256 BEFORE
committing FAT and Root Directory entries.

Also avoids sending USB BOMSR (0x21, 0xFF) by default, which otherwise wedges EXE2's
normal USB connect mode onto repeating LBA 0.

Usage:
  # 1. With scope unplugged, disable Linux usb-storage for 0483:5720:
  echo "0483:5720:i" | sudo tee /sys/module/usb_storage/parameters/quirks

  # 2. Plug scope in (either System -> USB connect, OR stuck on EXE1 "USB" screen):
  sudo python3 tools/flash_dpos_iso.py --list
  sudo python3 tools/flash_dpos_iso.py --iso /path/to/DPOS350P-FNIRSI-2025619.iso
  sudo python3 tools/flash_dpos_iso.py --bin /path/to/DPOSPC.BIN

  # 3. Unplug USB, power-cycle the scope, and re-enable normal Linux USB storage:
  echo "" | sudo tee /sys/module/usb_storage/parameters/quirks
"""
import argparse
import ctypes
import hashlib
import pathlib
import re
import struct
import sys
import time

VID, PID, EP_OUT, EP_IN = 0x0483, 0x5720, 0x01, 0x81
EXPECTED_ISO_SIZE = 948310


def verify_fnirsi_iso(data: bytes):
    """Validate DPOS350P .iso container magic, eGON blocks, and 9-word FNIRSI footer checksum."""
    if len(data) != EXPECTED_ISO_SIZE:
        raise ValueError(f"Unexpected ISO size {len(data)} (expected {EXPECTED_ISO_SIZE} bytes)")
    if data[0:8] != b"DPOS350P":
        raise ValueError(f"Missing DPOS350P header magic (got {data[0:8]!r})")
    if data[0x1004:0x100C] != b"eGON.BMP":
        raise ValueError(f"Missing eGON.BMP block magic at 0x1004 (got {data[0x1004:0x100C]!r})")
    if data[0x51004:0x5100C] != b"eGON.EXE":
        raise ValueError(f"Missing eGON.EXE block magic at 0x51004 (got {data[0x51004:0x5100C]!r})")
    payload = data[0x1000:-36]
    cd = [sum(payload) & 0xFFFFFFFF]
    for bit in range(8):
        mask = 0x80 >> bit
        cd.append(sum(i for i, b in enumerate(payload) if b & mask) & 0xFFFFFFFF)
    stored = list(struct.unpack(">9I", data[-36:]))
    if cd != stored:
        raise ValueError("Internal 9-word FNIRSI ISO checksum footer mismatch! Refusing to write corrupt ISO.")


def make_short_name(filename: str, existing_sfn: set[bytes]) -> bytes:
    """Generate a valid FAT 8.3 uppercase short filename (with ~N numeric tail if needed)."""
    p = pathlib.PurePosixPath(filename)
    stem = re.sub(r"[^A-Z0-9_]", "", p.stem.upper())
    ext = re.sub(r"[^A-Z0-9_]", "", p.suffix.lstrip(".").upper())[:3]
    if len(p.stem) <= 8 and p.stem.upper() == stem and len(p.suffix.lstrip(".")) <= 3 and filename.upper() == (f"{stem}.{ext}" if ext else stem):
        cand = stem.ljust(8).encode("ascii") + ext.ljust(3).encode("ascii")
        if cand not in existing_sfn:
            return cand
    for n in range(1, 100):
        tail = f"~{n}"
        base = (stem or "FILE")[: 8 - len(tail)] + tail
        cand = base.ljust(8).encode("ascii") + ext.ljust(3).encode("ascii")
        if cand not in existing_sfn:
            return cand
    raise RuntimeError("Could not allocate unique 8.3 short filename")


def lfn_checksum(short11: bytes) -> int:
    s = 0
    for b in short11:
        s = (((s & 1) << 7) | (s >> 1)) + b
        s &= 0xFF
    return s


def build_dir_entries(long_name: str, short11: bytes, start_cluster: int, file_size: int) -> list[bytes]:
    entries = []
    sfn_text = short11[:8].rstrip(b" ").decode("ascii")
    sfn_ext = short11[8:11].rstrip(b" ").decode("ascii")
    sfn_full = f"{sfn_text}.{sfn_ext}" if sfn_ext else sfn_text
    if long_name != sfn_full:
        chk = lfn_checksum(short11)
        chars = [ord(c) for c in long_name] + [0x0000]
        while len(chars) % 13 != 0:
            chars.append(0xFFFF)
        n_lfn = len(chars) // 13
        for seq in range(n_lfn, 0, -1):
            chunk = chars[(seq - 1) * 13 : seq * 13]
            order = seq | (0x40 if seq == n_lfn else 0x00)
            ent = struct.pack(
                "<B10sBBB12sH4s",
                order,
                struct.pack("<5H", *chunk[0:5]),
                0x0F, 0x00, chk,
                struct.pack("<6H", *chunk[5:11]),
                0x0000,
                struct.pack("<2H", *chunk[11:13]),
            )
            entries.append(ent)

    lt = time.localtime()
    y = max(1980, lt.tm_year)
    fat_time = (lt.tm_hour << 11) | (lt.tm_min << 5) | (lt.tm_sec // 2)
    fat_date = ((y - 1980) << 9) | (lt.tm_mon << 5) | lt.tm_mday
    sfn = struct.pack(
        "<11sBBBHHHHHHHI",
        short11, 0x20, 0x00, 0x00,
        fat_time, fat_date, fat_date, 0x0000,
        fat_time, fat_date, start_cluster, file_size,
    )
    entries.append(sfn)
    return entries


class UsbMsc1Sector:
    def __init__(self, do_reset: bool = False):
        self.lib = ctypes.CDLL("libusb-1.0.so.0")
        self.lib.libusb_init.argtypes = [ctypes.POINTER(ctypes.c_void_p)]
        self.lib.libusb_open_device_with_vid_pid.argtypes = [ctypes.c_void_p, ctypes.c_uint16, ctypes.c_uint16]
        self.lib.libusb_open_device_with_vid_pid.restype = ctypes.c_void_p
        self.lib.libusb_close.argtypes = [ctypes.c_void_p]
        self.lib.libusb_exit.argtypes = [ctypes.c_void_p]
        self.lib.libusb_kernel_driver_active.argtypes = [ctypes.c_void_p, ctypes.c_int]
        self.lib.libusb_detach_kernel_driver.argtypes = [ctypes.c_void_p, ctypes.c_int]
        self.lib.libusb_claim_interface.argtypes = [ctypes.c_void_p, ctypes.c_int]
        self.lib.libusb_release_interface.argtypes = [ctypes.c_void_p, ctypes.c_int]
        self.lib.libusb_clear_halt.argtypes = [ctypes.c_void_p, ctypes.c_uint8]
        self.lib.libusb_control_transfer.argtypes = [
            ctypes.c_void_p, ctypes.c_uint8, ctypes.c_uint8,
            ctypes.c_uint16, ctypes.c_uint16, ctypes.c_void_p, ctypes.c_uint16, ctypes.c_uint,
        ]
        self.lib.libusb_bulk_transfer.argtypes = [
            ctypes.c_void_p, ctypes.c_uint8, ctypes.c_void_p, ctypes.c_int,
            ctypes.POINTER(ctypes.c_int), ctypes.c_uint,
        ]
        self.ctx = ctypes.c_void_p()
        assert self.lib.libusb_init(ctypes.byref(self.ctx)) == 0
        self.dev = self.lib.libusb_open_device_with_vid_pid(self.ctx, VID, PID)
        if not self.dev:
            self.lib.libusb_exit(self.ctx)
            raise RuntimeError(
                "Could not open USB 0483:5720. Check:\n"
                "  1) Run with sudo\n"
                "  2) Scope is in System -> USB connect (or EXE1 recovery 'USB' screen)\n"
                "  3) Quirk was set BEFORE plugging in: echo '0483:5720:i' | sudo tee /sys/module/usb_storage/parameters/quirks"
            )
        self.tag = 1
        if self.lib.libusb_kernel_driver_active(self.dev, 0) == 1:
            assert self.lib.libusb_detach_kernel_driver(self.dev, 0) == 0
        assert self.lib.libusb_claim_interface(self.dev, 0) == 0
        if do_reset:
            self.lib.libusb_control_transfer(self.dev, 0x21, 0xFF, 0, 0, None, 0, 1000)
            self.lib.libusb_clear_halt(self.dev, EP_IN)
            self.lib.libusb_clear_halt(self.dev, EP_OUT)
        inq = self._scsi_in(bytes([0x12, 0, 0, 0, 36, 0]), 36)
        cap = self._scsi_in(bytes([0x25, 0, 0, 0, 0, 0, 0, 0, 0, 0]), 8)
        last_lba, blk_sz = struct.unpack(">II", cap)
        print(f"USB MSC ready: {inq[8:36].decode('ascii', errors='replace').strip()} ({last_lba + 1} x {blk_sz} B)")

    def close(self):
        self.lib.libusb_release_interface(self.dev, 0)
        self.lib.libusb_close(self.dev)
        self.lib.libusb_exit(self.ctx)

    def _xfer_out(self, data: bytes, timeout=5000):
        xfer = ctypes.c_int(0)
        r = self.lib.libusb_bulk_transfer(
            self.dev, EP_OUT, ctypes.create_string_buffer(data, len(data)), len(data), ctypes.byref(xfer), timeout
        )
        if r != 0 or xfer.value != len(data):
            raise IOError(f"BULK OUT failed: rc={r} sent={xfer.value}/{len(data)}")

    def _xfer_in(self, length: int, timeout=5000) -> bytes:
        buf = ctypes.create_string_buffer(length)
        xfer = ctypes.c_int(0)
        r = self.lib.libusb_bulk_transfer(self.dev, EP_IN, buf, length, ctypes.byref(xfer), timeout)
        if r != 0 or xfer.value != length:
            raise IOError(f"BULK IN failed: rc={r} got={xfer.value}/{length}")
        return buf.raw[:xfer.value]

    def _check_csw(self, tag: int):
        csw = self._xfer_in(13)
        sig, ctag, res, st = struct.unpack("<4sIIB", csw)
        if sig != b"USBS" or ctag != tag or st != 0:
            raise IOError(f"Bad CSW: sig={sig!r} tag={ctag} (exp {tag}) res={res} status={st}")

    def _scsi_in(self, cdb: bytes, length: int) -> bytes:
        t = self.tag; self.tag += 1
        cbw = struct.pack("<4sIIBBB", b"USBC", t, length, 0x80 if length else 0x00, 0, len(cdb)) + cdb.ljust(16, b"\x00")
        self._xfer_out(cbw)
        data = self._xfer_in(length) if length else b""
        self._check_csw(t)
        return data

    def read_sector(self, lba: int) -> bytes:
        return self._scsi_in(struct.pack(">BBIBHB", 0x28, 0, lba, 0, 1, 0), 512)

    def write_sector(self, lba: int, data: bytes):
        assert len(data) == 512
        t = self.tag; self.tag += 1
        cdb = struct.pack(">BBIBHB", 0x2A, 0, lba, 0, 1, 0)
        cbw = struct.pack("<4sIIBBB", b"USBC", t, 512, 0x00, 0, 10) + cdb.ljust(16, b"\x00")
        self._xfer_out(cbw)
        self._xfer_out(data)
        self._check_csw(t)


class Fat16Volume:
    def __init__(self, dev):
        self.dev = dev
        mbr = dev.read_sector(0)
        if mbr[510:512] != b"\x55\xaa":
            raise RuntimeError(
                "Sector 0 missing 0x55AA signature! Unplug USB, set quirks=0483:5720:i, power-cycle scope, then replug."
            )
        if mbr[3:11] in (b"MSDOS5.0", b"mkfs.fat", b"FATFS   ") or mbr[54:57] == b"FAT":
            self.part_lba = 0
            vbr = mbr
        else:
            _, _, _, _, ptype, _, _, _, lba_start, nsec = struct.unpack_from("<BBBBBBBBII", mbr, 446)
            if ptype not in (0x04, 0x06, 0x0E) or lba_start == 0:
                raise RuntimeError(f"Unsupported partition 1: type={ptype:#x} start={lba_start} nsec={nsec}")
            self.part_lba = lba_start
            vbr = dev.read_sector(self.part_lba)
            if vbr[510:512] != b"\x55\xaa":
                raise RuntimeError(f"VBR at LBA {self.part_lba} missing 0x55AA signature!")

        self.bps, self.spc, self.rsvd, self.nfats, self.root_ent, tot16, self.media, self.spf = struct.unpack_from("<HBHBHHBH", vbr, 11)
        tot32 = struct.unpack_from("<I", vbr, 32)[0]
        self.tot_secs = tot16 if tot16 != 0 else tot32
        if self.bps != 512:
            raise RuntimeError(
                f"Unsupported bytes/sector={self.bps} (if 0, EXE2 buffer may be wedged: exit & re-enter USB connect without --reset)."
            )
        assert self.spf > 0, "Not FAT16 (spf==0)"
        self.fat_lba = self.part_lba + self.rsvd
        self.root_lba = self.fat_lba + self.nfats * self.spf
        self.root_secs = (self.root_ent * 32 + 511) // 512
        self.data_lba = self.root_lba + self.root_secs
        data_secs = self.tot_secs - (self.data_lba - self.part_lba)
        self.total_clusters = data_secs // self.spc
        assert 4085 <= self.total_clusters < 65525, f"Not FAT16 cluster count: {self.total_clusters}"

    def read_fat(self) -> list[int]:
        raw = bytearray()
        for s in range(self.spf):
            raw += self.dev.read_sector(self.fat_lba + s)
        return list(struct.unpack(f"<{len(raw)//2}H", raw))

    def read_root_dir(self) -> bytearray:
        raw = bytearray()
        for s in range(self.root_secs):
            raw += self.dev.read_sector(self.root_lba + s)
        return raw

    def list_root(self):
        root = self.read_root_dir()
        files = []
        for i in range(self.root_ent):
            ent = root[i * 32 : (i + 1) * 32]
            if ent[0] == 0x00:
                break
            if ent[0] == 0xE5 or ent[11] == 0x0F:
                continue
            raw11 = bytes(ent[:11])
            name = ent[:8].rstrip(b" ").decode("ascii", errors="replace")
            ext = ent[8:11].rstrip(b" ").decode("ascii", errors="replace")
            full = f"{name}.{ext}" if ext else name
            clust = struct.unpack_from("<H", ent, 26)[0]
            size = struct.unpack_from("<I", ent, 28)[0]
            files.append((i, full, ent[11], clust, size, raw11))
        return files

    def write_file(self, filename: str, data: bytes, is_iso: bool):
        fat = self.read_fat()
        root = self.read_root_dir()
        existing = self.list_root()
        existing_sfn = {row[5] for row in existing}

        for idx, name, attr, clust, sz, _ in existing:
            if is_iso and name.upper().endswith(".ISO"):
                raise RuntimeError(f"Root already contains an ISO ({name})! Remove it before writing another ISO.")
            if not is_iso and name.upper() == filename.upper():
                raise RuntimeError(f"Root already contains {name}! Back up/remove it before replacing.")

        short11 = make_short_name(filename, existing_sfn)
        expected_sha = hashlib.sha256(data).hexdigest()

        cluster_bytes = self.spc * 512
        need_clusters = (len(data) + cluster_bytes - 1) // cluster_bytes
        start_cluster = None
        run_start, run_len = 2, 0
        for c in range(2, self.total_clusters + 2):
            if fat[c] == 0:
                if run_len == 0:
                    run_start = c
                run_len += 1
                if run_len == need_clusters:
                    start_cluster = run_start
                    break
            else:
                run_len = 0
        if start_cluster is None:
            raise RuntimeError(f"Not enough contiguous free space ({need_clusters} clusters needed).")

        dir_ents = build_dir_entries(filename, short11, start_cluster, len(data))
        need_slots = len(dir_ents)
        slot_start = None
        for i in range(self.root_ent - need_slots + 1):
            if all(root[j * 32] in (0x00, 0xE5) for j in range(i, i + need_slots)):
                slot_start = i
                break
        if slot_start is None:
            raise RuntimeError("No free contiguous root directory slots.")

        need_sectors = need_clusters * self.spc
        padded = data.ljust(need_sectors * 512, b"\x00")
        first_data_lba = self.data_lba + (start_cluster - 2) * self.spc
        print(f"Writing {need_sectors} sectors ({len(data)} B) at cluster {start_cluster} (LBA {first_data_lba}..{first_data_lba + need_sectors - 1})...")
        for i in range(need_sectors):
            self.dev.write_sector(first_data_lba + i, padded[i * 512 : (i + 1) * 512])
            if (i + 1) % 256 == 0 or i + 1 == need_sectors:
                print(f"  Written {i + 1}/{need_sectors} sectors...")

        print("Reading back data sectors to verify SHA-256 byte-for-byte...")
        rb = bytearray()
        for i in range(need_sectors):
            rb += self.dev.read_sector(first_data_lba + i)
        rb_hash = hashlib.sha256(rb[: len(data)]).hexdigest()
        if rb_hash != expected_sha:
            raise RuntimeError(f"DATA READBACK MISMATCH: {rb_hash} != {expected_sha} (FAT/Root NOT modified!)")
        print(f"  Data readback SHA-256 MATCHED 100%: {rb_hash}")

        for c in range(start_cluster, start_cluster + need_clusters - 1):
            fat[c] = c + 1
        fat[start_cluster + need_clusters - 1] = 0xFFFF
        fat_bytes = struct.pack(f"<{len(fat)}H", *fat)
        first_fat_sec = (start_cluster * 2) // 512
        last_fat_sec = ((start_cluster + need_clusters - 1) * 2) // 512
        for copy_idx in range(self.nfats):
            base = self.fat_lba + copy_idx * self.spf
            for s in range(first_fat_sec, last_fat_sec + 1):
                sec_data = fat_bytes[s * 512 : (s + 1) * 512]
                self.dev.write_sector(base + s, sec_data)
                if self.dev.read_sector(base + s) != sec_data:
                    raise RuntimeError(f"FAT{copy_idx + 1} sector {s} readback mismatch!")
        print(f"Updated & verified FAT ({self.nfats} copy/copies, sector(s) {first_fat_sec}..{last_fat_sec}).")

        for k, ent in enumerate(dir_ents):
            off = (slot_start + k) * 32
            root[off : off + 32] = ent
        first_root_sec = (slot_start * 32) // 512
        last_root_sec = ((slot_start + need_slots - 1) * 32) // 512
        for s in range(first_root_sec, last_root_sec + 1):
            sec_data = bytes(root[s * 512 : (s + 1) * 512])
            self.dev.write_sector(self.root_lba + s, sec_data)
            if self.dev.read_sector(self.root_lba + s) != sec_data:
                raise RuntimeError(f"Root dir sector {s} readback mismatch!")
        print(f"Updated & verified Root Directory ({filename} -> {short11.decode('ascii')}).")


class _MemDisk:
    def __init__(self, img: bytearray):
        self.img = img
    def read_sector(self, lba: int) -> bytes:
        return bytes(self.img[lba * 512 : (lba + 1) * 512])
    def write_sector(self, lba: int, data: bytes):
        self.img[lba * 512 : (lba + 1) * 512] = data


def selftest():
    import shutil, subprocess, tempfile
    disk = bytearray(245760 * 512)
    struct.pack_into("<BBBBBBBBII", disk, 446, 0x00, 1, 1, 0, 0x06, 254, 63, 15, 63, 245697)
    disk[510:512] = b"\x55\xaa"
    v = 63 * 512
    disk[v : v + 11] = b"\xeb\xfe\x90MSDOS5.0"
    struct.pack_into("<HBHBHHBH", disk, v + 11, 512, 32, 1, 1, 512, 0, 0xF8, 30)
    struct.pack_into("<HHI", disk, v + 24, 63, 255, 63)
    struct.pack_into("<I", disk, v + 32, 245697)
    disk[v + 36] = 0x80; disk[v + 38] = 0x29
    struct.pack_into("<I", disk, v + 39, 0x53756000)
    disk[v + 43 : v + 62] = b"NO NAME    FAT16   "
    disk[v + 510 : v + 512] = b"\x55\xaa"
    disk[64 * 512 : 64 * 512 + 4] = b"\xf8\xff\xff\xff"

    # Build a synthetic valid-checksum DPOS350P ISO and DPOSPC.BIN for local FAT16 verification
    fake_iso = bytearray(EXPECTED_ISO_SIZE)
    fake_iso[0:8] = b"DPOS350P"
    fake_iso[0x1004:0x100C] = b"eGON.BMP"
    fake_iso[0x51004:0x5100C] = b"eGON.EXE"
    payload = fake_iso[0x1000:-36]
    cd = [sum(payload) & 0xFFFFFFFF] + [
        sum(i for i, b in enumerate(payload) if b & (0x80 >> j)) & 0xFFFFFFFF for j in range(8)
    ]
    fake_iso[-36:] = struct.pack(">9I", *cd)
    verify_fnirsi_iso(bytes(fake_iso))

    vol = Fat16Volume(_MemDisk(disk))
    vol.write_file("DPOS350P-FNIRSI-2025619.iso", bytes(fake_iso), is_iso=True)
    vol.write_file("DPOSPC.BIN", b"DPC1" + b"\x00" * 15421, is_iso=False)
    fsck = shutil.which("dosfsck") or shutil.which("fsck.vfat") or "/usr/sbin/dosfsck"
    with tempfile.NamedTemporaryFile(suffix=".img") as f:
        f.write(disk[63 * 512 :]); f.flush()
        res = subprocess.run([fsck, "-n", "-v", f.name], capture_output=True, text=True)
        print(res.stdout)
        assert res.returncode == 0, f"dosfsck failed:\n{res.stderr}"
    print("SELFTEST PASSED 100%!")


def main():
    ap = argparse.ArgumentParser(description="Safe 1-sector FAT16 flasher & recovery tool for FNIRSI DPOS350P on Linux")
    grp = ap.add_mutually_exclusive_group(required=True)
    grp.add_argument("--iso", type=pathlib.Path, help="Path to verified DPOS350P .iso firmware file")
    grp.add_argument("--bin", type=pathlib.Path, help="Path to matching DPOSPC.BIN PC module")
    grp.add_argument("--list", action="store_true", help="Read-only: inspect FAT16 layout & root directory files")
    grp.add_argument("--selftest", action="store_true", help="Run local dosfsck self-test (no hardware needed)")
    ap.add_argument("--reset", action="store_true", help="Send USB BOMSR reset before handshake (only if needed on EXE1)")
    args = ap.parse_args()

    if args.selftest:
        selftest()
        return

    dev = UsbMsc1Sector(do_reset=args.reset)
    try:
        vol = Fat16Volume(dev)
        print(f"FAT16 OK: part_lba={vol.part_lba} spc={vol.spc} nfats={vol.nfats} spf={vol.spf} data_lba={vol.data_lba} clusters={vol.total_clusters}")
        if args.list:
            files = vol.list_root()
            print("Root directory files:" if files else "Root directory is empty.")
            for idx, name, attr, clust, sz, _ in files:
                print(f"  [{idx:3d}] {name:16s} attr={attr:#04x} cluster={clust} size={sz}")
            return

        if args.iso:
            data = args.iso.read_bytes()
            verify_fnirsi_iso(data)
            print(f"Verified ISO {args.iso.name} ({len(data)} B, SHA-256={hashlib.sha256(data).hexdigest()}, FNIRSI 9-word footer OK)")
            vol.write_file(args.iso.name, data, is_iso=True)
            print(f"\nSUCCESS! {args.iso.name} written & verified 100% byte-for-byte.")
            print("Next: unplug USB, then power-cycle (turn OFF, wait 5s, turn ON) without interrupting power.")
        elif args.bin:
            data = args.bin.read_bytes()
            if args.bin.name.upper() != "DPOSPC.BIN":
                print(f"Note: writing {args.bin.name} under required root filename 'DPOSPC.BIN'.")
            print(f"Loaded {args.bin.name} ({len(data)} B, SHA-256={hashlib.sha256(data).hexdigest()})")
            vol.write_file("DPOSPC.BIN", data, is_iso=False)
            print("\nSUCCESS! DPOSPC.BIN written & verified 100% byte-for-byte.")
            print("Next: unplug USB, restart the scope, then clear the temporary quirk:")
            print('  echo "" | sudo tee /sys/module/usb_storage/parameters/quirks')
    finally:
        dev.close()


if __name__ == "__main__":
    main()
