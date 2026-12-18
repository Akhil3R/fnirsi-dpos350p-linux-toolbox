#!/usr/bin/env python3
"""100% Live Hardware DPS1 USB CDC Driver for FNIRSI DPOS350P (R41 + DPOSPC.BIN).

Strictly talks to real hardware over /dev/ttyACM* (VID 8888:2222) using POSIX termios
with HUPCL disabled (prevents Linux DTR drop from wedging DPOSPC.BIN on close/reopen).
Never generates mock or dummy data.
"""
import fcntl
import glob
import io
import os
import pathlib
import struct
import termios
import threading
import time
import zlib

import numpy as np
from PIL import Image

# DPS1 Opcodes (from dpx_remote.h)
OP_PING = 1
OP_INFO = 2
OP_STATE = 3
OP_FRAME = 4
OP_TILE = 5
OP_RELEASE = 6
OP_CAPTURE = 7
OP_BOOT_STATE = 8
OP_LIVE = 9
OP_ENCODED = 10
OP_WAVE_BEGIN = 11
OP_WAVE_READ = 12
OP_WAVE_SEGMENTS = 13
OP_WAVE_DIAG = 14
OP_BODE_BEGIN = 15
OP_BODE_READ = 16
OP_GENERATOR = 17
OP_CONTROL = 18
OP_STREAM_SCREEN = 20
OP_STREAM_WAVE = 21

STATUS_NAMES = {
    0: "OK",
    1: "BAD_REQUEST",
    2: "UNSUPPORTED",
    3: "NOT_READY",
    4: "STALE_FRAME",
    5: "BACKEND_ERROR",
}

TIOCMGET = 0x5415
TIOCMSET = 0x5418
TIOCM_DTR = 0x002
TIOCM_RTS = 0x004


def find_scope_port(preferred: str | None = None) -> str | None:
    if preferred and os.path.exists(preferred):
        return preferred
    for tty in sorted(glob.glob("/sys/class/tty/ttyACM*")):
        dev_name = tty.split("/")[-1]
        try:
            p = pathlib.Path(tty).resolve()
            for parent in [p] + list(p.parents)[:5]:
                vf, pf = parent / "idVendor", parent / "idProduct"
                if vf.exists() and pf.exists():
                    if vf.read_text().strip().lower() == "8888" and pf.read_text().strip().lower() == "2222":
                        return f"/dev/{dev_name}"
        except Exception:
            pass
    cands = sorted(glob.glob("/dev/ttyACM*"))
    return cands[0] if cands else None


def rle_unpack_into(rle: bytes, dst: np.ndarray, offset: int, expected_count: int):
    mode = rle[0]
    if mode == 0:
        dst[offset : offset + expected_count] = np.frombuffer(rle[1 : 1 + 2 * expected_count], dtype="<u2")
        return
    if mode != 1 or (len(rle) - 1) % 4 != 0:
        raise ValueError(f"Bad RLE header mode={mode} len={len(rle)}")
    pos = offset
    for i in range(1, len(rle), 4):
        run_len, val = struct.unpack_from("<HH", rle, i)
        dst[pos : pos + run_len] = val
        pos += run_len
    if pos - offset != expected_count:
        raise ValueError(f"RLE decoded {pos - offset} != {expected_count}")


class Dpos350pHardware:
    """Thread-safe live DPS1 USB CDC connection to a physical FNIRSI DPOS350P."""

    def __init__(self, port: str | None = None):
        self.preferred_port = port
        self.port_path: str | None = None
        self.fd: int | None = None
        self.rx = bytearray()
        self.seq = 1
        self.lock = threading.RLock()
        self.device_info: dict | None = None

    def is_open(self) -> bool:
        return self.fd is not None

    def close(self):
        with self.lock:
            if self.fd is not None:
                try:
                    os.close(self.fd)
                except Exception:
                    pass
                self.fd = None
            self.rx.clear()

    def ensure_connected(self) -> dict:
        with self.lock:
            if self.fd is not None:
                try:
                    if self.ping(timeout=1.5):
                        return self.device_info or self.get_info()
                except Exception:
                    self.close()

            port = find_scope_port(self.preferred_port)
            if not port:
                raise ConnectionError(
                    "Oscilloscope not detected on /dev/ttyACM* (VID 8888:2222). "
                    "Ensure USB cable is connected and PC link is ON (System -> USB connect -> PC link ON -> Return)."
                )

            fd = os.open(port, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
            try:
                attrs = termios.tcgetattr(fd)
                attrs[0] = 0  # iflag raw
                attrs[1] = 0  # oflag raw
                attrs[2] = (
                    (attrs[2] & ~(termios.PARENB | termios.CSTOPB | termios.CSIZE | termios.CRTSCTS | termios.HUPCL))
                    | termios.CS8
                    | termios.CLOCAL
                    | termios.CREAD
                )
                attrs[3] = 0  # lflag raw
                attrs[4] = termios.B115200
                attrs[5] = termios.B115200
                termios.tcsetattr(fd, termios.TCSANOW, attrs)
                m = struct.unpack("I", fcntl.ioctl(fd, TIOCMGET, struct.pack("I", 0)))[0]
                fcntl.ioctl(fd, TIOCMSET, struct.pack("I", m | TIOCM_DTR | TIOCM_RTS))
            except Exception:
                os.close(fd)
                raise

            self.fd = fd
            self.port_path = port
            self.rx.clear()
            # Drain any stale bytes
            time.sleep(0.05)
            try:
                while os.read(self.fd, 4096):
                    pass
            except BlockingIOError:
                pass

            if not self.ping(timeout=2.5):
                self.close()
                raise ConnectionError(f"Opened {port} but DPOS350P did not answer DPS1 PING.")
            self.device_info = self.get_info()
            return self.device_info

    def _send(self, op: int, body: bytes = b"") -> int:
        assert self.fd is not None
        s = self.seq & 0xFFFF
        self.seq = (self.seq + 1) & 0xFFFF
        hdr = struct.pack("<4sBBHHH", b"DPS1", 1, 0, op, s, len(body)) + body
        pkt = hdr + struct.pack("<I", zlib.crc32(hdr) & 0xFFFFFFFF)
        view = memoryview(pkt)
        sent = 0
        t0 = time.monotonic()
        while sent < len(pkt):
            try:
                n = os.write(self.fd, view[sent:])
                sent += n
            except BlockingIOError:
                if time.monotonic() - t0 > 2.0:
                    raise TimeoutError("Serial write timed out")
                time.sleep(0.001)
            except OSError as e:
                self.close()
                raise ConnectionError(f"USB serial disconnected on write: {e}") from e
        return s

    def _drain_fd(self):
        """Non-blocking drain of all buffered kernel tty bytes so n_tty's 4 KB buffer never overflows."""
        assert self.fd is not None
        while True:
            try:
                chunk = os.read(self.fd, 65536)
                if not chunk:
                    self.close()
                    raise ConnectionError("USB serial disconnected (EOF)")
                self.rx.extend(chunk)
            except BlockingIOError:
                break
            except OSError as e:
                self.close()
                raise ConnectionError(f"USB serial disconnected: {e}") from e

    def _read_frame(self, timeout: float = 3.0):
        assert self.fd is not None
        import select
        deadline = time.monotonic() + timeout
        while True:
            self._drain_fd()
            while len(self.rx) >= 4:
                idx = self.rx.find(b"DPS1")
                if idx < 0:
                    del self.rx[:-3]
                    break
                if idx > 0:
                    del self.rx[:idx]
                if len(self.rx) < 12:
                    break
                ver, flg, rop, rseq, sz = struct.unpack_from("<BBHHH", self.rx, 4)
                if ver != 1 or flg not in (1, 3) or sz < 2 or sz > 524:
                    del self.rx[:1]
                    continue
                total = sz + 16
                if len(self.rx) < total:
                    break
                frame = bytes(self.rx[:total])
                del self.rx[:total]
                if (zlib.crc32(frame[: 12 + sz]) & 0xFFFFFFFF) != struct.unpack_from("<I", frame, 12 + sz)[0]:
                    continue
                status = struct.unpack_from("<H", frame, 12)[0]
                return rop, rseq, status, frame[14 : 12 + sz]
            rem = deadline - time.monotonic()
            if rem <= 0:
                return None
            select.select([self.fd], [], [], min(0.02, rem))

    def request(self, op: int, body: bytes = b"", timeout: float = 3.0) -> bytes:
        with self.lock:
            s = self._send(op, body)
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                f = self._read_frame(max(0.05, deadline - time.monotonic()))
                if f is None:
                    break
                rop, rseq, st, payload = f
                if rop == op and rseq == s:
                    if st != 0:
                        hint = " (ensure Roll mode is OFF and vertical zoom is 1:1)" if st == 2 else ""
                        raise RuntimeError(f"Scope op={op} error {st} ({STATUS_NAMES.get(st, 'UNKNOWN')}){hint}")
                    return payload
            raise TimeoutError(f"No DPS1 response for op={op} within {timeout}s")

    def ping(self, timeout: float = 2.0) -> bool:
        tok = b"DPOS-PC-CHECK"
        return self.request(OP_PING, tok, timeout=timeout) == tok

    def get_info(self) -> dict:
        r = self.request(OP_INFO)
        model = r[0:16].split(b"\x00", 1)[0].decode("ascii", errors="replace")
        fw_build, caps, tile_px, _ = struct.unpack_from("<IIHB", r, 16)
        version = r[27:43].split(b"\x00", 1)[0].decode("ascii", errors="replace") if len(r) >= 43 else ""
        return {
            "port": self.port_path,
            "model": model,
            "firmware_build": fw_build,
            "capabilities": caps,
            "tile_pixels": tile_px,
            "version": version,
        }

    def get_state(self) -> dict:
        with self.lock:
            self.ensure_connected()
            ch = self.request(OP_STATE)
            ctl = self.request(OP_CONTROL, bytes(16))
            # Parse control response (from dpx_control.c lines 72-78)
            tb_idx = ctl[1]
            ch1_v_idx, ch2_v_idx = ctl[2], ctl[3]
            ch_mask = ctl[4]
            ch1_coup, ch2_coup = ctl[5], ctl[6]
            ch1_probe, ch2_probe = ctl[7], ctl[8]
            trig_mode, trig_slope = ctl[9], ctl[10]
            stopped = bool(ctl[11])
            ch1_zero, ch2_zero = struct.unpack_from("<HH", ctl, 12)
            acq_count, _ = struct.unpack_from("<II", ctl, 16)
            t_scale, ch1_uv, ch2_uv = struct.unpack_from("<QQQ", ctl, 24)
            ch1_zoom, ch2_zoom = struct.unpack_from("<II", ctl, 48)
            return {
                "connected": True,
                "port": self.port_path,
                "info": self.device_info,
                "ch1_en": bool(ch[0]),
                "ch2_en": bool(ch[1]),
                "stopped": stopped,
                "tb_idx": tb_idx,
                "time_per_div_s": t_scale * 1e-12,
                "ch1_v_per_div": ch1_uv * 1e-6,
                "ch2_v_per_div": ch2_uv * 1e-6,
                "ch1_coupling": ["DC", "AC", "GND"][ch1_coup] if ch1_coup < 3 else "?",
                "ch2_coupling": ["DC", "AC", "GND"][ch2_coup] if ch2_coup < 3 else "?",
                "ch1_probe": [1, 10, 100, 1000][ch1_probe] if ch1_probe < 4 else 1,
                "ch2_probe": [1, 10, 100, 1000][ch2_probe] if ch2_probe < 4 else 1,
                "trig_mode": ["Auto", "Normal", "Single"][trig_mode] if trig_mode < 3 else "?",
                "trig_slope": "Falling" if trig_slope else "Rising",
                "ch1_zoom": ch1_zoom,
                "ch2_zoom": ch2_zoom,
                "acq_count": acq_count,
            }

    def release(self):
        try:
            self.request(OP_RELEASE, timeout=1.0)
        except Exception:
            pass

    def set_run_stop(self, stop: bool) -> dict:
        with self.lock:
            self.ensure_connected()
            self.request(OP_CONTROL, bytes([4, 1 if stop else 0]) + bytes(14))
            return self.get_state()

    def send_touch(self, x: int, y: int, phase: int = 1):
        """Send virtual touchscreen event (phase: 1=down, 2=up, 3=move)."""
        with self.lock:
            self.ensure_connected()
            x = max(0, min(1021, int(x)))
            y = max(0, min(599, int(y)))
            body = struct.pack("<BHHB", 3, x, y, phase).ljust(16, b"\x00")
            self.request(OP_CONTROL, body)

    def tap_screen(self, x: int, y: int, hold_s: float = 0.06):
        with self.lock:
            self.send_touch(x, y, 1)
            time.sleep(hold_s)
            self.send_touch(x, y, 2)

    def set_generator(self, freq_hz: int, amp_mvpp: int, enabled: bool) -> dict:
        """Control built-in sine generator (10 Hz..30 MHz, 10..5000 mVpp, ON/OFF)."""
        with self.lock:
            self.ensure_connected()
            freq_hz = max(10, min(30_000_000, int(freq_hz)))
            amp_mvpp = max(10, min(5000, int(amp_mvpp)))
            body = struct.pack("<III", freq_hz, amp_mvpp, 1 if enabled else 0)
            rep = self.request(OP_GENERATOR, body)
            f_out, a_out, off_out, on_out = struct.unpack_from("<IIII", rep, 0)
            return {"freq_hz": f_out, "amp_mvpp": a_out, "offset_mv": off_out, "enabled": bool(on_out)}

    def capture_screen_rgb(self, consistent: bool = True) -> tuple[np.ndarray, float]:
        """High-speed streamed 1022x600 RGB888 screen capture (~85 ms) with missing-chunk recovery."""
        with self.lock:
            self.ensure_connected()
            t0 = time.monotonic()
            for attempt in range(2):
                self._drain_fd()
                self.rx.clear()
                hdr = self.request(OP_CONTROL, bytes([7, 1 if consistent else 0]) + bytes(14))
                try:
                    frame_id, width, height = struct.unpack_from("<IHH", hdr, 4)
                    total_px = struct.unpack_from("<I", hdr, 16)[0]
                    pixels = np.empty(total_px, dtype=np.uint16)
                    # Collect raw stream payloads first so kernel tty RX never backs up during RLE unpack
                    chunks = []
                    got_px = 0
                    while got_px < total_px:
                        f = self._read_frame(0.8)
                        if f is None:
                            break
                        rop, _, _, data = f
                        if rop != OP_STREAM_SCREEN:
                            continue
                        _, off, cnt = struct.unpack_from("<IIH", data, 0)
                        chunks.append((off, cnt, data[10:]))
                        got_px += cnt
                    if got_px == total_px:
                        for off, cnt, rle in chunks:
                            rle_unpack_into(rle, pixels, off, cnt)
                        r = (((pixels >> 11) & 31) * 255 // 31).astype(np.uint8)
                        g = (((pixels >> 5) & 63) * 255 // 63).astype(np.uint8)
                        b = ((pixels & 31) * 255 // 31).astype(np.uint8)
                        rgb = np.stack([r, g, b], axis=-1).reshape((height, width, 3))
                        return rgb, (time.monotonic() - t0) * 1000.0
                finally:
                    self.release()
                if attempt == 1:
                    raise TimeoutError(f"Screen stream incomplete ({got_px}/{total_px} px)")
            raise TimeoutError("Screen stream failed")

    def capture_screen_bytes(self, fmt: str = "JPEG", consistent: bool = False) -> tuple[bytes, float]:
        rgb, ms = self.capture_screen_rgb(consistent=consistent)
        buf = io.BytesIO()
        img = Image.fromarray(rgb)
        if fmt.upper() == "JPEG":
            img.save(buf, format="JPEG", quality=88)
        else:
            img.save(buf, format="PNG")
        return buf.getvalue(), ms

    def capture_waveform(self) -> dict:
        """High-speed streamed DPW1 calibrated CH1/CH2 Q6 waveform capture (~100 ms)."""
        with self.lock:
            self.ensure_connected()
            t0 = time.monotonic()
            blob = None
            wf_total = 0
            for attempt in range(2):
                self._drain_fd()
                self.rx.clear()
                whdr = self.request(OP_CONTROL, bytes([8]) + bytes(15))
                try:
                    wf_total = struct.unpack_from("<I", whdr, 16)[0]
                    buf = bytearray(wf_total)
                    got = 0
                    while got < wf_total:
                        f = self._read_frame(0.9)
                        if f is None:
                            break
                        rop, _, _, data = f
                        if rop != OP_STREAM_WAVE:
                            continue
                        _, off, cnt = struct.unpack_from("<IIH", data, 0)
                        buf[off : off + cnt] = data[10 : 10 + cnt]
                        got += cnt
                    if got == wf_total:
                        blob = buf
                        break
                finally:
                    self.release()
                if attempt == 1:
                    raise TimeoutError(f"Wave stream incomplete ({got}/{wf_total} bytes)")
            assert blob is not None

            latency_ms = (time.monotonic() - t0) * 1000.0
            assert bytes(blob[:4]) == b"DPW1", f"Invalid DPW1 magic: {bytes(blob[:4])!r}"
            wid, bld, total_samp, count_samp, nseg, mask, fmt = struct.unpack_from("<7I", blob, 4)
            rate_grid_mhz, x5a0, t_scale_ps = struct.unpack_from("<3Q", blob, 32)
            ch1_uv, ch2_uv = struct.unpack_from("<2Q", blob, 56)
            ch1_z, ch2_z, px_div, q_sc, y_max = struct.unpack_from("<5I", blob, 72)
            ch1_coup, ch2_coup, ch1_probe, ch2_probe, trig_mode, trig_slope, trig_src, stopped = struct.unpack_from("<8B", blob, 92)

            segs = [struct.unpack_from("<3I", blob, 160 + 12 * i) for i in range(nseg)]
            s0, trig, slen = segs[-1]
            fs_hz = float(rate_grid_mhz) / 1000.0 if rate_grid_mhz > 0 else 1.0

            data_off = 160 + 12 * nseg
            channels = {}
            offset = data_off
            for ch_idx, (uv_div, z_px, coup, prb) in enumerate([
                (ch1_uv, ch1_z, ch1_coup, ch1_probe),
                (ch2_uv, ch2_z, ch2_coup, ch2_probe),
            ]):
                if not (mask & (1 << ch_idx)):
                    continue
                all_q6 = np.frombuffer(blob[offset : offset + 2 * total_samp], dtype="<u2")
                offset += 2 * total_samp
                seg_q6 = all_q6[s0 : s0 + slen].copy()
                volts = ((seg_q6.astype(np.float64) / float(q_sc)) - float(z_px)) * (uv_div * 1e-6 / float(px_div))
                channels[f"CH{ch_idx + 1}"] = {
                    "q6": seg_q6,
                    "volts": volts,
                    "v_per_div": uv_div * 1e-6,
                    "zero_px": z_px,
                    "coupling": ["DC", "AC", "GND"][coup] if coup < 3 else "?",
                    "probe": [1, 10, 100, 1000][prb] if prb < 4 else 1,
                }

            t = (np.arange(slen, dtype=np.float64) - float(trig - s0)) / fs_hz
            raw_meta = {
                "blob_bytes": len(blob),
                "wave_id": wid,
                "build": bld,
                "total_samp": total_samp,
                "count_samp": count_samp,
                "nseg": nseg,
                "mask": mask,
                "fmt": fmt,
                "rate_grid_mhz": rate_grid_mhz,
                "x5a0": x5a0,
                "t_scale_ps": t_scale_ps,
                "ch1_uv": ch1_uv,
                "ch2_uv": ch2_uv,
                "ch1_zero_px": ch1_z,
                "ch2_zero_px": ch2_z,
                "px_per_div": px_div,
                "q_scale": q_sc,
                "y_max": y_max,
                "segments": [{"start": a, "trig": b, "len": c} for a, b, c in segs],
                "channels_q6": {
                    cn: {
                        "min": int(np.min(cd["q6"])),
                        "max": int(np.max(cd["q6"])),
                        "mean": round(float(np.mean(cd["q6"])), 2),
                        "head16": [int(x) for x in cd["q6"][:16]],
                    }
                    for cn, cd in channels.items()
                },
            }
            return {
                "timestamp": time.time(),
                "latency_ms": latency_ms,
                "wave_id": wid,
                "fs_hz": fs_hz,
                "time_per_div_s": t_scale_ps * 1e-12,
                "nseg": nseg,
                "seg_len": slen,
                "trig_idx": int(trig - s0),
                "stopped": bool(stopped),
                "trig_mode": ["Auto", "Normal", "Single"][trig_mode] if trig_mode < 3 else "?",
                "trig_slope": "Falling" if trig_slope else "Rising",
                "trig_src": f"CH{trig_src + 1}" if trig_src < 2 else "EXT",
                "time_s": t,
                "channels": channels,
                "raw_meta": raw_meta,
            }


def measure_channel(v: np.ndarray, fs_hz: float) -> dict:
    """Compute bench-grade time-domain & edge measurements on calibrated voltage array."""
    if len(v) < 4:
        return {}
    vmin = float(np.min(v))
    vmax = float(np.max(v))
    vpp = vmax - vmin
    vdc = float(np.mean(v))
    vrms = float(np.sqrt(np.mean(v ** 2)))
    vac = v - vdc
    vac_rms = float(np.sqrt(np.mean(vac ** 2)))

    freq_hz = None
    duty_pct = None
    rise_s = None
    fall_s = None

    if vpp > 1e-6 and len(v) >= 16:
        mid = 0.5 * (vmin + vmax)
        above = v > mid
        # Rising zero-crossings with linear interpolation
        rises = np.where((~above[:-1]) & above[1:])[0]
        falls = np.where(above[:-1] & (~above[1:]))[0]
        if len(rises) >= 2:
            # Interpolated crossing positions
            rx = []
            for idx in rises:
                dv = v[idx + 1] - v[idx]
                frac = (mid - v[idx]) / dv if dv != 0 else 0.0
                rx.append(idx + frac)
            periods = np.diff(rx)
            med_p = float(np.median(periods))
            if med_p > 1.0:
                freq_hz = fs_hz / med_p
            duty_pct = float(np.mean(above) * 100.0)

        # 10-90% rise and 90-10% fall times
        lo10 = vmin + 0.1 * vpp
        hi90 = vmin + 0.9 * vpp
        # Estimate first clean rising edge
        t10_idx = None
        rise_times = []
        for i in range(1, min(len(v), 8192)):
            if v[i - 1] <= lo10 < v[i]:
                t10_idx = (i - 1) + (lo10 - v[i - 1]) / (v[i] - v[i - 1])
            elif t10_idx is not None and v[i - 1] < hi90 <= v[i]:
                t90 = (i - 1) + (hi90 - v[i - 1]) / (v[i] - v[i - 1])
                if t90 > t10_idx:
                    rise_times.append((t90 - t10_idx) / fs_hz)
                t10_idx = None
            elif v[i] < lo10:
                t10_idx = None
        if rise_times:
            rise_s = float(np.median(rise_times))

        t90_idx = None
        fall_times = []
        for i in range(1, min(len(v), 8192)):
            if v[i - 1] >= hi90 > v[i]:
                t90_idx = (i - 1) + (v[i - 1] - hi90) / (v[i - 1] - v[i])
            elif t90_idx is not None and v[i - 1] > lo10 >= v[i]:
                t10 = (i - 1) + (v[i - 1] - lo10) / (v[i - 1] - v[i])
                if t10 > t90_idx:
                    fall_times.append((t10 - t90_idx) / fs_hz)
                t90_idx = None
            elif v[i] > hi90:
                t90_idx = None
        if fall_times:
            fall_s = float(np.median(fall_times))

    return {
        "vmin": vmin,
        "vmax": vmax,
        "vpp": vpp,
        "vdc": vdc,
        "vrms": vrms,
        "vac_rms": vac_rms,
        "freq_hz": freq_hz,
        "period_s": (1.0 / freq_hz) if freq_hz else None,
        "duty_pct": duty_pct,
        "rise_s": rise_s,
        "fall_s": fall_s,
    }


def compute_fft(v: np.ndarray, fs_hz: float, window: str = "hann", max_bins: int = 2048) -> dict:
    """Compute calibrated single-sided FFT with coherent gain correction, peaks, THD & SNR."""
    n = len(v)
    if n < 32:
        return {"freqs_hz": [], "dbv": [], "peaks": []}
    # Cap FFT length to power-of-2 <= 32768 for fast responsive real-time updates
    n_fft = 1 << int(np.floor(np.log2(min(n, 32768))))
    x = v[:n_fft] - np.mean(v[:n_fft])

    w_name = window.lower()
    if w_name == "hamming":
        win = np.hamming(n_fft)
    elif w_name == "blackman":
        win = np.blackman(n_fft)
    elif w_name == "flattop":
        k = np.arange(n_fft)
        a = 2 * np.pi * k / (n_fft - 1)
        win = 0.21557895 - 0.41663158 * np.cos(a) + 0.277263158 * np.cos(2 * a) - 0.083578947 * np.cos(3 * a) + 0.006947368 * np.cos(4 * a)
    elif w_name == "rect":
        win = np.ones(n_fft)
    else:
        win = np.hanning(n_fft)

    spec = np.fft.rfft(x * win)
    cg = np.sum(win) / n_fft
    # Single-sided RMS amplitude (Vrms)
    mag_peak = np.abs(spec) * (2.0 / (n_fft * cg))
    mag_peak[0] *= 0.5
    mag_rms = mag_peak / np.sqrt(2.0)
    dbv = 20.0 * np.log10(np.maximum(mag_rms, 1e-12))
    freqs = np.fft.rfftfreq(n_fft, d=1.0 / fs_hz)

    # Top-5 peaks (excluding DC bin 0..2)
    peaks = []
    if len(dbv) > 8:
        work = dbv.copy()
        work[:3] = -300.0
        for _ in range(5):
            idx = int(np.argmax(work))
            if work[idx] < -140.0:
                break
            peaks.append({"freq_hz": float(freqs[idx]), "dbv": float(dbv[idx]), "vrms": float(mag_rms[idx])})
            lo = max(0, idx - 5)
            hi = min(len(work), idx + 6)
            work[lo:hi] = -300.0

    # Fundamental SNR / THD estimate
    thd_db = None
    snr_db = None
    if peaks:
        f0_hz = peaks[0]["freq_hz"]
        df = fs_hz / n_fft
        f0_bin = int(round(f0_hz / df))
        p_sig = float(np.sum(mag_rms[max(1, f0_bin - 2) : min(len(mag_rms), f0_bin + 3)] ** 2))
        p_harm = 0.0
        mask = np.ones(len(mag_rms), dtype=bool)
        mask[:3] = False
        mask[max(1, f0_bin - 2) : min(len(mag_rms), f0_bin + 3)] = False
        for h in range(2, 7):
            hb = int(round(h * f0_hz / df))
            if hb >= len(mag_rms) - 2:
                break
            p_harm += float(np.sum(mag_rms[hb - 2 : hb + 3] ** 2))
            mask[hb - 2 : hb + 3] = False
        p_noise = float(np.sum(mag_rms[mask] ** 2))
        if p_sig > 0 and p_harm > 0:
            thd_db = float(10.0 * np.log10(p_harm / p_sig))
        if p_sig > 0 and p_noise > 0:
            snr_db = float(10.0 * np.log10(p_sig / p_noise))

    # Downsample for fast UI transfer while preserving peak peaks per bucket
    if len(freqs) > max_bins:
        step = len(freqs) // max_bins
        trimmed = (len(freqs) // step) * step
        dbv_r = dbv[:trimmed].reshape(-1, step)
        idx_max = np.argmax(dbv_r, axis=1)
        rows = np.arange(dbv_r.shape[0])
        out_f = freqs[:trimmed].reshape(-1, step)[rows, idx_max]
        out_dbv = dbv_r[rows, idx_max]
    else:
        out_f = freqs
        out_dbv = dbv

    return {
        "n_fft": n_fft,
        "df_hz": float(fs_hz / n_fft),
        "window": w_name,
        "freqs_hz": out_f.tolist(),
        "dbv": out_dbv.tolist(),
        "peaks": peaks,
        "thd_db": thd_db,
        "snr_db": snr_db,
    }


def compute_phase_deg(v1: np.ndarray, v2: np.ndarray) -> float | None:
    """Compute CH2 relative to CH1 phase in degrees at dominant frequency via cross-FFT."""
    n = min(len(v1), len(v2), 16384)
    if n < 32:
        return None
    x1 = v1[:n] - np.mean(v1[:n])
    x2 = v2[:n] - np.mean(v2[:n])
    if np.std(x1) < 1e-6 or np.std(x2) < 1e-6:
        return None
    win = np.hanning(n)
    s1 = np.fft.rfft(x1 * win)
    s2 = np.fft.rfft(x2 * win)
    s1[:3] = 0
    k = int(np.argmax(np.abs(s1)))
    if k < 3:
        return None
    ratio = s2[k] / s1[k]
    return float(np.degrees(np.angle(ratio)))
