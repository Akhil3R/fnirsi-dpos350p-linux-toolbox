# FNIRSI DPOS350P — Live Linux Virtual Oscilloscope Toolbox & Safe 1-Sector Flasher

A **100% live-hardware** Linux toolkit for the **FNIRSI DPOS350P** portable oscilloscope running community `DPOSPC.BIN` (`DPS1` USB CDC protocol), plus a **safe 1-sector `libusb-1.0` FAT16 flasher & emergency recovery utility** that works reliably on Linux without triggering the dreaded `EXE1` `"USB"` boot loop.

> **Zero mocks / zero synthetic signals:** Every waveform, FFT spectrum, measurement, and screen frame in this toolbox comes directly from your physical DPOS350P over `/dev/ttyACM*` (`VID 8888:2222`).

> **Stuck on the plain `"USB"` screen right now?** Jump straight to **[What to Do If Flashing Fails](docs/RECOVERY.md)** — you can recover your oscilloscope 100% from Linux without a Windows PC.

---

## Features

### 1. Live Web Virtual Oscilloscope Toolbox (`server.py` + `index.html`)
Zero external CDN dependencies — runs completely offline in your browser at `http://127.0.0.1:8850/`:
- **Oscilloscope & Interactive Markers:** Live calibrated CH1/CH2 traces (`~120 ms` / capture, min-max envelope decimation so narrow glitches never vanish), **X1/X2** (`Δt`, `1/Δt`), **Y1/Y2** (`ΔV`), **Custom Named Pin Markers**, real-time Math (`CH1+CH2`, `CH1-CH2`, `CH1×CH2`), Reference waveform overlay, mouse-wheel zoom & pan.
- **Auto Measurements:** `Vpp`, `Vrms`, `AC RMS`, `Vdc`, `Vmin/Vmax`, `Frequency`, `Duty Cycle`, `Rise/Fall Time`, and `CH1–CH2 Phase`.
- **FFT Spectrum Analyzer:** `Hann`, `Hamming`, `Blackman`, `FlatTop`, and `Rect` windows, `dBV`/`dBm` scaling, Peak Hold, **F1/F2** delta cursors, `THD` / `SNR`, and Top-5 spectral peaks.
- **Live 1022×600 Mirror & Remote Control:** High-speed `CONTROL cmd=7` RLE screen mirror (`~105 ms`/frame) with clickable **remote touchscreen** (`tap/drag`), `RUN/STOP` toggle, and built-in **Sine Signal Generator** control.
- **Split Demo View & X-Y Lissajous + CSV Data Logger:** Side-by-side live scope mirror + analytical waveform view, X-Y phase mode, one-click full-resolution waveform CSV export, and continuous measurement CSV logging.

### 2. High-Speed Native Linux `DPS1` Driver (`dpos350p_protocol.py` + `tools/dpos350p_client.py`)
- Solves Linux `pyserial` **`HUPCL` / DTR hangup** issues by opening `/dev/ttyACM*` directly via POSIX `termios` (`~HUPCL`).
- Tight 64 KB non-blocking `os.read` drain prevents Linux `n_tty` buffer overflows at `~1.6 MB/s` during `1022×600` RLE screen captures.
- Includes a standalone CLI & interactive Matplotlib viewer (`tools/dpos350p_client.py`).

### 3. Safe 1-Sector Linux FAT16 Flasher & Recovery Tools (`tools/`)
- **`tools/flash_dpos_iso.py`** — Bypasses Linux `usb-storage` multi-sector readahead by issuing strictly **1-sector (512 B)** SCSI `READ(10)`/`WRITE(10)` transfers over `libusb-1.0`.
  - Validates the **9-word big-endian FNIRSI `.iso` footer checksum** (`DPOS350P` / `eGON.BMP` / `eGON.EXE`) before writing.
  - Verifies **100% of written data sectors by SHA-256 readback** *before* modifying the FAT or Root Directory.
  - Omits USB `BOMSR` reset by default so `EXE2` (`USB connect`) never wedges onto repeating LBA 0.
- **`tools/inspect_fat.py`** — Read-only 1-sector MBR/VBR/RootDir inspector.
- **`tools/probe_dpos_usb.py`** — Read-only 1-sector SCSI Bulk-Only probe for diagnosing wedged USB buffers.

---

## Repository Layout

```text
.
├── dpos350p_protocol.py   # Thread-safe DPS1 USB CDC driver (~HUPCL) + DSP/FFT engine
├── server.py              # Local HTTP server & REST API (default: 127.0.0.1:8850)
├── index.html             # Zero-CDN Virtual Oscilloscope Web UI (5 bench tabs)
├── requirements.txt       # Python dependencies (numpy, pillow; optional matplotlib)
├── tools/
│   ├── dpos350p_client.py # CLI + interactive Matplotlib live viewer & CSV/PNG exporter
│   ├── flash_dpos_iso.py  # Safe 1-sector libusb-1.0 FAT16 flasher & recovery tool
│   ├── inspect_fat.py     # Read-only 1-sector FAT16 geometry & root directory inspector
│   └── probe_dpos_usb.py  # Read-only 1-sector SCSI diagnostic probe
└── docs/
    └── RECOVERY.md        # Emergency guide: What to Do If Flashing Fails
```

> **Note on Firmware Binaries:** This repository intentionally contains **no third-party copyrighted firmware files** (no `.iso` or `.bin` images). Download the official stock rollback firmware from [FNIRSI](https://www.fnirsi.com/pages/manuals-firmwares?category=digital-oscilloscope) and Serhii74's community R41 / `DPOSPC.BIN` builds from the [EEVblog DPOS350P thread](https://www.eevblog.com/forum/testgear/fnirsi-dpos350p-reverse-engineering-custom-firmware/).

---

## Requirements

- **OS:** Linux (tested on Ubuntu with Python 3.12)
- **System library (for flashing/recovery tools only):** `libusb-1.0-0` (`sudo apt install libusb-1.0-0`) and optionally `dosfstools` for `--selftest`
- **Python packages:**
  ```bash
  pip install -r requirements.txt
  ```
- **Serial port permissions (one-time):**
  ```bash
  sudo usermod -aG dialout "$USER"
  # Log out and log back in for the group change to apply
  ```

---

## Quick Start: Live Virtual Oscilloscope Toolbox

Assuming your DPOS350P is running R41 + matching `DPOSPC.BIN`:

1. On the oscilloscope: open **System → USB connect**, toggle **PC link ON**, and tap **Return** at the bottom so you are back on the live waveform screen.
2. Plug the USB cable into your Linux PC and confirm `/dev/ttyACM0` (`VID 8888:2222`) appears:
   ```bash
   python3 tools/dpos350p_client.py --check
   ```
3. Launch the Web Virtual Oscilloscope Toolbox:
   ```bash
   python3 server.py --host 127.0.0.1 --port 8850
   ```
4. Open **[http://127.0.0.1:8850/](http://127.0.0.1:8850/)** in your browser.

### CLI Quick Commands (`tools/dpos350p_client.py`)
```bash
python3 tools/dpos350p_client.py --check                      # Verify live DPS1 connection & channel state
python3 tools/dpos350p_client.py --screenshot screen.png      # Save 1022x600 lossless PNG screenshot
python3 tools/dpos350p_client.py --capture waveform.csv       # Save full calibrated voltage + Q6 CSV
python3 tools/dpos350p_client.py --live                       # Live Matplotlib oscilloscope + FFT + M1/M2 cursors
```

---

## Safe Linux Flashing Guide (Stock Rollback, R41, & `DPOSPC.BIN`)

> **Before flashing anything:**
> 1. Back up your existing `Captures/`, `Screenshots/`, and `Waveform/` folders from the oscilloscope.
> 2. Download and verify the official stock rollback **`DPOS350P-FNIRSI-2025619.iso`** (SHA-256 `6635ddd661fa6aa6a36672c1428e74d0f78913a24fd5a425cebedff0acefd58c`) from [FNIRSI](https://www.fnirsi.com/pages/manuals-firmwares?category=digital-oscilloscope).
> 3. Download Serhii74's **`DPOS350P-0_11_0_111226-R41.iso`** and matching **`DPOSPC.BIN`** (`0.11.0 ABI 3`) from the [EEVblog thread](https://www.eevblog.com/forum/testgear/fnirsi-dpos350p-reverse-engineering-custom-firmware/). *(Use **R41-Full** — R51 is untested on hardware, and R64 test builds omit `DPOSPC.BIN`.)*
> 4. Ensure your scope battery is charged!

### Step 1: Flash the Custom `.iso` Safely (1-Sector Mode)
```bash
# 1. With the scope UNPLUGGED, disable Linux usb-storage for 0483:5720:
echo "0483:5720:i" | sudo tee /sys/module/usb_storage/parameters/quirks

# 2. On the scope: System -> USB connect, then plug the USB cable in.
# 3. Verify FAT16 read-only first:
sudo python3 tools/flash_dpos_iso.py --list

# 4. Write & byte-for-byte verify the R41 ISO:
sudo python3 tools/flash_dpos_iso.py --iso /path/to/DPOS350P-0_11_0_111226-R41.iso
```
Wait for `SUCCESS!`, **unplug USB**, and **power-cycle** (OFF → wait 5s → ON) without interrupting power. The scope will flash R41 and boot into the new firmware.

### Step 2: Install Matching `DPOSPC.BIN`
With the `0483:5720:i` quirk still active:
```bash
# 1. On the scope: System -> USB connect, then plug the USB cable in.
# 2. Write & verify DPOSPC.BIN:
sudo python3 tools/flash_dpos_iso.py --bin /path/to/DPOSPC.BIN
```
Wait for `SUCCESS!`, **unplug USB**, **power-cycle** the scope so R41 loads `DPOSPC.BIN` into RAM at startup, and then restore normal Linux USB storage:
```bash
echo "" | sudo tee /sys/module/usb_storage/parameters/quirks
```

### Step 3: Enable Live PC Link
On the oscilloscope: **System → USB connect → PC link ON → Return** (back to the live oscilloscope screen), then plug into your Linux PC.

---

## What to Do If Flashing Fails (Quick Rescue)

If a flash fails on Linux, the DPOS350P usually drops into its built-in stock **`EXE1` recovery mode** (plain **`USB`** screen with no Exit button). **Do NOT format `/dev/sda` on Linux!** Linux's `usb-storage` driver simply wedged `EXE1`'s sector buffer.

**4-Step Linux Rescue (no Windows PC required):**
1. **Unplug** the USB cable and set the temporary quirk:
   ```bash
   echo "0483:5720:i" | sudo tee /sys/module/usb_storage/parameters/quirks
   ```
2. **Power-cycle** the oscilloscope (OFF → wait 5s → ON, back to the `USB` screen), then **plug USB back in**.
3. Write the verified official stock rollback ISO:
   ```bash
   sudo python3 tools/flash_dpos_iso.py --list
   sudo python3 tools/flash_dpos_iso.py --iso /path/to/DPOS350P-FNIRSI-2025619.iso
   ```
4. **Unplug USB**, **power-cycle** the scope (normal oscilloscope UI returns!), and clear the quirk:
   ```bash
   echo "" | sudo tee /sys/module/usb_storage/parameters/quirks
   ```

For **all failure scenarios** — including `bytes/sector=0`, `/dev/ttyACM0` timeouts, Allwinner **FEL mode (`1F3A:EFE8`)** hard-brick recovery, calibration-sector warnings (`0x1EB000..0x1FFFFF`), and charging issues — read the full **[Emergency Recovery Guide (`docs/RECOVERY.md`)](docs/RECOVERY.md)**.

---

## Charging Note (`QC18W` USB-A → USB-C)

Per the official FNIRSI DPOS350P manual, the charging input is **`QC18W — 12V / 1.5A`** (or `5V / 2A`). Many **USB-C PD / PPS C-to-C chargers** (such as Samsung Super Fast Chargers) output **0 V** to the DPOS350P and will not light the red charging LED. Always charge using a **USB-A wall charger + USB-A → USB-C cable**.

---

## Credits & Upstream Community Resources

- **FNIRSI Official Downloads:** [fnirsi.com/pages/manuals-firmwares](https://www.fnirsi.com/pages/manuals-firmwares?category=digital-oscilloscope)
- **EEVblog Community Thread** (Serhii74's custom R41 firmware, `DPOSPC.BIN`, `DPS1` protocol, kubino, mishail71, marcosrocha): [FNIRSI DPOS350P Reverse Engineering & Custom Firmware](https://www.eevblog.com/forum/testgear/fnirsi-dpos350p-reverse-engineering-custom-firmware/)
- **Hardware RE, ISO Checksum & FEL Recovery Docs:** [`mkubi/FNIRSI-DPOS350P-Hack`](https://github.com/mkubi/FNIRSI-DPOS350P-Hack) and [`mkubi/FNIRSI-DPOS350P-Boot`](https://github.com/mkubi/FNIRSI-DPOS350P-Boot)
- **Matching Stock Decompilation & Emulator:** [`dev-marcos/dpos350p-decomp`](https://github.com/dev-marcos/dpos350p-decomp) and [`dev-marcos/dpos350p-emu`](https://github.com/dev-marcos/dpos350p-emu)

---

## Disclaimer & License

Flashing third-party firmware carries inherent risk and may void your warranty. Use these tools at your own risk, always keep a verified stock backup, and never touch SPI NOR factory calibration (`0x1EB000..0x1FFFFF`) or the Gowin FPGA internal flash.

Licensed under the [MIT License](LICENSE).
