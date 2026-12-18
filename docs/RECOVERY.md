# What to Do If Flashing Fails — FNIRSI DPOS350P Emergency Recovery Guide

If your FNIRSI DPOS350P is stuck on a plain **`USB`** screen, refuses to mount on Linux, throws `bytes/sector: 0`, times out on `/dev/ttyACM0`, or appears dead/won't charge — **stop and read this before formatting or erasing anything**. In almost every case, your oscilloscope is **not bricked** and can be recovered cleanly from Linux (no Windows PC required).

---

## STOP: Golden Safety Rules (Prevent Permanent Bricks)

1. **NEVER format `/dev/sda` or `/dev/sda1` on Linux** when the scope is stuck on the `USB` screen (`EXE1`). The FAT16 filesystem is intact — Linux's `usb-storage` driver simply wedged the scope's USB bulk buffer.
2. **NEVER erase or overwrite SPI NOR `0x1EB000..0x1FFFFF`** if doing low-level FEL/programmer recovery. That region holds your unit's unique **factory calibration tables**; losing it degrades measurement accuracy permanently.
3. **NEVER write to the Gowin GW1N-9 FPGA internal flash.** There is no public backup of the stock FPGA bitstream.
4. **NEVER flash firmware via standard macOS USB mass-storage copy.** macOS metadata/Spotlight writes and multi-sector transfers break the DPOS350P updater.
5. **NEVER unplug power while the scope is actively reflashing after reboot.** Make sure the battery has charge (or use a USB-A charger after unplugging from the PC).
6. **Always keep a verified copy of the official stock rollback ISO** (`DPOS350P-FNIRSI-2025619.iso`, `948,310` bytes, SHA-256 `6635ddd661fa6aa6a36672c1428e74d0f78913a24fd5a425cebedff0acefd58c`) downloaded from [FNIRSI's official firmware page](https://www.fnirsi.com/pages/manuals-firmwares?category=digital-oscilloscope).

---

## Quick Symptom Triage

| What You See | Likely Cause | Jump To |
| :--- | :--- | :--- |
| Stuck on plain **`USB`** screen with no Exit button, even after unplugging & rebooting; Linux says *"not a mountable filesystem"*; `file -s /dev/sda` says `VAX-order 68k Blit` or hex dump repeats `0106 0206 ... ff06 0007` | Scope dropped into stock **`EXE1` recovery mode**, and Linux `usb-storage` readahead wedged its USB buffer | [Scenario 1: Stuck in `EXE1` USB Loop](#scenario-1-stuck-on-plain-usb-screen-exe1-recovery-loop-on-linux) |
| `flash_dpos_iso.py` fails with `Unsupported bytes/sector: 0` or `probe_dpos_usb.py` repeats `0000...55aa` across all LBAs (`0..2048`) | `EXE2` (`USB connect`) buffer wedged by a USB `BOMSR` reset | [Scenario 2: `bytes/sector=0` / Repeated LBA 0](#scenario-2-unsupported-bytessector-0-or-repeated-lba-0-in-usb-connect-exe2) |
| Scope boots R41 normally, but `/dev/ttyACM0` is missing, `Permission denied`, or commands time out after the first `PING` | `DPOSPC.BIN` not loaded, `PC link` not enabled + `Return`, missing `dialout` group, or `pyserial` `HUPCL` hangup | [Scenario 3: `/dev/ttyACM0` Missing or Timeouts](#scenario-3-devttyacm0-missing-or-dps1-timeouts-after-flashing-r41) |
| Completely black screen, power-hold 15s doesn't help, and `lsusb` does **not** show `0483:5720` | Corrupted SPI NOR (`EXE1` damaged) — hard brick requiring Allwinner FEL mode | [Scenario 4: Hard Brick — Allwinner FEL / SPI NOR Recovery](#scenario-4-hard-brick--no-screen-and-no-04835720-in-lsusb-fel-mode) |
| Scope appears dead / red charging LED will not turn on (e.g., on a Samsung Super Fast Charger or laptop USB-C brick) | USB-C PD/PPS C-to-C charger outputs 0 V; DPOS350P requires USB-A → USB-C (`QC18W 12V/1.5A` or `5V/2A`) | [Scenario 5: Battery Won't Charge / No Red LED](#scenario-5-battery-wont-charge--no-red-led) |

---

## Scenario 1: Stuck on Plain `"USB"` Screen (`EXE1` Recovery Loop) on Linux

### Why This Happens
- When an `.iso` update fails — most commonly after copying an `.iso` via Linux's standard `vfat` mount (`FAT-fs (sda1): Volume was not properly unmounted` or Linux `usb-storage` 120 KB multi-sector writes) — the DPOS350P deletes/rejects the bad update and falls back to its built-in **stock `EXE1` recovery updater**.
- `EXE1` displays **only a plain `USB` screen** with no Exit button and forces mass-storage mode (`VID 0483:5720`, `XTQKJ V3S Disk 1.0`, `120 MiB`) on every boot until a valid `.iso` is written to the root directory and flashed.
- **Why Linux refuses to mount it:** The instant you plug the cable in, Linux's `usb-storage` kernel driver + `udev`/`blkid` fires multi-sector (120 KB / 240-sector) readahead reads. `EXE1`'s bare-metal USB bulk handler only handles **1-sector (512-byte)** requests cleanly — a multi-sector read wedges its bulk buffer so **every subsequent sector read returns the same repeating pattern (`0106 0206 0306 ... ff06 0007`)**, which `file -s` misidentifies as `VAX-order 68k Blit mpx/mux executable`.
- **Your oscilloscope is alive and your FAT16 filesystem is intact.**

### Option A: 100% Linux Recovery (Tested & Verified — No Windows PC Needed)

> **Prerequisites:** `libusb-1.0` (`sudo apt install libusb-1.0-0` on Debian/Ubuntu) and your downloaded official stock `DPOS350P-FNIRSI-2025619.iso`.

1. **Unplug the USB cable** from the oscilloscope.
2. **Temporarily block Linux's `usb-storage` driver** from touching `0483:5720` on plug-in:
   ```bash
   echo "0483:5720:i" | sudo tee /sys/module/usb_storage/parameters/quirks
   ```
3. **Power-cycle the oscilloscope** (hold Power until completely OFF, wait 5 seconds, turn ON).
   - It will show the plain `USB` screen again, but its USB bulk buffer is now fresh and unwedged.
4. **Plug the USB cable back into your Linux PC.** Confirm it is enumerated (and *not* grabbed as `/dev/sda`):
   ```bash
   lsusb | grep 0483:5720
   ```
5. **Inspect the FAT16 drive read-only** (writes nothing):
   ```bash
   sudo python3 tools/flash_dpos_iso.py --list
   ```
   Expected healthy output:
   ```text
   USB MSC ready: XTQKJ   V3S Disk        1.0 (245760 x 512 B)
   FAT16 OK: part_lba=63 spc=32 nfats=1 spf=30 data_lba=126 clusters=7676
   Root directory is empty.
   ```
   > **Troubleshooting step 5:** If you see `Sector 0 missing 0x55AA signature`, run `sudo python3 tools/probe_dpos_usb.py`. If sectors still read `01060206...`, either the quirk was set *after* plugging in or you didn't power-cycle the scope after setting the quirk — repeat steps 1–4.
6. **Write the official stock rollback ISO** (1 sector at a time, with 9-word FNIRSI footer checksum check + 100% SHA-256 readback verification **before** touching FAT or Root Directory):
   ```bash
   sudo python3 tools/flash_dpos_iso.py --iso /path/to/DPOS350P-FNIRSI-2025619.iso
   ```
   Wait until you see:
   ```text
   Data readback SHA-256 MATCHED 100%: 6635ddd661fa6aa6a36672c1428e74d0f78913a24fd5a425cebedff0acefd58c
   Updated & verified FAT (1 copy/copies, sector(s) 0..0).
   Updated & verified Root Directory (DPOS350P-FNIRSI-2025619.iso -> DPOS35~1.ISO).

   SUCCESS! DPOS350P-FNIRSI-2025619.iso written & verified 100% byte-for-byte.
   ```
7. **Unplug the USB cable** and **power-cycle the oscilloscope** (turn OFF, wait 5 seconds, turn ON).
   - **Do NOT touch power** while it reflashes (~10–20 seconds).
   - The normal FNIRSI oscilloscope interface will boot back up!
8. **Clear the temporary Linux USB quirk** so normal USB mounting works again:
   ```bash
   echo "" | sudo tee /sys/module/usb_storage/parameters/quirks
   ```

### Option B: Windows 10/11 Fallback
If you have access to a Windows 10/11 PC:
1. Unplug the scope, power-cycle it (OFF → wait 5s → ON), then plug it into Windows.
2. Windows mounts the `120 MiB` FAT16 drive cleanly.
3. Copy `DPOS350P-FNIRSI-2025619.iso` (`948,310` bytes) directly into the **root directory** of the drive.
4. Right-click → **Eject**, unplug the USB cable, and power-cycle the scope.

---

## Scenario 2: `Unsupported bytes/sector: 0` or Repeated LBA 0 in `USB connect` (`EXE2`)

### Symptoms
- When running `tools/flash_dpos_iso.py` or `tools/inspect_fat.py` while the scope is in normal **System → USB connect** (`EXE2`) mode, you get:
  - `Unsupported bytes/sector=0`
  - `tools/probe_dpos_usb.py` shows LBA `0`, `1`, `63`, `64`, ..., `2048` all returning `00000000...000055aa` (identical to LBA 0).

### Why This Happens
- Unlike `EXE1`, `EXE2`'s normal `USB connect` SCSI firmware gets wedged onto LBA 0 if the host sends a USB Bulk-Only Mass Storage Reset (`BOMSR`, control request `0x21 / 0xFF`).

### Fix
1. Unplug the USB cable and exit `USB connect` on the scope (or power-cycle the scope).
2. Ensure the Linux quirk is active (`echo "0483:5720:i" | sudo tee /sys/module/usb_storage/parameters/quirks`).
3. Re-enter **System → USB connect** on the scope and plug the USB cable back in.
4. Run `sudo python3 tools/flash_dpos_iso.py --list` **without** `--reset`.
   - Our tools perform the standard `INQUIRY` + `READ CAPACITY(10)` handshake and keep `BOMSR` **off by default**.

---

## Scenario 3: `/dev/ttyACM0` Missing or `DPS1` Timeouts After Flashing R41

### Checklist
1. **Did you install `DPOSPC.BIN` and reboot?**
   - Flashing the R41 `.iso` alone does **not** activate PC communication. You must also copy the **version-matched** `DPOSPC.BIN` (`0.11.0 ABI 3`) to the drive root using `sudo python3 tools/flash_dpos_iso.py --bin /path/to/DPOSPC.BIN`, unplug, and **power-cycle** the scope so R41 loads `DPOSPC.BIN` into RAM at boot.
   - *(Note: `DPOSPC.BIN` is strictly build-matched; experimental `R64` test builds omit `DPOSPC.BIN`.)*
2. **Did you enable `PC link` AND tap `Return`?**
   - While staying on **System → USB connect**, the scope stays in USB Mass Storage mode (`0483:5720`).
   - To start live USB CDC streaming (`VID 8888:2222` → `/dev/ttyACM0`):
     1. Open **System → USB connect**.
     2. Toggle **PC link** to **ON**.
     3. Tap **Return** at the bottom so the scope returns to the live oscilloscope display.
     4. Plug the USB cable into your Linux PC.
3. **Check USB enumeration & serial permissions:**
   ```bash
   lsusb | grep 8888:2222
   ls -la /dev/ttyACM*
   ```
   If you get `Permission denied` on `/dev/ttyACM0`, add your user to the `dialout` group and log out/back in:
   ```bash
   sudo usermod -aG dialout "$USER"
   ```
4. **Cleared the temporary storage quirk?**
   - Run `echo "" | sudo tee /sys/module/usb_storage/parameters/quirks` (only affects `0483:5720`, not `8888:2222`, but good housekeeping).
5. **Avoid `pyserial` / Linux `HUPCL` hangup bug:**
   - On Linux, standard `pyserial` leaves `HUPCL` set in `termios`. When the first script exits and closes `/dev/ttyACM0`, Linux drops `DTR`, which wedges `DPOSPC.BIN` — causing subsequent `OP_CAPTURE (7)`, `OP_WAVE_BEGIN (11)`, or `OP_PING (1)` commands to time out.
   - **Always use `dpos350p_protocol.py` / `server.py` / `tools/dpos350p_client.py`**, which open `/dev/ttyACM*` using raw POSIX `os.open` + `termios` with `~HUPCL` and a tight 64 KB non-blocking drain.
   - If another script already wedged `DPOSPC.BIN`, simply unplug/replug the USB cable (or power-cycle the scope) and reconnect with `server.py` or `tools/dpos350p_client.py --check`.

---

## Scenario 4: Hard Brick — No Screen and No `0483:5720` in `lsusb` (FEL Mode)

Only use this if:
- Holding the Power button for 15 seconds and powering back on gives a completely black screen, **AND**
- The battery is confirmed charged (see [Scenario 5](#scenario-5-battery-wont-charge--no-red-led)), **AND**
- `lsusb` shows **neither** `0483:5720` nor `8888:2222`.

### Hardware Recovery Path (Allwinner V3s/R11 FEL Mode)
The DPOS350P uses an **Allwinner V3s/R11** SoC booting from a 2 MiB **Winbond W25Q16JV** SPI NOR flash chip. Even if the SPI NOR bootloader (`EXE1`) is corrupted, the Allwinner BootROM inside silicon cannot be erased:

1. Disassemble the scope carefully and locate the **Winbond W25Q16JV** SPI NOR chip.
2. Follow the community-documented **FEL mode** procedure in [`mkubi/FNIRSI-DPOS350P-Hack` — `docs/fel_mode.md`](https://github.com/mkubi/FNIRSI-DPOS350P-Hack/blob/main/docs/fel_mode.md):
   - Short SPI NOR `/CS` (Pin 1) to GND briefly at power-on (or use a SOIC-8 clip with an external SPI flash programmer).
   - Release `/CS` once enumerated — `lsusb` will show **`1F3A:EFE8` (Allwinner FEL)**.
3. **FIRST: Back up the entire 2 MiB SPI NOR flash** with `xfel` before writing anything:
   ```bash
   xfel spinor read 0x0 0x200000 dpos350p_spi_nor_backup.bin
   ```
4. **PRESERVE `0x1EB000..0x1FFFFF`!** That tail region stores your unit's **unique factory calibration data**. Never erase or overwrite `0x1EB000..0x1FFFFF` when restoring the bootloader/firmware regions.
5. See [`mkubi/FNIRSI-DPOS350P-Hack`](https://github.com/mkubi/FNIRSI-DPOS350P-Hack) (`docs/hardware.md`, `docs/iso_format.md`, `docs/fel_mode.md`) and the [EEVblog FNIRSI DPOS350P thread](https://www.eevblog.com/forum/testgear/fnirsi-dpos350p-reverse-engineering-custom-firmware/) for exact SPI NOR memory map offsets.

---

## Scenario 5: Battery Won't Charge / No Red LED

Flashing custom firmware (`R41`) does **not** break battery charging (charging is controlled by the hardware PMIC / charge IC). If your scope stops charging or shows no red LED after unplugging from your PC:

- **Root cause:** Per the official FNIRSI DPOS350P V1.6 manual, the charging specification is **`QC18W — 12V / 1.5A`**. Many modern **USB-C PD / PPS C-to-C chargers** (including **Samsung Super Fast Chargers** and laptop USB-C bricks) keep VBUS at **0 V** until a USB-C CC handshake occurs — the DPOS350P does not negotiate USB-C PD, so it receives 0 V and the red LED never lights up.
- **Fix:**
  1. Switch to a **USB-A wall charger** (standard `5V / 2A` or `QC3.0 18W`) paired with a **USB-A → USB-C cable**.
  2. The red charging LED should light up immediately.
  3. If the battery drained completely flat, leave it plugged into the USB-A charger for **15–30 minutes** to trickle pre-charge before pressing the Power button.

---

## Reference File Sizes & SHA-256 Checksums

Always verify your downloaded files before flashing:

```bash
sha256sum /path/to/file
```

| File | Size | SHA-256 | Source |
| :--- | ---: | :--- | :--- |
| `DPOS350P-FNIRSI-2025619.iso` (Official stock rollback) | `948,310` B | `6635ddd661fa6aa6a36672c1428e74d0f78913a24fd5a425cebedff0acefd58c` | [FNIRSI Official Downloads](https://www.fnirsi.com/pages/manuals-firmwares?category=digital-oscilloscope) |
| `DPOS350P-0_11_0_111226-R41.iso` (Serhii74 R41 custom FW) | `948,310` B | `5da10006faff256e5aca087fe26a70b0b5beb23d31b15aa82c9f86e7d272fe8f` | [EEVblog Thread](https://www.eevblog.com/forum/testgear/fnirsi-dpos350p-reverse-engineering-custom-firmware/) |
| `DPOSPC.BIN` (`0.11.0 ABI 3`, matched to R41) | `15,425` B | `218b634919da87d6fdbff814676699e0a097a02fa0a2c4ca87932fa4c07b279d` | [EEVblog Thread](https://www.eevblog.com/forum/testgear/fnirsi-dpos350p-reverse-engineering-custom-firmware/) |

> **Self-test without hardware:** You can verify `tools/flash_dpos_iso.py`'s FAT16 writer locally against `dosfsck` at any time:
> ```bash
> python3 tools/flash_dpos_iso.py --selftest
> ```
