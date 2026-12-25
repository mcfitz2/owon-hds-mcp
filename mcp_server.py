"""MCP server exposing the OWON HDS200 scope/DMM/AWG to AI agents (stdio transport)."""
from __future__ import annotations

import io
import os
import statistics
from typing import Literal

from mcp.server.mcpserver import Image, MCPServer

from hds import HDS, UnsafeCommand, load_calibration

mcp = MCPServer(
    "owon-hds",
    instructions=(
        "Controls an OWON HDS200-series handheld oscilloscope + multimeter + signal generator over USB. "
        "The instrument has three modes (OSC, DMM, AG); scope waveforms and the DMM reading only update "
        "for the active mode. It never reports errors: every setter returns the read-back value, check it. "
        "Generator output drives real hardware; ask before enabling it on a connected circuit."
    ),
)

_dev: HDS | None = None


def dev() -> HDS:
    global _dev
    if _dev is None:
        _dev = HDS(os.environ.get("HDS_PORT"))
    return _dev


@mcp.tool()
def identify() -> dict:
    """Model, serial, firmware, serial port and current mode (OSC/DMM/AG)."""
    return dev().idn() | {"mode": dev().mode()}


@mcp.tool()
def set_mode(mode: Literal["OSC", "DMM", "AG"]) -> str:
    """Switch the instrument between oscilloscope, multimeter and signal-generator screens."""
    return dev().set_mode(mode)


@mcp.tool()
def scope_settings() -> dict:
    """All scope settings: run state, timebase, trigger, and per-channel scale/offset/coupling/probe."""
    return dev().scope_settings()


@mcp.tool()
def configure_channel(channel: Literal[1, 2], display: bool | None = None,
                      coupling: Literal["AC", "DC", "GND"] | None = None,
                      probe: Literal["1X", "10X", "100X", "1000X", "10000X"] | None = None,
                      volts_per_div: float | None = None, offset_div: float | None = None) -> dict:
    """Set a scope channel. volts_per_div is at the probe tip (1-2-5 steps, rounds up).
    offset_div moves the zero line in divisions (+-4 on screen)."""
    return dev().configure_channel(channel, display=display, coupling=coupling, probe=probe,
                                   volts_per_div=volts_per_div, offset_div=offset_div)


@mcp.tool()
def set_timebase(seconds_per_div: float, offset_div: float | None = None) -> dict:
    """Set horizontal scale (1-2-5 steps, 5 ns..1000 s per div) and optional trigger offset in divisions."""
    return dev().set_timebase(seconds_per_div, offset_div)


@mcp.tool()
def set_trigger(source: Literal["CH1", "CH2"] | None = None, edge: Literal["RISE", "FALL"] | None = None,
                level_v: float | None = None, sweep: Literal["AUTO", "NORMal", "SINGle"] | None = None,
                coupling: Literal["AC", "DC"] | None = None) -> dict:
    """Configure the edge trigger. sweep=SINGle arms a single shot."""
    return dev().set_trigger(source=source, edge=edge, level_v=level_v, sweep=sweep, coupling=coupling)


@mcp.tool()
def run_control(action: Literal["run", "stop", "single", "autoset"]) -> dict:
    """Run/stop acquisition, arm a single shot (use single_capture to also wait for it), or autoset
    (takes ~8 s and rescales everything; channels with no signal may be turned off)."""
    d = dev()
    if action == "autoset":
        return d.autoset()
    if action == "run" and d.query(":TRIGger:SWEep?").upper().startswith("SING"):
        d.write(":TRIGger:SWEep AUTo")   # otherwise the next trigger stops it again
    {"run": d.run, "stop": d.stop, "single": d.single}[action]()
    return {"running": d.query(":RUNNing?"), "trigger_status": d.query(":TRIGger:STATus?")}


@mcp.tool()
def measure(channel: Literal[1, 2], items: list[str] | None = None) -> dict:
    """Scope automatic measurements in SI units. items from: MAX MIN PKPK VAMP AVERage RMS PERiod
    FREQuency RTime FTime PWIDth NWIDth (default: all). 0.0 can mean 'no valid signal'."""
    out = dev().measure(channel, items)
    if dev().query(":RUNNing?").upper() == "STOP":
        out["note"] = "scope is STOPPED: values are from the frozen last frame; run_control('run') for live readings"
    return out


@mcp.tool()
def capture_waveform(channels: list[int] | None = None, max_points: int = 300) -> dict:
    """Capture the on-screen waveform(s). Returns time step, stats, and (decimated) volts per channel.
    Data is the screen record only (~300-600 points across 12 divisions)."""
    cap = dev().capture(tuple(channels) if channels else None)
    out = {"timebase_s_per_div": cap.timebase, "sample_rate": cap.sample_rate,
           "trigger": cap.header.get("Trig"), "run_status": cap.header.get("RUNSTATUS"), "channels": {}}
    for name, tr in cap.traces.items():
        step = max(1, len(tr.volts) // max_points)
        v = tr.volts
        out["channels"][name] = {
            "volts_per_div": tr.volts_per_div, "points": len(v), "dt_s": tr.dt * step, "t0_s": tr.t0,
            "min_v": min(tr.volts_min), "max_v": max(tr.volts_max), "mean_v": statistics.fmean(v),
            "clipped": any(abs(r - tr.offset_counts) >= 100 for r in tr.raw),
            "hw_frequency_hz": next((c.get("FREQUENCE") for c in cap.header["CHANNEL"] if c["NAME"] == name), None),
            "volts": [round(x, 5) for x in v[::step]],
        }
    return out


def _plt():
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    return plt


def _png(fig) -> Image:
    buf = io.BytesIO()
    fig.tight_layout()
    fig.savefig(buf, format="png")
    _plt().close(fig)
    return Image(data=buf.getvalue(), format="png")


def _plot_capture(cap, title_extra: str = "") -> Image:
    plt = _plt()
    fig, ax = plt.subplots(figsize=(9, 4.5), dpi=100)
    for name, tr in cap.traces.items():
        ax.plot([t * 1e3 for t in tr.times], tr.volts, label=f"{name} ({tr.volts_per_div:g} V/div)", lw=1)
    ax.axvline(0, color="grey", lw=0.6, ls="--")
    ax.set_xlabel("time from trigger (ms)")
    ax.set_ylabel("V")
    ax.grid(alpha=0.3)
    ax.legend()
    ax.set_title(f"{cap.timebase:g} s/div, {cap.sample_rate}{title_extra}")
    return _png(fig)


@mcp.tool()
def plot_waveform(channels: list[int] | None = None) -> Image:
    """Capture the on-screen waveform(s) and return a PNG plot (volts vs time)."""
    return _plot_capture(dev().capture(tuple(channels) if channels else None))


@mcp.tool()
def bode_calibrate(channel: Literal[1, 2] = 1, f_start_hz: float = 10.0, f_stop_hz: float = 25e6,
                   points: int = 40, amplitude_vpp: float = 2.0) -> dict:
    """Record a loopback calibration for one-probe Bode sweeps. Wiring: probe on `channel` clipped
    DIRECTLY onto the generator output (no circuit). Takes ~2 s per point. Saved per channel and reused
    automatically by bode_sweep; redo it if you change the probe, its x1/x10 setting or compensation."""
    cal = dev().bode_calibrate(f_start_hz, f_stop_hz, points, amplitude_vpp, channel)
    vs = cal["vpp"]
    return {"saved_to": cal["path"], "channel": channel, "probe": cal["probe"], "points": len(vs),
            "freq_range_hz": [cal["freq_hz"][0], cal["freq_hz"][-1]],
            "loopback_vpp_min_max": [min(vs), max(vs)], "set_vpp": amplitude_vpp,
            "warnings": cal["warnings"]}


@mcp.tool()
def dmm_configure(function: Literal["VDC", "VAC", "ADC", "AAC", "RES", "DIODE", "CONT", "CAP"] | None = None,
                  range: str | None = None) -> dict:
    """Select multimeter function and range ('AUTO', or e.g. '200mV', '2V', '20V', '200V', '1000V', '200mA', '10A').
    The instrument must be in DMM mode (set_mode('DMM')). Check the leads are in the right jacks for current."""
    return dev().dmm_configure(function, range)


@mcp.tool()
def dmm_read(samples: int = 1, interval_s: float = 0.3) -> dict:
    """Read the multimeter (SI units: V, A, ohm, F). samples>1 returns mean/min/max."""
    return dev().dmm_read(samples, interval_s) | {"state": dev().dmm_state()}


@mcp.tool()
def generator_state() -> dict:
    """Signal generator settings and whether the output is on."""
    return dev().gen_state()


@mcp.tool()
def generator_configure(waveform: str | None = None, frequency_hz: float | None = None,
                        amplitude_vpp: float | None = None, offset_v: float | None = None,
                        high_v: float | None = None, low_v: float | None = None,
                        duty_pct: float | None = None, symmetry_pct: float | None = None,
                        output: bool | None = None) -> dict:
    """Configure the built-in generator (into high-Z). waveform: SINE SQUare RAMP PULSe AmpALT AttALT
    StairD StairUD StairUp Besselj Bessely Sinc. duty_pct applies to SQUare/PULSe, symmetry_pct to RAMP.
    high_v/low_v are an alternative to amplitude/offset. WARNING: choosing a waveform switches the
    output ON. Limits: sine 25 MHz, square/pulse 5 MHz, ramp 1 MHz. Anything the generator did not
    accept (clamped or reverted) is listed in 'warnings'."""
    return dev().gen_configure(waveform=waveform, frequency_hz=frequency_hz, amplitude_vpp=amplitude_vpp,
                               offset_v=offset_v, high_v=high_v, low_v=low_v, duty_pct=duty_pct,
                               symmetry_pct=symmetry_pct, output=output)


@mcp.tool()
def single_capture(timeout_s: float = 10.0, channels: list[int] | None = None,
                   source: Literal["CH1", "CH2"] | None = None, edge: Literal["RISE", "FALL"] | None = None,
                   level_v: float | None = None, plot: bool = True) -> list:
    """Arm a single-shot trigger, wait up to timeout_s for an event (e.g. a power-on glitch), and return
    the captured waveform stats (+ a PNG plot). Trigger settings are optional overrides. If nothing
    triggers, the scope is left armed and waiting. t=0 is the trigger point; data left of it is pre-trigger."""
    r = dev().single_capture(timeout_s, tuple(channels) if channels else None,
                             source=source, edge=edge, level_v=level_v)
    if not r["triggered"]:
        return [{"triggered": False, "status": r["status"], "waited_s": timeout_s,
                 "note": "still armed; call again, run_control('run') to cancel, or adjust level/edge"}]
    cap = r["capture"]
    info = {"triggered": True, "after_s": r["after_s"], "timebase_s_per_div": cap.timebase, "channels": {}}
    for name, tr in cap.traces.items():
        info["channels"][name] = {"volts_per_div": tr.volts_per_div, "dt_s": tr.dt, "t0_s": tr.t0,
                                  "min_v": min(tr.volts_min), "max_v": max(tr.volts_max),
                                  "volts": [round(x, 5) for x in tr.volts]}
    return [info, _plot_capture(cap, " (single shot)")] if plot else [info]


@mcp.tool()
def bode_sweep(f_start_hz: float, f_stop_hz: float, points: int = 20, amplitude_vpp: float = 2.0,
               dut_channel: Literal[1, 2] = 1, ref_channel: Literal[1, 2] | None = None,
               use_calibration: bool = True, plot: bool = True) -> list:
    """Frequency-response (Bode) sweep with the built-in generator: log-spaced sine steps, timebase and
    V/div auto-adjusted per step, amplitude/phase from a sine fit. Wiring:
    - one channel: generator -> DUT -> dut_channel; no phase. Gain is relative to the saved loopback
      calibration for that channel if one exists (see bode_calibrate) and use_calibration is true,
      otherwise to the generator's set amplitude (good to ~0.2 dB below 5 MHz, ~1 dB worse above).
    - two channels: generator -> DUT input AND ref_channel; DUT output -> dut_channel. Gain = out/in, phase in degrees.
    Takes ~2-3 s per point. Turns the generator output ON; all scope and generator settings are restored afterwards.
    Generator sine tops out at 25 MHz; probe/scope bandwidth limits the high end."""
    import math
    cal = load_calibration(dut_channel) if (use_calibration and ref_channel is None) else None
    rows = dev().bode(f_start_hz, f_stop_hz, points, amplitude_vpp, dut_channel, ref_channel, calibration=cal)
    if ref_channel is not None:
        reference = f"CH{ref_channel} (measured input)"
    elif cal:
        reference = (f"loopback calibration {cal['created']} ({cal['freq_hz'][0]:g}-{cal['freq_hz'][-1]:g} Hz, "
                     f"probe {cal['probe']})")
    else:
        reference = f"generator set amplitude {amplitude_vpp} Vpp" + (
            " (calibration not used)" if not use_calibration
            else f" (no calibration for CH{dut_channel}; run bode_calibrate)")
    out = [{"reference": reference, "points": rows}]
    if plot:
        plt = _plt()
        two = ref_channel is not None
        fig, axes = plt.subplots(2 if two else 1, 1, figsize=(9, 6 if two else 4), dpi=100, sharex=True, squeeze=False)
        f = [r["freq_hz"] for r in rows]
        axes[0][0].semilogx(f, [r["gain_db"] if r["gain_db"] is not None else math.nan for r in rows], "o-", ms=3)
        axes[0][0].set_ylabel("gain (dB)")
        lo, hi = axes[0][0].get_ylim()
        mid = (lo + hi) / 2
        if hi - lo < 6:     # don't let a 0.5 dB wobble fill the whole plot
            axes[0][0].set_ylim(mid - 3, mid + 3)
        axes[0][0].grid(alpha=0.3, which="both")
        if two:
            axes[1][0].semilogx(f, [r["phase_deg"] for r in rows], "o-", ms=3, color="C1")
            axes[1][0].set_ylabel("phase (deg)")
            axes[1][0].grid(alpha=0.3, which="both")
        axes[-1][0].set_xlabel("frequency (Hz)")
        axes[0][0].set_title(f"Bode: CH{dut_channel}" + (f" / CH{ref_channel}" if two else (" vs loopback calibration" if cal else f" vs {amplitude_vpp} Vpp set")))
        out.append(_png(fig))
    return out


@mcp.tool()
def scpi(command: str) -> str:
    """Send a raw SCPI command (queries end in '?'). Dangerous commands (calibration, flash, '#',
    branch queries that crash the firmware) are refused. Returns the reply or 'OK'."""
    try:
        if command.strip().endswith("?"):
            return dev().query(command)
        dev().write(command)
        return "OK (no error reporting on this instrument; query the setting to confirm)"
    except UnsafeCommand as e:
        return f"REFUSED: {e}"


if __name__ == "__main__":
    mcp.run()
