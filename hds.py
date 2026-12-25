"""Driver for the OWON HDS200-series handheld scope/DMM/AWG (tested: HDS242S, fw V11.1.1).

Transport: the scope enumerates as USB 5345:1234 with one bulk IN and one bulk OUT
endpoint, and SCPI is plain write/read on them. Linux binds it to a ttyUSB serial
device (usb-serial-simple), so there it is /dev/ttyUSB*; baud is ignored. macOS
has no driver for it, so there the endpoints are used directly through libusb
(pyusb, `UsbLink`). Without a ttyUSB device the same happens on Linux.

Protocol quirks (see README.md for sources):
  * one command per write, >=10 ms between commands, no error reporting
  * text replies end in '\n'; waveform replies are <u32 LE length><payload>
  * some commands crash or reconfigure the instrument -> guarded in `_check`
"""
from __future__ import annotations

import glob
import json
import os
import re
import struct
import threading
import time
from dataclasses import dataclass, field

import serial

# ---------------------------------------------------------------- safety ----
# Prefixes that touch calibration/factory data/flash or are known to crash.
_FORBIDDEN_PREFIXES = (
    ":SEC", ":SELF", ":SERIAL", ":DOWN", ":PRAC", ":VIDEO", ":VOLFULL", ":INT",
    "STARTCLC", "CLCG", "DMM",
)
# Branch nodes / set-only nodes that hard-fault the firmware when queried.
_CRASH_QUERIES = {":MEAS?", ":MEASUREMENT?", ":TRIG?", ":TRIGGER?", ":AUTOSETON?",
                  ":AUT?", ":DMM?", ":HOR?", ":HORIZONTAL?",
                  ":CH1?", ":CH2?", ":ACQ?", ":ACQUIRE?", ":DATA?"}


class UnsafeCommand(ValueError):
    pass


def _check(cmd: str) -> None:
    c = cmd.strip().upper()
    if "#" in c:
        raise UnsafeCommand("'#' switches the scope into firmware-download mode")
    if c.startswith(":AUT") and not c.startswith(":AUTOSETON"):
        raise UnsafeCommand(":AUT... may start auto-calibration; use ':AUToseton 1' for autoset")
    if any(c.startswith(p) for p in _FORBIDDEN_PREFIXES):
        raise UnsafeCommand(f"{cmd!r} touches calibration/factory/flash state")
    if c.replace(" ", "") in _CRASH_QUERIES:
        raise UnsafeCommand(f"querying branch node {cmd!r} crashes the firmware")
    if re.match(r"^:DMM:MEAS\s+\S", c):
        raise UnsafeCommand(":DMM:MEAS is query-only; sending a value crashes the firmware")
    if not 3 <= len(c) <= 35 or any(not (0x20 <= ord(ch) <= 0x7A) for ch in cmd.strip()):
        raise UnsafeCommand("commands must be 3-35 printable ASCII chars (0x20-0x7A)")


# ---------------------------------------------------------------- parsing ---
_SI = {"p": 1e-12, "n": 1e-9, "u": 1e-6, "µ": 1e-6, "m": 1e-3, "": 1.0, "k": 1e3, "K": 1e3, "M": 1e6, "G": 1e9}


def parse_value(s: str) -> float:
    """Parse '1e+00', '1.00 V', '200mV', '500us', '1.0ms', '250KSa/s', '<1.2e-3'."""
    s = s.strip().lstrip("<>").replace(" ", "")
    try:
        return float(s)
    except ValueError:
        pass
    m = re.match(r"^([-+]?[\d.]+(?:[eE][-+]?\d+)?)([pnuµmkKMG]?)", s)
    if not m:
        raise ValueError(f"cannot parse {s!r}")
    return float(m.group(1)) * _SI[m.group(2)]


def format_timebase(seconds: float) -> str:
    """Seconds -> the scope's timebase token ('500us', '2.0ms', '1.0s'). Units must be lower case."""
    for unit, mult in (("ns", 1e-9), ("us", 1e-6), ("ms", 1e-3), ("s", 1.0)):
        v = seconds / mult
        if v < 1000 - 1e-9 or unit == "s":
            v = round(v, 6)
            return (f"{v:.1f}" if v < 10 else f"{v:g}") + unit
    raise AssertionError


def format_volts(v: float) -> str:
    return f"{v * 1000:g}mV" if abs(v) < 1 else f"{v:g}V"


# ---------------------------------------------------------------- data ------
@dataclass
class Trace:
    channel: str
    volts_per_div: float
    offset_counts: float
    raw: list[int]
    dt: float               # seconds between points
    t0: float               # time of first point relative to trigger
    volts: list[float] = field(default_factory=list)       # per screen column (mean of max/min)
    volts_max: list[float] = field(default_factory=list)   # envelope, same length as volts
    volts_min: list[float] = field(default_factory=list)

    @property
    def times(self) -> list[float]:
        return [self.t0 + i * self.dt for i in range(len(self.volts))]


@dataclass
class Capture:
    header: dict
    timebase: float
    sample_rate: str
    traces: dict[str, Trace]


# ------------------------------------------------------------- transport ----
VID, PID = 0x5345, 0x1234


class UsbLink:
    """The scope's bulk endpoints through libusb, with the subset of the
    serial.Serial interface that HDS uses: write, read, flush,
    reset_input_buffer, close, port.

    A bulk read returns at most one transfer, which can be longer than asked
    for, so the rest is kept for the next read() (serial.Serial's own buffer
    does this on Linux)."""

    CHUNK = 16384           # bytes per bulk read; a multiple of any max packet size
    DRAIN_MS = 5            # reset_input_buffer: wait this long for stale data
    DRAIN_MAX = 64          # ... at most this many transfers

    def __init__(self, ep_in, ep_out, timeout: float = 0.05, port: str = "usb",
                 dispose=None, timeout_error: type[Exception] | None = None):
        self.ep_in = ep_in
        self.ep_out = ep_out
        self.port = port
        self._ms = max(1, int(timeout * 1000))
        self._buf = bytearray()
        self._dispose = dispose
        if timeout_error is None:
            import usb.core
            timeout_error = usb.core.USBTimeoutError
        self._timeout_error = timeout_error

    @classmethod
    def open(cls, timeout: float = 0.05) -> "UsbLink":
        try:
            import usb.core
            import usb.util
        except ImportError as e:
            raise RuntimeError("OWON HDS scope not found as a serial device, and pyusb "
                               "(for direct USB access) is not installed") from e
        dev = usb.core.find(idVendor=VID, idProduct=PID)
        if dev is None:
            raise RuntimeError("OWON HDS scope (USB 5345:1234) not found; "
                               "is it plugged in and set to USB=HID?")
        try:
            if dev.is_kernel_driver_active(0):      # Linux: usb-serial-simple
                dev.detach_kernel_driver(0)
        except (NotImplementedError, usb.core.USBError):
            pass                                    # macOS and Windows: no kernel driver
        try:
            cfg = dev.get_active_configuration()
        except usb.core.USBError:
            cfg = None
        if cfg is None:
            dev.set_configuration()
            cfg = dev.get_active_configuration()
        intf = cfg[(0, 0)]
        usb.util.claim_interface(dev, intf.bInterfaceNumber)

        def bulk(direction):
            return usb.util.find_descriptor(
                intf, custom_match=lambda e:
                usb.util.endpoint_direction(e.bEndpointAddress) == direction
                and usb.util.endpoint_type(e.bmAttributes) == usb.util.ENDPOINT_TYPE_BULK)

        ep_in, ep_out = bulk(usb.util.ENDPOINT_IN), bulk(usb.util.ENDPOINT_OUT)
        if ep_in is None or ep_out is None:
            usb.util.dispose_resources(dev)
            raise RuntimeError("OWON HDS scope: no bulk IN/OUT endpoint on interface 0")
        return cls(ep_in, ep_out, timeout,
                   port=f"usb:{dev.bus}:{dev.address}",
                   dispose=lambda: usb.util.dispose_resources(dev),
                   timeout_error=usb.core.USBTimeoutError)

    def _fill(self, ms: int) -> bool:
        try:
            data = self.ep_in.read(self.CHUNK, timeout=ms)
        except self._timeout_error:
            return False
        self._buf += bytes(data)
        return len(data) > 0

    def read(self, n: int) -> bytes:
        """Up to n bytes; b"" when nothing arrives within the timeout."""
        if not self._buf:
            self._fill(self._ms)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def write(self, data: bytes) -> int:
        return self.ep_out.write(data, timeout=1000)

    def flush(self) -> None:
        pass                                        # bulk writes are synchronous

    def reset_input_buffer(self) -> None:
        self._buf.clear()
        for _ in range(self.DRAIN_MAX):
            if not self._fill(self.DRAIN_MS):
                break
            self._buf.clear()

    def close(self) -> None:
        if self._dispose:
            self._dispose()
            self._dispose = None


# ---------------------------------------------------------------- driver ----
class HDS:
    MIN_GAP = 0.02          # s between commands (HDS-Studio uses 20 ms)
    COUNTS_PER_DIV = 25
    H_DIVS = 12

    def __init__(self, port: str | None = None, timeout: float = 1.5):
        """port: a serial device, "usb" for direct USB access, or None to look
        for a ttyUSB device first and fall back to direct USB access."""
        self.ser = self.open_link(port)
        self.port = self.ser.port
        self.timeout = timeout
        self._last = 0.0
        self._changed = 0.0     # time of the last setting change (any write)
        self._lock = threading.RLock()

    @staticmethod
    def open_link(port: str | None):
        if port == "usb":
            return UsbLink.open()
        if port:
            return serial.Serial(port, 115200, timeout=0.05)
        try:
            return serial.Serial(HDS.find_port(), 115200, timeout=0.05)
        except RuntimeError:
            return UsbLink.open()

    @staticmethod
    def find_port() -> str:
        """The scope's ttyUSB device (Linux); RuntimeError when there is none."""
        for dev in sorted(glob.glob("/dev/ttyUSB*") + glob.glob("/dev/ttyACM*")):
            name = dev.rsplit("/", 1)[1]
            try:
                with open(f"/sys/class/tty/{name}/device/../uevent") as f:
                    if "PRODUCT=5345/1234" in f.read():
                        return dev
            except OSError:
                continue
        raise RuntimeError("OWON HDS scope (USB 5345:1234) not found; is it plugged in and set to USB=HID?")

    def close(self):
        self.ser.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    # -- low level --
    def _send(self, cmd: str, safe: bool = True):
        if safe:
            _check(cmd)
        wait = self.MIN_GAP - (time.monotonic() - self._last)
        if wait > 0:
            time.sleep(wait)
        self.ser.reset_input_buffer()
        self.ser.write(cmd.strip().encode("ascii") + b"\n")
        self.ser.flush()
        self._last = time.monotonic()

    def _read(self, n: int | None, timeout: float) -> bytes:
        """Read n bytes, or until '\n' if n is None."""
        buf = bytearray()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            chunk = self.ser.read(4096 if n is None else max(1, n - len(buf)))
            if chunk:
                buf += chunk
                deadline = time.monotonic() + timeout
                if (n is None and buf.endswith(b"\n")) or (n is not None and len(buf) >= n):
                    break
        self._last = time.monotonic()
        return bytes(buf)

    def write(self, cmd: str, safe: bool = True) -> None:
        with self._lock:
            self._send(cmd, safe)
            self._changed = time.monotonic()

    def wait_fresh(self, timebase_s: float | None = None, minimum: float = 1.0) -> None:
        """After a setting change the screen (and measurements) can still show an old frame.
        Wait until >= `minimum` s and two full screen sweeps have passed since the last change."""
        if timebase_s is None:
            timebase_s = parse_value(self.query(":HORizontal:SCALe?"))
        need = max(minimum, 2 * self.H_DIVS * timebase_s)
        if need > 15:            # roll mode: don't block forever
            need = 15
        left = self._changed + need - time.monotonic()
        if left > 0:
            time.sleep(left)

    def query(self, cmd: str, timeout: float | None = None, safe: bool = True) -> str:
        with self._lock:
            self._send(cmd, safe)
            return self._read(None, timeout or self.timeout).decode("utf-8", "replace").strip()

    def query_binary(self, cmd: str) -> bytes:
        with self._lock:
            self._send(cmd)
            head = self._read(4, self.timeout)
            if len(head) < 4:
                raise TimeoutError(f"no reply to {cmd}")
            (length,) = struct.unpack("<I", head)
            data = self._read(length, self.timeout)
            if len(data) < length:
                raise TimeoutError(f"{cmd}: got {len(data)}/{length} bytes")
            return data

    def set_and_verify(self, cmd: str, query: str) -> str:
        """The scope never reports errors, so read the setting back."""
        self.write(cmd)
        return self.query(query)

    # -- general --
    def idn(self) -> dict:
        maker, model, serial_no, fw = (self.query("*IDN?").split(",") + ["", "", "", ""])[:4]
        return {"maker": maker, "model": model, "serial": serial_no, "firmware": fw,
                "board": self.query(":MODel?"), "port": self.port}

    def mode(self) -> str:
        return self.query(":MODe?")

    def set_mode(self, mode: str) -> str:
        mode = mode.upper()
        if mode not in ("OSC", "DMM", "AG"):
            raise ValueError("mode must be OSC, DMM or AG")
        self.write(f":MODe {mode}")
        time.sleep(0.5)
        return self.mode()

    # -- scope settings --
    def scope_settings(self) -> dict:
        q = self.query
        out = {
            "running": q(":RUNNing?"),
            "trigger_status": q(":TRIGger:STATus?"),
            "timebase_s": parse_value(q(":HORizontal:SCALe?")),
            "h_offset_div": parse_value(q(":HORizontal:OFFSet?")),
            "acquire_mode": q(":ACQuire:MODe?"),
            "memory_depth": q(":ACQuire:DEPMem?"),
            "trigger": {
                "source": q(":TRIGger:SOURce?"),
                "sweep": q(":TRIGger:SWEep?"),
                "edge": q(":TRIGger:SINGle:EDGe?"),
                "coupling": q(":TRIGger:COUPling?"),
                "level_v": parse_value(q(":TRIGger:SINGle:EDGe:LEVel?")),
            },
        }
        for ch in (1, 2):
            out[f"ch{ch}"] = {
                "display": q(f":CH{ch}:DISPlay?"),
                "coupling": q(f":CH{ch}:COUPling?"),
                "probe": q(f":CH{ch}:PROBe?"),
                "volts_per_div": parse_value(q(f":CH{ch}:SCALe?")),
                "offset_div": parse_value(q(f":CH{ch}:OFFSet?")),
            }
        return out

    def configure_channel(self, ch: int, *, display: bool | None = None, coupling: str | None = None,
                          probe: str | None = None, volts_per_div: float | None = None,
                          offset_div: float | None = None) -> dict:
        p = f":CH{ch}"
        if display is not None:
            self.write(f"{p}:DISPlay {'ON' if display else 'OFF'}")
        if coupling:
            self.write(f"{p}:COUPling {coupling.upper()}")
        if probe:
            self.write(f"{p}:PROBe {probe.upper()}")
        if volts_per_div is not None:
            if self.query(f"{p}:DISPlay?").upper() != "ON":
                self.write(f"{p}:DISPlay ON")   # setting scale on a hidden channel corrupts it
            self.write(f"{p}:SCALe {format_volts(volts_per_div)}")
        if offset_div is not None:
            self.write(f"{p}:OFFSet {offset_div:.2f}")
        return self.scope_settings()[f"ch{ch}"]

    def set_timebase(self, seconds_per_div: float, offset_div: float | None = None) -> dict:
        self.write(f":HORizontal:SCALe {format_timebase(seconds_per_div)}")
        if offset_div is not None:
            self.write(f":HORizontal:OFFSet {offset_div:.2f}")
        return {"timebase_s": parse_value(self.query(":HORizontal:SCALe?")),
                "h_offset_div": parse_value(self.query(":HORizontal:OFFSet?"))}

    def set_trigger(self, *, source: str | None = None, edge: str | None = None, level_v: float | None = None,
                    sweep: str | None = None, coupling: str | None = None) -> dict:
        if source:
            self.write(f":TRIGger:SOURce {source.upper()}")
        if edge:
            self.write(f":TRIGger:SINGle:EDGe {edge.upper()}")
        if coupling:
            self.write(f":TRIGger:COUPling {coupling.upper()}")
        if level_v is not None:
            self.write(f":TRIGger:SINGle:EDGe:LEVel {format_volts(level_v)}")
        if sweep:
            self.write(f":TRIGger:SWEep {sweep.upper()}")
        return self.scope_settings()["trigger"]

    def run(self):
        self.write(":RUNNing RUN")

    def stop(self):
        self.write(":RUNNing STOP")

    def single(self):
        self.write(":TRIGger:SWEep SINGle")

    def autoset(self, wait: float = 8.0) -> dict:
        self.write(":AUToseton 1")
        time.sleep(wait)
        return self.scope_settings()

    # -- waveform --
    def header(self) -> dict:
        return json.loads(self.query_binary(":DATa:WAVe:SCReen:HEAD?").decode("ascii", "replace"))

    def capture(self, channels: tuple[int, ...] | None = None, fresh: bool = True) -> Capture:
        """Grab what's on screen. Volts use :CHn:SCALe? (always at the probe tip)."""
        if fresh:
            self.wait_fresh()
        hdr = self.header()
        tb = parse_value(hdr["TIMEBASE"]["SCALE"])
        hoff = float(hdr["TIMEBASE"].get("HOFFSET", 0))
        traces = {}
        for chinfo in hdr["CHANNEL"]:
            n = int(chinfo["NAME"][-1])
            if channels and n not in channels:
                continue
            if not channels and chinfo.get("DISPLAY", "").upper() != "ON":
                continue
            data = self.query_binary(f":DATa:WAVe:SCReen:CH{n}?")
            raw = list(struct.unpack(f"{len(data)}b", data))
            vdiv = parse_value(self.query(f":CH{n}:SCALe?"))
            off = float(chinfo["OFFSET"])
            # 600 bytes = 300 screen columns of (max, min) pairs; 300 bytes = plain samples
            to_v = lambda r: (r - off) * vdiv / self.COUNTS_PER_DIV
            paired = len(raw) >= 600 and len(raw) % 2 == 0
            if paired:
                hi = [to_v(r) for r in raw[0::2]]
                lo = [to_v(r) for r in raw[1::2]]
                hi, lo = [max(a, b) for a, b in zip(hi, lo)], [min(a, b) for a, b in zip(hi, lo)]
                volts = [(a + b) / 2 for a, b in zip(hi, lo)]
            else:
                volts = [to_v(r) for r in raw]
                hi = lo = volts
            npts = len(volts)
            dt = tb * self.H_DIVS / npts
            t0 = -(npts / 2) * dt + hoff / self.COUNTS_PER_DIV * tb
            tr = Trace(chinfo["NAME"], vdiv, off, raw, dt, t0, volts, hi, lo)
            traces[tr.channel] = tr
        return Capture(hdr, tb, hdr["SAMPLE"].get("SAMPLERATE", ""), traces)

    # -- measurements --
    MEAS_ITEMS = ("MAX", "MIN", "PKPK", "VAMP", "AVERage", "RMS", "PERiod", "FREQuency",
                  "RTime", "FTime", "PWIDth", "NWIDth")

    def measure(self, ch: int, items: list[str] | None = None, fresh: bool = True) -> dict:
        """Time items are in seconds; they read 0 when less than a full cycle (or an unresolvable
        edge) is on screen."""
        if fresh:
            self.wait_fresh()
        out = {}
        for it in items or self.MEAS_ITEMS:
            match = next((m for m in self.MEAS_ITEMS if m.upper() == it.upper()), None)
            if not match:
                raise ValueError(f"unknown measurement {it}; choose from {self.MEAS_ITEMS}")
            r = self.query(f":MEASurement:CH{ch}:{match}?")
            try:
                out[match.lower()] = parse_value(r)
            except ValueError:
                out[match.lower()] = r
        return out

    # -- multimeter --
    DMM_FUNCS = {"VDC": ":DMM:CONFigure:VOLTage DC", "VAC": ":DMM:CONFigure:VOLTage AC",
                 "ADC": ":DMM:CONFigure:CURRent DC", "AAC": ":DMM:CONFigure:CURRent AC",
                 "RES": ":DMM:CONFigure RESistance", "DIODE": ":DMM:CONFigure DIODe",
                 "CONT": ":DMM:CONFigure CONTinuity", "CAP": ":DMM:CONFigure CAPacitance"}

    # what :DMM:CONFigure? (or the VOLTage/CURRent sub-query) reports once a function is active
    _DMM_EXPECT = {"VDC": "VOLTage DC", "VAC": "VOLTage AC", "ADC": "CURRent DC", "AAC": "CURRent AC",
                   "RES": "RESistance", "DIODE": "DIODe", "CONT": "CONTinuity", "CAP": "CAPacitance"}
    _DMM_TOP_RANGE = {"RESistance": "100M", "CAPacitance": "100m"}

    def _dmm_function(self) -> str:
        cfg = self.query(":DMM:CONFigure?")
        if cfg.lower() == "error":   # in a V/A function
            v = self.query(":DMM:CONFigure:VOLTage?")
            cfg = f"VOLTage {v}" if v.lower() != "error" else f"CURRent {self.query(':DMM:CONFigure:CURRent?')}"
        return cfg

    def dmm_state(self) -> dict:
        return {"mode": self.mode(), "function": self._dmm_function(), "range": self.query(":DMM:RANGE?"),
                "rel": self.query(":DMM:REL?"), "hold": self.query(":DMM:HOLD?")}

    def _wait_range_stable(self, timeout: float = 5.0, stable_for: int = 3) -> str:
        """Auto-ranging steps every ~0.4 s; wait until the range stops changing."""
        last, same, deadline = None, 0, time.monotonic() + timeout
        while time.monotonic() < deadline:
            r = self.query(":DMM:RANGE?")
            same = same + 1 if r == last else 0
            if same >= stable_for - 1:
                return r
            last = r
            time.sleep(0.25)
        return last or ""

    def dmm_configure(self, function: str | None = None, range_: str | None = None) -> dict:
        """Switching takes ~0.6 s, during which the read-back is stale or mixed: poll until it matches."""
        if self.mode() != "DMM":
            self.set_mode("DMM")
        if function:
            f = function.upper()
            if f not in self.DMM_FUNCS:
                raise ValueError(f"function must be one of {list(self.DMM_FUNCS)}")
            self.write(self.DMM_FUNCS[f])
            deadline = time.monotonic() + 3
            while self._dmm_function().upper() != self._DMM_EXPECT[f].upper():
                if time.monotonic() > deadline:
                    raise TimeoutError(f"DMM did not switch to {f}; reports {self._dmm_function()!r}")
                time.sleep(0.2)
        if range_:
            self.write(":DMM:AUTO ON" if range_.upper() == "AUTO" else f":DMM:RANGE {range_}")
            time.sleep(0.5)
        return self.dmm_state()

    def dmm_read(self, samples: int = 1, interval: float = 0.3, settle: bool = True) -> dict:
        """Read the meter in SI units. settle=True waits for auto-ranging to stop first.
        The meter reports overload as 0.0; that is flagged when it happens on the top range."""
        rng = self._wait_range_stable() if settle else self.query(":DMM:RANGE?")
        vals = []
        for i in range(samples):
            if i:
                time.sleep(interval)
            vals.append(parse_value(self.query(":DMM:MEAS?")))
        func = self._dmm_function()
        top = self._DMM_TOP_RANGE.get(func)
        overload = all(v == 0 for v in vals) and top is not None and rng.startswith(top)
        res = {"value": None if overload else (vals[-1] if samples == 1 else sum(vals) / len(vals)),
               "overload": overload, "function": func, "range": rng}
        if overload:
            res["note"] = "OL: open circuit / above the top range"
        elif all(v == 0 for v in vals):
            res["note"] = "0.0 can also mean overload (OL)"
        if samples > 1:
            res.update(samples=vals, min=min(vals), max=max(vals))
        return res

    # -- signal generator --
    # firmware names (StairDn in the PDF is wrong: the firmware calls it StairD)
    GEN_WAVES = ("SINE", "SQUare", "RAMP", "PULSe", "AmpALT", "AttALT", "StairD", "StairUD",
                 "StairUp", "Besselj", "Bessely", "Sinc")
    _GEN_ALIASES = {"STAIRDN": "StairD", "STAIRDOWN": "StairD", "SIN": "SINE", "SQUARE": "SQUare"}

    def gen_state(self) -> dict:
        q = self.query
        st = {"output": q(":CHANnel?"), "waveform": q(":FUNCtion?")}
        for k, c in (("frequency_hz", "FREQuency"), ("amplitude_vpp", "AMPLitude"), ("offset_v", "OFFSet"),
                     ("high_v", "HIGHt"), ("low_v", "LOW")):
            st[k] = parse_value(q(f":FUNCtion:{c}?"))
        w = st["waveform"].upper()
        if w.startswith(("SQU", "PULS")):
            st["duty_pct"] = parse_value(q(":FUNCtion:DTYCycle?"))
        if w.startswith("RAMP"):
            st["symmetry_pct"] = parse_value(q(":FUNCtion:SYMMetry?"))
        return st

    def gen_configure(self, *, waveform: str | None = None, frequency_hz: float | None = None,
                      amplitude_vpp: float | None = None, offset_v: float | None = None,
                      high_v: float | None = None, low_v: float | None = None,
                      duty_pct: float | None = None, symmetry_pct: float | None = None,
                      output: bool | None = None) -> dict:
        """Set the generator and read every value back. The firmware clamps out-of-range frequencies
        (e.g. square > 5 MHz -> 5 MHz) and silently reverts impossible amplitudes, so any mismatch is
        listed under 'warnings'. NOTE: selecting a waveform turns the output ON (firmware behaviour)."""
        req = {}
        if waveform:
            key = waveform.upper()
            w = self._GEN_ALIASES.get(key) or next((x for x in self.GEN_WAVES if x.upper() == key), None)
            if not w:
                raise ValueError(f"waveform must be one of {self.GEN_WAVES}")
            self.write(f":FUNCtion {w}")
            req["waveform"] = w
        # plain e-notation numbers: unit suffixes are parsed by position and go wrong
        for name, val, cmd in (("frequency_hz", frequency_hz, "FREQuency"), ("amplitude_vpp", amplitude_vpp, "AMPLitude"),
                               ("offset_v", offset_v, "OFFSet"), ("high_v", high_v, "HIGHt"), ("low_v", low_v, "LOW")):
            if val is not None:
                self.write(f":FUNCtion:{cmd} {val:e}")
                req[name] = val
        if duty_pct is not None:
            self.write(f":FUNCtion:DTYCycle {duty_pct:g}")
            req["duty_pct"] = duty_pct
        if symmetry_pct is not None:
            self.write(f":FUNCtion:SYMMetry {symmetry_pct:g}")
            req["symmetry_pct"] = symmetry_pct
        if output is not None:
            self.write(f":CHANnel {'ON' if output else 'OFF'}")
        st = self.gen_state()
        warnings = []
        for k, want in req.items():
            got = st.get(k)
            if k == "waveform":
                if str(got).upper() != want.upper():
                    warnings.append(f"waveform: asked {want}, generator reports {got}")
            elif got is None or abs(got - want) > max(0.011, 0.002 * abs(want)):   # 10 mV / 0.2 % resolution
                warnings.append(f"{k}: asked {want:g}, generator kept {got if got is None else f'{got:g}'} "
                                "(out of range for this waveform?)")
        if warnings:
            st["warnings"] = warnings
        return st

    # -- single shot --
    def single_capture(self, timeout_s: float = 10.0, channels: tuple[int, ...] | None = None, *,
                       source: str | None = None, edge: str | None = None, level_v: float | None = None,
                       coupling: str | None = None) -> dict:
        """Arm a single-shot trigger and wait for it. Returns {'triggered', 'after_s', 'capture'}.
        From STOP a re-arm can't be told apart from the old frame, so the scope is put back into
        AUTO/RUN first; from RUN, 'STOP' only appears after a real trigger.
        On timeout the scope is left armed (status READy)."""
        if any(v is not None for v in (source, edge, level_v, coupling)):
            self.set_trigger(source=source, edge=edge, level_v=level_v, coupling=coupling)
        self.write(":TRIGger:SWEep AUTo")
        self.write(":RUNNing RUN")
        time.sleep(0.2)
        self.write(":TRIGger:SWEep SINGle")
        t0 = time.monotonic()
        status = ""
        while time.monotonic() - t0 < timeout_s:
            status = self.query(":TRIGger:STATus?")
            if status.upper() == "STOP":
                return {"triggered": True, "after_s": round(time.monotonic() - t0, 3),
                        "capture": self.capture(channels, fresh=False)}
            time.sleep(0.05)
        return {"triggered": False, "status": status, "after_s": timeout_s, "capture": None}

    # -- settings snapshot --
    def snapshot(self) -> dict:
        return {"scope": self.scope_settings(), "gen": self.gen_state(), "mode": self.mode()}

    def restore(self, snap: dict) -> None:
        sc = snap["scope"]
        for ch in (1, 2):
            c = sc[f"ch{ch}"]
            self.configure_channel(ch, display=True, coupling=c["coupling"], probe=c["probe"],
                                   volts_per_div=c["volts_per_div"], offset_div=c["offset_div"])
            if c["display"].upper() != "ON":
                self.write(f":CH{ch}:DISPlay OFF")
        self.set_timebase(sc["timebase_s"], sc["h_offset_div"])
        t = sc["trigger"]
        self.set_trigger(source=t["source"], edge=t["edge"].upper(),
                         level_v=t["level_v"], coupling=t["coupling"], sweep=t["sweep"])
        if sc["running"].upper() == "RUN":
            self.run()
        g = snap["gen"]
        # re-selecting a waveform switches the output on, so only do it if it changed
        same = self.query(":FUNCtion?").upper() == g["waveform"].upper()
        self.gen_configure(waveform=None if same else g["waveform"], frequency_hz=g["frequency_hz"],
                           amplitude_vpp=g["amplitude_vpp"], offset_v=g["offset_v"],
                           output=g["output"].upper() == "ON")

    # -- frequency response --
    @staticmethod
    def _step_125(x: float, lo: float, hi: float) -> float:
        """Smallest 1-2-5 step >= x, clamped to [lo, hi]."""
        import math
        e = math.floor(math.log10(x)) if x > 0 else 0
        for k in range(e - 1, e + 2):
            for m in (1, 2, 5):
                v = m * 10 ** k
                if v >= x * (1 - 1e-9):
                    return min(max(v, lo), hi)
        return hi

    @staticmethod
    def sine_fit(times, volts, freq):
        """Least-squares fit v = a*sin + b*cos + c at a known frequency -> (Vpp, phase_rad, residual_rms)."""
        import numpy as np
        t = np.asarray(times); v = np.asarray(volts)
        w = 2 * np.pi * freq
        A = np.column_stack([np.sin(w * t), np.cos(w * t), np.ones_like(t)])
        (a, b, c), *_ = np.linalg.lstsq(A, v, rcond=None)
        resid = v - A @ np.array([a, b, c])
        return 2 * float(np.hypot(a, b)), float(np.arctan2(b, a)), float(np.sqrt(np.mean(resid ** 2)))

    def _autorange(self, ch: int, freq: float, tries: int = 4):
        """Capture ch, adjusting V/div until the trace spans ~2-7 divisions without clipping."""
        probe = parse_value(self.query(f":CH{ch}:PROBe?").rstrip("Xx"))
        lo, hi = 0.01 * probe, 10 * probe
        for _ in range(tries):
            tr = self.capture((ch,)).traces[f"CH{ch}"]
            vdiv = tr.volts_per_div
            span_div = (max(tr.volts_max) - min(tr.volts_min)) / vdiv
            clipped = max(abs(r - tr.offset_counts) for r in tr.raw) >= 4 * self.COUNTS_PER_DIV
            if clipped and vdiv < hi:
                new = self._step_125(vdiv * 2.01, lo, hi)
            elif span_div < 2 and vdiv > lo:
                new = self._step_125(max((max(tr.volts_max) - min(tr.volts_min)) / 5, lo), lo, hi)
            else:
                return tr, clipped
            if new == vdiv:
                return tr, clipped
            self.write(f":CH{ch}:SCALe {format_volts(new)}")
        return self.capture((ch,)).traces[f"CH{ch}"], clipped

    def bode(self, f_start: float, f_stop: float, points: int = 20, amplitude_vpp: float = 2.0,
             dut_channel: int = 1, ref_channel: int | None = None, cycles_on_screen: float = 3.0,
             restore: bool = True, calibration: dict | None = None) -> list[dict]:
        """Frequency-response sweep using the built-in generator (sine).
        - ref_channel=None: gain is relative to the generator's set amplitude; no phase. With a
          `calibration` (see bode_calibrate) it is relative to the measured loopback amplitude at each
          frequency instead, which cancels the generator's and probe's own response.
        - ref_channel=2 (generator also wired to CH2, DUT output on dut_channel): gain = dut/ref and
          phase = dut - ref in degrees.
        Amplitude comes from a sine fit at the known frequency, so it rejects noise and harmonics."""
        import math
        snap = self.snapshot() if restore else None
        try:
            if self.mode() != "OSC":
                self.set_mode("OSC")
            chans = (dut_channel,) + ((ref_channel,) if ref_channel else ())
            for ch in chans:
                self.write(f":CH{ch}:DISPlay ON")
                self.write(f":CH{ch}:COUPling DC")
                self.write(f":CH{ch}:OFFSet 0.00")
            self.write(":HORizontal:OFFSet 0.00")
            self.set_trigger(source=f"CH{ref_channel or dut_channel}", edge="RISE", level_v=0.0, sweep="AUTO")
            self.run()
            self.gen_configure(waveform="SINE", frequency_hz=f_start, amplitude_vpp=amplitude_vpp, offset_v=0, output=True)
            cal_warn = []
            if calibration and not ref_channel:
                probe = self.query(f":CH{dut_channel}:PROBe?")
                if probe.upper() != str(calibration.get("probe", "")).upper():
                    cal_warn.append(f"calibration was made with probe {calibration.get('probe')}, channel is now {probe}")
                if int(calibration.get("channel", dut_channel)) != dut_channel:
                    cal_warn.append(f"calibration was made on CH{calibration.get('channel')}, sweeping CH{dut_channel}")
            results = []
            ratio = (f_stop / f_start) ** (1 / max(points - 1, 1))
            for i in range(points):
                f = f_start * ratio ** i
                g = self.gen_configure(frequency_hz=f)
                f_actual = g["frequency_hz"]
                tb = self._step_125(cycles_on_screen / (self.H_DIVS * f_actual), 5e-9, 1000)
                self.write(f":HORizontal:SCALe {format_timebase(tb)}")
                row = {"freq_hz": f_actual}
                fits = {}
                for ch in chans:
                    tr, clipped = self._autorange(ch, f_actual)
                    vpp, ph, res = self.sine_fit(tr.times, tr.volts, f_actual)
                    fits[ch] = (vpp, ph)
                    row[f"ch{ch}_vpp"] = round(vpp, 5)
                    row[f"ch{ch}_fit_residual_v"] = round(res, 5)
                    if clipped:
                        row.setdefault("warnings", []).append(f"CH{ch} clipped")
                if ref_channel:
                    ref_vpp = fits[ref_channel][0]
                else:
                    ref_vpp = amplitude_vpp
                    if calibration:
                        c = cal_reference(calibration, f_actual)
                        if c is None:
                            row.setdefault("warnings", []).append("outside calibrated range; gain vs set amplitude")
                        else:
                            ref_vpp = c * amplitude_vpp / calibration["amplitude_vpp"]
                            row["ref_vpp"] = round(ref_vpp, 5)
                    if cal_warn:
                        row.setdefault("warnings", []).extend(cal_warn)
                row["gain"] = fits[dut_channel][0] / ref_vpp if ref_vpp else float("nan")
                row["gain_db"] = round(20 * math.log10(row["gain"]), 3) if row["gain"] > 0 else None
                row["gain"] = round(row["gain"], 5)
                if ref_channel:
                    d = math.degrees(fits[dut_channel][1] - fits[ref_channel][1])
                    row["phase_deg"] = round((d + 180) % 360 - 180, 2)
                if g.get("warnings"):
                    row.setdefault("warnings", []).extend(g["warnings"])
                results.append(row)
            return results
        finally:
            if restore and snap:
                self.restore(snap)
            elif not restore:
                self.gen_configure(output=False)

    def bode_calibrate(self, f_start: float = 10.0, f_stop: float = 25e6, points: int = 40,
                       amplitude_vpp: float = 2.0, channel: int = 1, save: bool = True) -> dict:
        """Loopback calibration for one-probe Bode sweeps: with the probe clipped straight onto the
        generator output, record the measured amplitude at each frequency. Later one-channel sweeps on
        the same channel/probe setting divide by this instead of the nominal generator amplitude."""
        rows = self.bode(f_start, f_stop, points, amplitude_vpp, dut_channel=channel)
        idn = self.idn()
        cal = {"created": time.strftime("%Y-%m-%dT%H:%M:%S"), "serial": idn["serial"], "firmware": idn["firmware"],
               "channel": channel, "probe": self.query(f":CH{channel}:PROBe?"), "amplitude_vpp": amplitude_vpp,
               "freq_hz": [r["freq_hz"] for r in rows], "vpp": [r[f"ch{channel}_vpp"] for r in rows],
               "warnings": sorted({w for r in rows for w in r.get("warnings", [])})}
        if save:
            cal["path"] = save_calibration(cal)
        return cal


# ------------------------------------------------------- bode calibration ---
def cal_dir() -> str:
    return os.environ.get("HDS_CAL_DIR") or os.path.join(
        os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"), "owon-hds")


def save_calibration(cal: dict) -> str:
    os.makedirs(cal_dir(), exist_ok=True)
    path = os.path.join(cal_dir(), f"bode_cal_ch{cal['channel']}.json")
    with open(path, "w") as f:
        json.dump({k: v for k, v in cal.items() if k != "path"}, f, indent=1)
    return path


def load_calibration(channel: int) -> dict | None:
    path = os.path.join(cal_dir(), f"bode_cal_ch{channel}.json")
    try:
        with open(path) as f:
            cal = json.load(f)
    except FileNotFoundError:
        return None
    cal["path"] = path
    return cal


def cal_reference(cal: dict, freq: float) -> float | None:
    """Loopback amplitude at `freq`, interpolated linearly in log-frequency / log-amplitude.
    None if `freq` is outside the calibrated range (0.1 % slack)."""
    import math
    fs, vs = cal["freq_hz"], cal["vpp"]
    if not fs or freq < fs[0] * 0.999 or freq > fs[-1] * 1.001:
        return None
    lf = math.log10(freq)
    for (f0, v0), (f1, v1) in zip(zip(fs, vs), zip(fs[1:], vs[1:])):
        if f0 * 0.999 <= freq <= f1 * 1.001:
            a, b = math.log10(f0), math.log10(f1)
            x = 0.0 if b == a else min(max((lf - a) / (b - a), 0.0), 1.0)
            return 10 ** (math.log10(v0) + x * (math.log10(v1) - math.log10(v0)))
    return vs[0]
