#!/usr/bin/env python3
"""CLI for the OWON HDS200 scope.

  hdsctl.py info | settings | mode [OSC|DMM|AG] | dmm [N] | gen
  hdsctl.py measure CH | capture [CH..] [--csv FILE] | plot [CH..] -o out.png
  hdsctl.py bode-cal [--ch 1]          (probe directly on the generator output)
  hdsctl.py bode F_START F_STOP [-n 20] [--ref 2] [--csv out.csv]
  hdsctl.py scpi ':CMD?' [...]
"""
import argparse
import csv
import json
import sys

from hds import HDS


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("info")
    sub.add_parser("settings")
    m = sub.add_parser("mode"); m.add_argument("mode", nargs="?")
    d = sub.add_parser("dmm"); d.add_argument("samples", nargs="?", type=int, default=1)
    sub.add_parser("gen")
    me = sub.add_parser("measure"); me.add_argument("ch", type=int)
    c = sub.add_parser("capture"); c.add_argument("ch", nargs="*", type=int); c.add_argument("--csv")
    p = sub.add_parser("plot"); p.add_argument("ch", nargs="*", type=int); p.add_argument("-o", default="waveform.png")
    b = sub.add_parser("bode", help="one/two-channel frequency response (uses saved calibration)")
    b.add_argument("f_start", type=float); b.add_argument("f_stop", type=float)
    b.add_argument("-n", "--points", type=int, default=20); b.add_argument("-a", "--amplitude", type=float, default=2.0)
    b.add_argument("--ch", type=int, default=1); b.add_argument("--ref", type=int)
    b.add_argument("--no-cal", action="store_true"); b.add_argument("--csv")
    bc = sub.add_parser("bode-cal", help="loopback calibration: probe directly on the generator output")
    bc.add_argument("--ch", type=int, default=1); bc.add_argument("-n", "--points", type=int, default=40)
    bc.add_argument("--f-start", type=float, default=10.0); bc.add_argument("--f-stop", type=float, default=25e6)
    bc.add_argument("-a", "--amplitude", type=float, default=2.0)
    s = sub.add_parser("scpi"); s.add_argument("commands", nargs="+")
    a = ap.parse_args(argv)

    out = lambda x: print(json.dumps(x, indent=2))
    with HDS(a.port) as h:
        if a.cmd == "info":
            out(h.idn() | {"mode": h.mode()})
        elif a.cmd == "settings":
            out(h.scope_settings())
        elif a.cmd == "mode":
            print(h.set_mode(a.mode) if a.mode else h.mode())
        elif a.cmd == "dmm":
            out(h.dmm_read(a.samples) | h.dmm_state())
        elif a.cmd == "gen":
            out(h.gen_state())
        elif a.cmd == "measure":
            out(h.measure(a.ch))
        elif a.cmd in ("capture", "plot"):
            cap = h.capture(tuple(a.ch) or None)
            if a.cmd == "plot":
                import matplotlib; matplotlib.use("Agg"); import matplotlib.pyplot as plt
                fig, ax = plt.subplots(figsize=(10, 5))
                for n, tr in cap.traces.items():
                    ax.plot([t * 1e3 for t in tr.times], tr.volts, label=n, lw=1)
                ax.set_xlabel("ms"); ax.set_ylabel("V"); ax.grid(alpha=.3); ax.legend()
                fig.savefig(a.o, dpi=110, bbox_inches="tight"); print(a.o)
            elif a.csv:
                names = list(cap.traces)
                with open(a.csv, "w", newline="") as f:
                    w = csv.writer(f); w.writerow(["t_s"] + [f"{n}_V" for n in names])
                    tr0 = cap.traces[names[0]]
                    for i, t in enumerate(tr0.times):
                        w.writerow([f"{t:.9g}"] + [f"{cap.traces[n].volts[i]:.5g}" for n in names])
                print(a.csv)
            else:
                out({n: {"dt": tr.dt, "t0": tr.t0, "vdiv": tr.volts_per_div, "offset": tr.offset_counts,
                         "raw": tr.raw} for n, tr in cap.traces.items()} | {"header": cap.header})
        elif a.cmd == "bode-cal":
            cal = h.bode_calibrate(a.f_start, a.f_stop, a.points, a.amplitude, a.ch)
            print(f"saved {cal['path']}: {len(cal['vpp'])} points, loopback {min(cal['vpp']):.4f}-{max(cal['vpp']):.4f} Vpp")
            for w in cal["warnings"]:
                print("warning:", w)
        elif a.cmd == "bode":
            from hds import load_calibration
            cal = None if (a.no_cal or a.ref) else load_calibration(a.ch)
            print("reference:", f"CH{a.ref}" if a.ref else (cal["path"] if cal else "generator set amplitude"), file=sys.stderr)
            rows = h.bode(a.f_start, a.f_stop, a.points, a.amplitude, a.ch, a.ref, calibration=cal)
            if a.csv:
                keys = sorted({k for r in rows for k in r if k != "warnings"})
                with open(a.csv, "w", newline="") as f:
                    w = csv.DictWriter(f, keys, extrasaction="ignore"); w.writeheader(); w.writerows(rows)
                print(a.csv)
            for r in rows:
                print(f"{r['freq_hz']:>12.6g} Hz  {r['gain_db'] if r['gain_db'] is not None else float('nan'):+8.3f} dB"
                      + (f"  {r['phase_deg']:+7.2f} deg" if "phase_deg" in r else "")
                      + (f"   ! {'; '.join(r['warnings'])}" if r.get("warnings") else ""))
        elif a.cmd == "scpi":
            for c in a.commands:
                print(c, "->", h.query(c) if c.endswith("?") else (h.write(c) or "sent"))


if __name__ == "__main__":
    sys.exit(main())
