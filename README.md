# OWON HDS200 MCP server and tooling

Lets you, and AI agents over [MCP](https://modelcontextprotocol.io), drive an OWON HDS200-series handheld oscilloscope, multimeter and signal generator over USB.
Tested on an **HDS242S, firmware V11.1.1**, on Linux. macOS uses direct USB access (see below), not yet tested with the scope.

![All 12 built-in generator waveforms, captured over USB](docs/waveform_gallery.png)

**What it does**
- **Scope:** settings, trigger, run/stop/single/autoset, 12 automatic measurements, waveform capture as JSON or a PNG plot.
- **Single-shot capture:** arms the trigger, waits for a one-off event, and returns the waveform.
- **Bode sweep:** measures frequency response with the built-in generator. With one probe, a saved loopback calibration gives about ±0.02 dB flatness up to about 8 MHz.
- **Multimeter:** function, range and readings; waits for auto-ranging to settle and detects overload.
- **Signal generator:** all 12 waveforms; every value is read back and anything the generator did not accept is reported.
- **Safety guard:** refuses SCPI commands known to crash or re-flash the firmware.

## Install
The scope's System > USB setting must be **HID**.
- **Linux:** your user needs access to `/dev/ttyUSB*`, which usually means the `dialout` group.
- **macOS:** nothing to set up. macOS has no driver for the scope, so it is driven directly over USB through libusb (`pyusb`). Without Nix, install libusb first (`brew install libusb`).

With Nix:
```
nix-shell            # uses shell.nix
```
Without Nix:
```
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
```

Register the server with Claude Code. Inside this repo `.mcp.json` does it for you (it uses nix-shell). Anywhere else:
```
claude mcp add owon-hds -- /path/to/python3 /path/to/owon-hds-mcp/mcp_server.py
```

## How the USB link works
- The scope enumerates as `5345:1234`, with one bulk IN and one bulk OUT endpoint. The scope's System > USB setting must be **HID**, not MSC.
- Linux binds it to **`/dev/ttyUSB0`** (the kernel's `usb-serial-simple` driver; any baud rate works), so you need membership in `dialout`, not root.
- macOS has no driver for it, so no serial device appears. `hds.UsbLink` reads and writes the bulk endpoints through libusb instead. The same fallback applies on Linux when there is no ttyUSB device.
- It speaks SCPI as plain text:
  - Send one command per write, with at least 10 ms between commands.
  - Text replies end in `\n`.
  - Waveform replies are a u32 LE length followed by the payload.
- The scope reports **no errors**. Every setter here reads the value back.
- Waveforms come from the screen record only: 600 bytes = 300 columns of (max, min) int8 pairs, 25 counts per division. Verified with a generator loopback (1 kHz: period 1.000 ms from the data, trigger at t=0).
- Conversion: `V = (raw - OFFSET) * V/div / 25`, with V/div at the probe tip, from `:CHn:SCALe?`.

## Safety guard (`hds._check`)
Some commands are known to hard-fault, wipe or re-flash the firmware, so the guard refuses them:
- branch queries such as `:MEAS?` or `:TRIG?`
- anything containing `#`, which enters firmware-download mode
- `:AUT…`, except `:AUToseton`, since it may start auto-calibration
- `:SECurity`, `:SERial`, `:DOWNload`, `:INTernal`, …
- `:DMM:MEAS <arg>`

## Usage
```
nix-shell                      # python + pyserial + mcp + matplotlib
python3 hdsctl.py info
python3 hdsctl.py settings
python3 hdsctl.py measure 1
python3 hdsctl.py capture 1 2 --csv wave.csv
python3 hdsctl.py plot 1 2 -o wave.png
python3 hdsctl.py dmm 5        # 5 readings
python3 hdsctl.py gen
python3 hdsctl.py bode-cal --ch 1     # probe directly on the generator output
python3 hdsctl.py bode 100 1e6 -n 20 --csv response.csv
python3 hdsctl.py scpi ':HORizontal:SCALe?'
```

## MCP server
`.mcp.json` registers `owon-hds` for Claude Code when it runs in this folder. It has 18 tools:
- `identify`, `set_mode` (OSC/DMM/AG)
- `scope_settings`, `configure_channel`, `set_timebase`, `set_trigger`, `run_control` (run/stop/single/autoset)
- `measure`, `capture_waveform` (JSON volts), `plot_waveform` (PNG)
- `single_capture`: arms a single-shot trigger, waits for an event, and returns the waveform and a plot.
- `bode_sweep`: frequency response using the built-in generator; returns a table and a plot (see below).
- `bode_calibrate`: one-probe loopback calibration, saved per channel and reused automatically by `bode_sweep`.
- `dmm_configure`, `dmm_read`
- `generator_state`, `generator_configure` (lists any value the generator did not accept under `warnings`)
- `scpi`: raw commands, through the safety guard

Set `HDS_PORT` to override port auto-detection: a serial device, or `usb` for direct USB access. By default the server looks for a ttyUSB device first and falls back to direct USB access. `hdsctl --port` takes the same values.

`python3 -m unittest test_usblink` tests the USB transport's buffering without a scope.

### Bode sweep wiring
- **One channel:** generator → circuit under test → CH1. Gain is relative to the set amplitude, and there is no phase.
- **Two channels:** generator → circuit input **and** CH2 (the reference); circuit output → CH1. Use `ref_channel=2` to get gain and phase.

Each point steps the sine frequency, picks a timebase showing about 3 cycles, and adjusts V/div until the trace fills the screen without clipping. Amplitude and phase come from a least-squares sine fit at the known frequency, so noise and harmonics are rejected. A point takes about 2 s. Scope and generator settings are saved first and restored afterwards.

### One-probe calibration
With one probe, gain is measured against the generator. The generator's real output, as seen through the probe, is not perfectly flat, so record it once:

1. Clip the probe directly onto the generator output, with no circuit in between.
2. Run `bode_calibrate`, or `python3 hdsctl.py bode-cal --ch 1`. It sweeps 40 points from 10 Hz to 25 MHz in about 80 s.
3. The result is saved to `~/.config/owon-hds/bode_cal_ch<N>.json`. Set `HDS_CAL_DIR` to change the location.

After that, one-channel sweeps on that channel divide by the measured loopback amplitude, interpolated in log-frequency, instead of the nominal amplitude.
- A different sweep amplitude is scaled linearly from the calibration amplitude.
- Frequencies outside the calibrated range fall back to the set amplitude, with a warning.
- Sweeps warn if the probe ×1/×10 setting or the channel differs from the calibration.
- Redo the calibration after changing the probe or its compensation.
- `use_calibration=false` (`--no-cal` on the CLI) skips it.

Check on the same loopback, at frequencies off the calibration grid:

| | 17 Hz – 2.8 MHz | 7.7 MHz | 21 MHz |
|---|---|---|---|
| calibrated | within ±0.01 dB | +0.02 dB | +0.37 dB |
| uncalibrated | +0.09 to +0.27 dB | −0.66 dB | +1.18 dB |

The 21 MHz residual comes from interpolating where the response changes quickly. For accuracy above 10 MHz, calibrate with more points (`points=80`).

![Calibrated one-probe loopback sweep](docs/example_bode_calibrated.png)

The uncalibrated generator→CH1 loopback with the 10X probe is flat within ±0.2 dB from 100 Hz to 5 MHz, −0.9 dB at 11 MHz and +1.3 dB at 25 MHz (the generator's sine limit).

## Verified on HDS242S V11.1.1 (generator → CH1 loopback)
- **Trigger:** rising and falling edges at ±0.5 V lock at t=0, and negative levels work.
  - Horizontal offset moves the trigger point; `t=0` in captures stays on the trigger.
  - NORMal works. SINGle → `STOP` once triggered, `READy` while waiting. `:RUNNing RUN` does not re-arm a finished single shot.
- **CH2** checked the same way (probe moved to CH2): settings, trigger source CH2, edges, coupling, single shot and Bode all behave like CH1.
- **Coupling:** AC/DC/GND. **Acquisition:** PEAK and 8K memory (8K doubles the sample rate). `:CHn:BANDwidth ON|OFF` (20 MHz limit) works.
- **Roll mode** (≥100 ms/div): status `SCAN`, same 600-byte format.
- **Autoset** (`:AUToseton 1`) takes about 7.5 s. Channels with no signal are turned off.
- **Measurements:** time items are in seconds. They read 0 when less than a full cycle, or an edge too fast to resolve, is on screen.
- **Generator:**
  - All 12 waveforms. The PDF's `StairDn` is `StairD` in firmware; the driver maps it.
  - Duty cycle (`:FUNCtion:DTYCycle`), high/low and ramp symmetry all work. Values are rounded to 10 mV.
  - Out-of-range frequencies are *sometimes* clamped (30 MHz sine → 25 MHz) and sometimes reverted; impossible amplitudes are reverted. Read-back is checked either way.
  - The output stays on when you change modes. `:FUNCtion:LOAD?` returns `INF`.
- **Settling:** a capture or measurement right after a setting change can show the previous frame. The driver waits at least 1 s, or two screen sweeps, after any change.

![Single-shot capture of the generator switching on](docs/example_single_capture.png)

## Known quirks
- **Multimeter overload:** `:DMM:MEAS?` returns `0.0` for overload (OL) as well as for a real zero. `dmm_read` reports `overload: true` when that happens on the top resistance or capacitance range. In diode and continuity mode it cannot tell the two apart.
- **Multimeter timing:**
  - Switching function takes about 0.6 s, and the read-back is stale or mixed meanwhile. `dmm_configure` polls until it matches.
  - Auto-ranging steps about every 0.4 s; open-lead resistance takes about 3 s to reach 100 MΩ. `dmm_read` waits for the range to settle.
- **Auto-range query:** `:DMM:AUTo?` echoes the range text, so you can't query whether auto-range is on.
- **Generator output:** selecting a generator waveform switches the output **on**. The output also stays on when you change modes.
- **Generator limits:** the output must stay within ±2.5 V (|offset| + amplitude/2 ≤ 2.5 V, into high-Z). Amplitude can be 0.02–5 Vpp.
- **Restarting after a single shot:** a finished single shot stays in SINGLE sweep. `run_control('run')` switches it back to AUTO, otherwise the next trigger stops the scope again.
- **Frozen frames:** while the scope is stopped, measurements come from the frozen last frame. `measure` adds a note when that's the case.
- **Settings aren't saved:** changes made over SCPI aren't saved until the scope saves them itself.
- **Mode switching:** `:MODe OSC|DMM|AG` switches screens. It is undocumented but works on V11.1.1.
- **No screenshots or full record:** neither is available over USB in HID mode. The USB mass-storage (MSC) mode only exposes files saved on the scope, and it disables remote control.

## Sources
- OWON's *HDS200 Series SCPI Protocol* PDF.
- Corrections from firmware reverse engineering and other projects:
  - github.com/FromAtotheZ/OpenHDS
  - github.com/jlpoltrack/FreeHDS
  - github.com/linux4life798/owon-hds200-capture
  - github.com/seritools/owowon
