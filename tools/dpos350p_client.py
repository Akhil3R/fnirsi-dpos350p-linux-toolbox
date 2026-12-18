#!/usr/bin/env python3
"""Native Linux CLI & Matplotlib live client for FNIRSI DPOS350P (R41 + DPOSPC.BIN).

Uses the high-speed DPS1 streaming driver (dpos350p_protocol.py) with HUPCL disabled.
"""
import argparse
import pathlib
import sys
import time

import numpy as np

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from dpos350p_protocol import Dpos350pHardware, measure_channel  # noqa: E402


def save_csv(wf: dict, path: str):
    t = wf["time_s"]
    cols = [t]
    header = ["time_s"]
    for name in ("CH1", "CH2"):
        if name in wf["channels"]:
            cols.append(wf["channels"][name]["volts"])
            cols.append(wf["channels"][name]["q6"])
            header.extend([f"{name}_V", f"{name}_Q6"])
    np.savetxt(path, np.column_stack(cols), delimiter=",", header=",".join(header), comments="", fmt="%.9g")


def print_stats(wf: dict):
    print(f"Captured {wf['seg_len']} samples @ Fs={wf['fs_hz']/1e6:.3f} MS/s in {wf['latency_ms']:.1f} ms")
    for name, ch in wf["channels"].items():
        m = measure_channel(ch["volts"], wf["fs_hz"])
        f_str = f"{m['freq_hz']/1e3:.3f} kHz" if m.get("freq_hz") else "—"
        print(
            f"  {name} ({ch['v_per_div']:.4g} V/div, {ch['coupling']}): "
            f"Vpp={m['vpp']:.4g} V, Vdc={m['vdc']:.4g} V, Vrms={m['vrms']:.4g} V, AC_RMS={m['vac_rms']:.4g} V, Freq={f_str}"
        )


def open_interactive_plot(hw: Dpos350pHardware, live: bool = False):
    import matplotlib.pyplot as plt

    wf = hw.capture_waveform()
    print_stats(wf)
    fig, (ax_t, ax_f) = plt.subplots(2, 1, figsize=(11, 7), gridspec_kw={"height_ratios": [2, 1]})
    fig.canvas.manager.set_window_title("FNIRSI DPOS350P Live Oscilloscope & Markers")
    markers = {"m1": None, "m2": None, "next": "m1"}
    state = {"wf": wf}

    def draw_wf(w):
        ax_t.clear(); ax_f.clear()
        ax_t.set_facecolor("#0b1220"); ax_f.set_facecolor("#0b1220")
        t_us = w["time_s"] * 1e6
        colors = {"CH1": "#facc15", "CH2": "#38bdf8"}
        for name, ch in w["channels"].items():
            ax_t.plot(t_us, ch["volts"], lw=1.1, label=f"{name} ({ch['v_per_div']:.3g} V/div)", color=colors[name])
            v = ch["volts"] - np.mean(ch["volts"])
            n = min(len(v), 32768)
            if n >= 32:
                win = np.hanning(n)
                spec = np.fft.rfft(v[:n] * win)
                mag_db = 20 * np.log10(np.maximum(np.abs(spec) * 2.0 / (np.sum(win) * np.sqrt(2)), 1e-12))
                freqs_khz = np.fft.rfftfreq(n, d=1.0 / w["fs_hz"]) / 1e3
                ax_f.plot(freqs_khz, mag_db, lw=1.0, label=f"{name} FFT", color=colors[name])
        ax_t.grid(True, alpha=0.25); ax_f.grid(True, alpha=0.25)
        ax_t.set_xlabel("Time (µs)"); ax_t.set_ylabel("Voltage (V)"); ax_t.legend(loc="upper right")
        ax_f.set_xlabel("Frequency (kHz)"); ax_f.set_ylabel("Magnitude (dBV)"); ax_f.legend(loc="upper right")
        ax_t.set_title(f"DPOS350P Live — {w['seg_len']} pts @ {w['fs_hz']/1e6:.3f} MS/s ({w['latency_ms']:.0f} ms)")

        lines_txt = ["Left-click: place M1/M2 | 'r': refresh | 's': save CSV"]
        for key, col in [("m1", "#f43f5e"), ("m2", "#34d399")]:
            if markers[key] is not None:
                mx = markers[key]
                ax_t.axvline(mx, color=col, ls="--", lw=1.2)
                idx = int(np.argmin(np.abs(t_us - mx)))
                vals = " ".join(f"{nm}={ch['volts'][idx]:.4g}V" for nm, ch in w["channels"].items())
                lines_txt.append(f"{key.upper()}: t={t_us[idx]:.3f} µs  {vals}")
        if markers["m1"] is not None and markers["m2"] is not None:
            dt_us = abs(markers["m2"] - markers["m1"])
            f_str = f"{1e6/dt_us:.3g} Hz" if dt_us > 0 else "∞"
            idx1 = int(np.argmin(np.abs(t_us - markers["m1"])))
            idx2 = int(np.argmin(np.abs(t_us - markers["m2"])))
            dv = " ".join(f"Δ{nm}={ch['volts'][idx2]-ch['volts'][idx1]:+.4g}V" for nm, ch in w["channels"].items())
            lines_txt.append(f"Δt={dt_us:.3f} µs (1/Δt={f_str})  {dv}")
        ax_t.text(0.01, 0.97, "\n".join(lines_txt), transform=ax_t.transAxes, va="top", fontsize=9,
                  bbox=dict(boxstyle="round", facecolor="#111827", edgecolor="#38bdf8", alpha=0.88), color="#f8fafc")
        fig.tight_layout()
        fig.canvas.draw_idle()

    draw_wf(wf)

    def on_click(event):
        if event.inaxes != ax_t or event.xdata is None:
            return
        slot = markers["next"]
        markers[slot] = event.xdata
        markers["next"] = "m2" if slot == "m1" else "m1"
        draw_wf(state["wf"])

    def on_key(event):
        if event.key == "r":
            state["wf"] = hw.capture_waveform(); print_stats(state["wf"]); draw_wf(state["wf"])
        elif event.key == "s":
            fn = f"dpos350p_capture_{int(time.time())}.csv"
            save_csv(state["wf"], fn); print(f"Saved {fn}")

    fig.canvas.mpl_connect("button_press_event", on_click)
    fig.canvas.mpl_connect("key_press_event", on_key)
    if live:
        timer = fig.canvas.new_timer(interval=350)
        def tick():
            try:
                state["wf"] = hw.capture_waveform(); draw_wf(state["wf"])
            except Exception as e:
                print(f"[live refresh skipped: {e}]")
        timer.add_callback(tick); timer.start()
    plt.show()


def main():
    ap = argparse.ArgumentParser(description="High-speed Linux CLI client for FNIRSI DPOS350P")
    ap.add_argument("--port", default=None, help="Override serial port (default: auto-detect VID 8888:2222)")
    ap.add_argument("--check", action="store_true", help="Verify live DPS1 connection & channel status")
    ap.add_argument("--screenshot", metavar="PNG", nargs="?", const="dpos350p_screen.png", help="Save 1022x600 PNG")
    ap.add_argument("--capture", metavar="CSV", nargs="?", const="dpos350p_wave.csv", help="Save calibrated CSV")
    ap.add_argument("--raw", action="store_true", help="Print raw DPW1 header metadata & Q6 sample summary")
    ap.add_argument("--plot", action="store_true", help="Single capture interactive Matplotlib plot with M1/M2 markers")
    ap.add_argument("--live", action="store_true", help="Live auto-refreshing Matplotlib plot with M1/M2 markers")
    args = ap.parse_args()
    if not any([args.check, args.screenshot, args.capture, args.raw, args.plot, args.live]):
        args.check = True

    hw = Dpos350pHardware(args.port)
    try:
        info = hw.ensure_connected()
        print(f"Connected to {info['port']}")
        if args.check:
            st = hw.get_state()
            print(f"PING OK | Model: {info['model']} | Base: {info['firmware_build']} | Module: {info['version']} | Caps: {info['capabilities']:#x}")
            print(f"Channels: CH1={'ON' if st['ch1_en'] else 'OFF'} ({st['ch1_v_per_div']:.4g} V/div), CH2={'ON' if st['ch2_en'] else 'OFF'} ({st['ch2_v_per_div']:.4g} V/div) | {'STOP' if st['stopped'] else 'RUN'}")
        if args.raw:
            import json
            wf = hw.capture_waveform()
            print(json.dumps(wf["raw_meta"], indent=2))
            print_stats(wf)
        if args.screenshot:
            png, ms = hw.capture_screen_bytes("PNG", consistent=True)
            pathlib.Path(args.screenshot).write_bytes(png)
            print(f"Saved 1022x600 screenshot to {args.screenshot} ({ms:.1f} ms)")
        if args.capture:
            wf = hw.capture_waveform()
            print_stats(wf)
            save_csv(wf, args.capture)
            print(f"Saved CSV to {args.capture}")
        if args.plot or args.live:
            open_interactive_plot(hw, live=args.live)
    finally:
        hw.close()


if __name__ == "__main__":
    main()
