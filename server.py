#!/usr/bin/env python3
"""Local Web Server for FNIRSI DPOS350P Live Virtual Oscilloscope Toolbox.

100% live hardware data over /dev/ttyACM* (VID 8888:2222) — zero mock/dummy signals.
Run: python3 server.py --port 8850
Open: http://127.0.0.1:8850/
"""
import argparse
import csv
import io
import json
import pathlib
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import numpy as np

from dpos350p_protocol import (
    Dpos350pHardware,
    compute_fft,
    compute_phase_deg,
    measure_channel,
)

HERE = pathlib.Path(__file__).resolve().parent
INDEX_HTML = HERE / "index.html"

hw = Dpos350pHardware()
last_wf_lock = threading.Lock()
last_wf: dict | None = None

# Continuous measurement logger
log_lock = threading.Lock()
log_active = False
log_rows: list[dict] = []


def downsample_minmax(t: np.ndarray, v: np.ndarray, max_points: int = 2000) -> tuple[list[float], list[float]]:
    """Min-max envelope decimation so narrow glitches/peaks are NEVER lost on screen."""
    n = len(v)
    if n <= max_points:
        return t.tolist(), v.tolist()
    buckets = max_points // 2
    step = n // buckets
    trimmed = buckets * step
    vr = v[:trimmed].reshape(buckets, step)
    tr = t[:trimmed].reshape(buckets, step)
    imin = np.argmin(vr, axis=1)
    imax = np.argmax(vr, axis=1)
    rows = np.arange(buckets)
    # Order min/max chronologically inside each bucket
    out_t = np.empty(buckets * 2, dtype=np.float64)
    out_v = np.empty(buckets * 2, dtype=np.float64)
    first_min = imin <= imax
    out_t[0::2] = np.where(first_min, tr[rows, imin], tr[rows, imax])
    out_v[0::2] = np.where(first_min, vr[rows, imin], vr[rows, imax])
    out_t[1::2] = np.where(first_min, tr[rows, imax], tr[rows, imin])
    out_v[1::2] = np.where(first_min, vr[rows, imax], vr[rows, imin])
    return out_t.tolist(), out_v.tolist()


def build_waveform_payload(window: str = "hann", max_pts: int = 2400) -> dict:
    global last_wf
    wf = hw.capture_waveform()
    with last_wf_lock:
        last_wf = wf

    t = wf["time_s"]
    fs = wf["fs_hz"]
    out_ch = {}
    meas = {}
    ffts = {}
    for name, ch in wf["channels"].items():
        v = ch["volts"]
        td, vd = downsample_minmax(t, v, max_points=max_pts)
        m = measure_channel(v, fs)
        meas[name] = m
        ffts[name] = compute_fft(v, fs, window=window, max_bins=1200)
        out_ch[name] = {
            "t": td,
            "v": vd,
            "v_per_div": ch["v_per_div"],
            "coupling": ch["coupling"],
            "probe": ch["probe"],
        }

    phase_deg = None
    xy = None
    if "CH1" in wf["channels"] and "CH2" in wf["channels"]:
        v1 = wf["channels"]["CH1"]["volts"]
        v2 = wf["channels"]["CH2"]["volts"]
        phase_deg = compute_phase_deg(v1, v2)
        step = max(1, len(v1) // 1500)
        xy = {"x": v1[::step].tolist(), "y": v2[::step].tolist()}

    # Append to measurement log if logging is active
    with log_lock:
        if log_active:
            row = {
                "timestamp": round(wf["timestamp"], 3),
                "iso_time": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(wf["timestamp"])),
                "fs_hz": fs,
                "phase_deg": phase_deg,
            }
            for cn in ("CH1", "CH2"):
                mc = meas.get(cn, {})
                for k in ("vpp", "vdc", "vrms", "vac_rms", "vmin", "vmax", "freq_hz", "duty_pct", "rise_s", "fall_s"):
                    row[f"{cn}_{k}"] = mc.get(k)
            log_rows.append(row)
            if len(log_rows) > 10000:
                log_rows.pop(0)

    return {
        "ok": True,
        "timestamp": wf["timestamp"],
        "latency_ms": round(wf["latency_ms"], 1),
        "wave_id": wf["wave_id"],
        "fs_hz": fs,
        "time_per_div_s": wf["time_per_div_s"],
        "seg_len": wf["seg_len"],
        "nseg": wf["nseg"],
        "stopped": wf["stopped"],
        "trig_mode": wf["trig_mode"],
        "trig_slope": wf["trig_slope"],
        "trig_src": wf["trig_src"],
        "channels": out_ch,
        "measurements": meas,
        "phase_deg": phase_deg,
        "fft": ffts,
        "xy": xy,
        "logging": {"active": log_active, "count": len(log_rows)},
    }


class ToolboxHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass  # Keep console clean during live streaming

    def _send_bytes(self, data: bytes, content_type: str, status=200, extra_headers: dict | None = None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _send_json(self, obj: dict, status=200):
        self._send_bytes(json.dumps(obj, allow_nan=False).encode("utf-8"), "application/json", status=status)

    def _read_json_body(self) -> dict:
        n = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(n) if n > 0 else b"{}"
        return json.loads(raw.decode("utf-8"))

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)

        try:
            if path in ("/", "/index.html"):
                self._send_bytes(INDEX_HTML.read_bytes(), "text/html; charset=utf-8")
                return

            if path == "/api/status":
                try:
                    st = hw.get_state()
                    st["logging"] = {"active": log_active, "count": len(log_rows)}
                    self._send_json(st)
                except Exception as e:
                    self._send_json({"connected": False, "error": str(e), "logging": {"active": log_active, "count": len(log_rows)}})
                return

            if path == "/api/waveform":
                win = qs.get("window", ["hann"])[0]
                max_pts = min(6000, max(400, int(qs.get("max_pts", ["2400"])[0])))
                payload = build_waveform_payload(window=win, max_pts=max_pts)
                self._send_json(payload)
                return

            if path == "/api/raw_debug":
                wf = hw.capture_waveform()
                self._send_json({"ok": True, "raw_meta": wf["raw_meta"]})
                return

            if path == "/api/screen.jpg":
                consistent = qs.get("consistent", ["0"])[0] == "1"
                jpg, ms = hw.capture_screen_bytes(fmt="JPEG", consistent=consistent)
                self._send_bytes(jpg, "image/jpeg", extra_headers={"X-Capture-Ms": f"{ms:.1f}"})
                return

            if path == "/api/screen.png":
                png, ms = hw.capture_screen_bytes(fmt="PNG", consistent=True)
                fname = f"dpos350p_screen_{time.strftime('%Y%m%d_%H%M%S')}.png"
                self._send_bytes(
                    png,
                    "image/png",
                    extra_headers={"Content-Disposition": f'attachment; filename="{fname}"', "X-Capture-Ms": f"{ms:.1f}"},
                )
                return

            if path == "/api/export.csv":
                with last_wf_lock:
                    wf = last_wf
                if wf is None:
                    wf = hw.capture_waveform()
                buf = io.StringIO()
                writer = csv.writer(buf)
                cols = ["time_s"]
                ch_names = [c for c in ("CH1", "CH2") if c in wf["channels"]]
                for cn in ch_names:
                    cols.extend([f"{cn}_V", f"{cn}_Q6"])
                writer.writerow(cols)
                t = wf["time_s"]
                for i in range(len(t)):
                    row = [f"{t[i]:.12g}"]
                    for cn in ch_names:
                        row.append(f"{wf['channels'][cn]['volts'][i]:.9g}")
                        row.append(str(int(wf["channels"][cn]["q6"][i])))
                    writer.writerow(row)
                fname = f"dpos350p_wave_{time.strftime('%Y%m%d_%H%M%S')}.csv"
                self._send_bytes(
                    buf.getvalue().encode("utf-8"),
                    "text/csv; charset=utf-8",
                    extra_headers={"Content-Disposition": f'attachment; filename="{fname}"'},
                )
                return

            if path == "/api/log/data":
                with log_lock:
                    self._send_json({"active": log_active, "count": len(log_rows), "rows": log_rows[-300:]})
                return

            if path == "/api/log/download":
                with log_lock:
                    rows = list(log_rows)
                buf = io.StringIO()
                if rows:
                    w = csv.DictWriter(buf, fieldnames=list(rows[0].keys()))
                    w.writeheader()
                    w.writerows(rows)
                fname = f"dpos350p_log_{time.strftime('%Y%m%d_%H%M%S')}.csv"
                self._send_bytes(
                    buf.getvalue().encode("utf-8"),
                    "text/csv; charset=utf-8",
                    extra_headers={"Content-Disposition": f'attachment; filename="{fname}"'},
                )
                return

            self._send_json({"ok": False, "error": "Not found"}, status=HTTPStatus.NOT_FOUND)
        except Exception as e:
            self._send_json({"ok": False, "error": str(e)}, status=HTTPStatus.INTERNAL_SERVER_ERROR)

    def do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path
        try:
            body = self._read_json_body()
            if path == "/api/runstop":
                st = hw.set_run_stop(bool(body.get("stop", False)))
                self._send_json({"ok": True, "state": st})
                return

            if path == "/api/touch":
                action = body.get("action", "tap")
                x = int(body.get("x", 0))
                y = int(body.get("y", 0))
                if action == "tap":
                    hw.tap_screen(x, y)
                elif action == "down":
                    hw.send_touch(x, y, 1)
                elif action == "move":
                    hw.send_touch(x, y, 3)
                elif action == "up":
                    hw.send_touch(x, y, 2)
                self._send_json({"ok": True})
                return

            if path == "/api/generator":
                res = hw.set_generator(
                    int(body.get("freq_hz", 1000)),
                    int(body.get("amp_mvpp", 1000)),
                    bool(body.get("enabled", False)),
                )
                self._send_json({"ok": True, "generator": res})
                return

            if path == "/api/log/control":
                global log_active
                cmd = body.get("cmd", "toggle")
                with log_lock:
                    if cmd == "start":
                        log_active = True
                    elif cmd == "stop":
                        log_active = False
                    elif cmd == "clear":
                        log_rows.clear()
                    else:
                        log_active = not log_active
                    self._send_json({"ok": True, "active": log_active, "count": len(log_rows)})
                return

            self._send_json({"ok": False, "error": "Not found"}, status=HTTPStatus.NOT_FOUND)
        except Exception as e:
            self._send_json({"ok": False, "error": str(e)}, status=HTTPStatus.INTERNAL_SERVER_ERROR)


class ReusableHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True


def main():
    ap = argparse.ArgumentParser(description="FNIRSI DPOS350P Live Virtual Oscilloscope Toolbox Server")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8850)
    ap.add_argument("--tty", default=None, help="Override serial port (default: auto-detect VID 8888:2222)")
    args = ap.parse_args()
    if args.tty:
        hw.preferred_port = args.tty

    srv = ReusableHTTPServer((args.host, args.port), ToolboxHandler)
    print(f"FNIRSI DPOS350P Live Virtual Oscilloscope Toolbox running at http://{args.host}:{args.port}/")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        hw.close()
        srv.server_close()


if __name__ == "__main__":
    main()
