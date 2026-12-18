#!/usr/bin/env python3
"""Read-only 1-sector SCSI Bulk-Only probe for FNIRSI DPOS350P (0483:5720).
Writes NOTHING to the oscilloscope. Helpful for diagnosing wedged USB buffers.
"""
import argparse
import ctypes
import struct
import sys

libusb = ctypes.CDLL("libusb-1.0.so.0")
VID, PID, EP_OUT, EP_IN = 0x0483, 0x5720, 0x01, 0x81

libusb.libusb_init.argtypes = [ctypes.POINTER(ctypes.c_void_p)]
libusb.libusb_exit.argtypes = [ctypes.c_void_p]
libusb.libusb_open_device_with_vid_pid.argtypes = [ctypes.c_void_p, ctypes.c_uint16, ctypes.c_uint16]
libusb.libusb_open_device_with_vid_pid.restype = ctypes.c_void_p
libusb.libusb_close.argtypes = [ctypes.c_void_p]
libusb.libusb_kernel_driver_active.argtypes = [ctypes.c_void_p, ctypes.c_int]
libusb.libusb_detach_kernel_driver.argtypes = [ctypes.c_void_p, ctypes.c_int]
libusb.libusb_attach_kernel_driver.argtypes = [ctypes.c_void_p, ctypes.c_int]
libusb.libusb_claim_interface.argtypes = [ctypes.c_void_p, ctypes.c_int]
libusb.libusb_release_interface.argtypes = [ctypes.c_void_p, ctypes.c_int]
libusb.libusb_clear_halt.argtypes = [ctypes.c_void_p, ctypes.c_uint8]
libusb.libusb_control_transfer.argtypes = [
    ctypes.c_void_p, ctypes.c_uint8, ctypes.c_uint8,
    ctypes.c_uint16, ctypes.c_uint16, ctypes.c_void_p, ctypes.c_uint16, ctypes.c_uint,
]
libusb.libusb_bulk_transfer.argtypes = [
    ctypes.c_void_p, ctypes.c_uint8, ctypes.c_void_p, ctypes.c_int,
    ctypes.POINTER(ctypes.c_int), ctypes.c_uint,
]

tag_counter = 1


def scsi_in(dev, cdb: bytes, data_len: int):
    global tag_counter
    tag = tag_counter; tag_counter += 1
    flags = 0x80 if data_len > 0 else 0x00
    cbw = struct.pack("<4sIIBBB", b"USBC", tag, data_len, flags, 0, len(cdb)) + cdb.ljust(16, b"\x00")
    xfer = ctypes.c_int(0)
    r = libusb.libusb_bulk_transfer(dev, EP_OUT, ctypes.create_string_buffer(cbw, 31), 31, ctypes.byref(xfer), 2000)
    if r != 0:
        return r, b"", None
    data = b""
    if data_len > 0:
        buf = ctypes.create_string_buffer(data_len)
        r = libusb.libusb_bulk_transfer(dev, EP_IN, buf, data_len, ctypes.byref(xfer), 2000)
        data = buf.raw[:xfer.value]
        if r != 0:
            libusb.libusb_clear_halt(dev, EP_IN)
    csw_buf = ctypes.create_string_buffer(13)
    cx = ctypes.c_int(0)
    rc = libusb.libusb_bulk_transfer(dev, EP_IN, csw_buf, 13, ctypes.byref(cx), 2000)
    csw = csw_buf.raw[:cx.value]
    status = struct.unpack("<4sIIB", csw)[3] if len(csw) == 13 and csw[:4] == b"USBS" else None
    return r, data, status


def main():
    ap = argparse.ArgumentParser(description="Read-only 1-sector SCSI probe for FNIRSI DPOS350P (0483:5720)")
    ap.add_argument("--reset", action="store_true", help="Send USB BOMSR reset before probing (avoid on EXE2)")
    args = ap.parse_args()

    ctx = ctypes.c_void_p()
    assert libusb.libusb_init(ctypes.byref(ctx)) == 0
    dev = libusb.libusb_open_device_with_vid_pid(ctx, VID, PID)
    if not dev:
        print("ERROR: Could not open 0483:5720 (run with sudo and verify USB connection).")
        libusb.libusb_exit(ctx)
        sys.exit(1)

    detached = False
    try:
        if libusb.libusb_kernel_driver_active(dev, 0) == 1:
            r = libusb.libusb_detach_kernel_driver(dev, 0)
            print(f"Detached kernel driver: rc={r}")
            detached = (r == 0)
        assert libusb.libusb_claim_interface(dev, 0) == 0
        if args.reset:
            rr = libusb.libusb_control_transfer(dev, 0x21, 0xFF, 0, 0, None, 0, 1000)
            libusb.libusb_clear_halt(dev, EP_IN)
            libusb.libusb_clear_halt(dev, EP_OUT)
            print(f"BOMSR reset: rc={rr}")

        r, inq, st = scsi_in(dev, bytes([0x12, 0, 0, 0, 36, 0]), 36)
        print(f"INQUIRY: rc={r} st={st} data={inq[8:36]!r}")
        r, cap, st = scsi_in(dev, bytes([0x25, 0, 0, 0, 0, 0, 0, 0, 0, 0]), 8)
        if len(cap) == 8:
            last_lba, blk_sz = struct.unpack(">II", cap)
            print(f"READ_CAPACITY: rc={r} st={st} blocks={last_lba + 1} blk_size={blk_sz}")

        for lba in [0, 1, 63, 64, 65, 128, 256, 512, 2048]:
            r, sec, st = scsi_in(dev, struct.pack(">BBIBHB", 0x28, 0, lba, 0, 1, 0), 512)
            tail = sec[-4:].hex() if len(sec) >= 4 else ""
            head = sec[:24].hex()
            ascii_p = "".join(chr(b) if 32 <= b < 127 else "." for b in sec[:32])
            print(f"LBA {lba:4d}: rc={r} st={st} len={len(sec)} head={head} tail={tail} ascii='{ascii_p}'")
    finally:
        libusb.libusb_release_interface(dev, 0)
        if detached:
            libusb.libusb_attach_kernel_driver(dev, 0)
        libusb.libusb_close(dev)
        libusb.libusb_exit(ctx)


if __name__ == "__main__":
    main()
