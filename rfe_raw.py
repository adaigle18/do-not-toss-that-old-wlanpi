#!/usr/bin/env python3
"""
rfe_raw: reads an RF Explorer (USB serial) and mimics spectool_raw output,
so spectrum.py treats it like a Wi-Spy.

  rfe_raw -l        list the device and its ranges
  rfe_raw -r N      sweep range N, one "rfe: v v v ..." line (integer dBm) per sweep

Uses the expansion module (15-7500 MHz). Requires python3-serial.
Install on the sensor as /usr/local/bin/rfe_raw.
"""
import glob
import sys
import time

POINTS = 112  # balayage standard du RF Explorer
# (name, start MHz, end MHz)
RANGES = [
    ("2.4 GHz", 2400, 2500),
    ("5 GHz UNII-1/2 (36-64)", 5150, 5350),
    ("5 GHz UNII-2e (100-144)", 5470, 5730),
    ("5 GHz UNII-3 (149-177)", 5725, 5895),
    ("5 GHz full", 5150, 5895),
    ("6 GHz UNII-5", 5925, 6425),
    ("6 GHz UNII-6/7", 6425, 6875),
    ("6 GHz UNII-8", 6875, 7125),
    ("Zoom ch 48 (5232-5252)", 5232, 5252),
    ("Zoom ch 40 (5190-5210)", 5190, 5210),
]


def port_name() -> str:
    found = sorted(glob.glob("/dev/serial/by-id/*CP210*")) + sorted(glob.glob("/dev/ttyUSB*"))
    if not found:
        sys.exit("no RF Explorer found (no /dev/ttyUSB*)")
    return found[0]


def open_port():
    import serial
    name, deadline = port_name(), time.time() + 5
    while True:
        try:
            return serial.Serial(name, 500000, timeout=0.2, exclusive=True)
        except serial.SerialException as e:
            if time.time() > deadline:
                sys.exit(f"RF Explorer busy or not accessible ({name}): {e}")
            time.sleep(0.5)


def send(s, c: bytes) -> None:
    s.write(b"#" + bytes([len(c) + 2]) + c)


class Reader:
    """Splits the stream: "#..." text lines and binary sweeps "$S" (1-byte size) or "$z" (2 bytes)."""

    def __init__(self, s):
        self.s, self.buf = s, b""

    def items(self):
        while True:
            chunk = self.s.read(4096)
            if chunk:
                self.buf += chunk
            while True:
                b = self.buf
                i = min([x for x in (b.find(b"#"), b.find(b"$")) if x >= 0], default=-1)
                if i < 0:
                    self.buf = b""
                    break
                b = self.buf = b[i:]
                if b[:1] == b"#":
                    j = b.find(b"\r\n")
                    if j < 0:
                        break
                    self.buf = b[j + 2:]
                    yield "txt", b[:j].decode("ascii", "replace")
                elif b[:2] in (b"$S", b"$z"):
                    # A sweep is valid only if followed by \r\n; otherwise resync.
                    h = 3 if b[:2] == b"$S" else 4
                    if len(b) < h:
                        break
                    n = b[2] if h == 3 else b[2] << 8 | b[3]
                    if len(b) < h + n + 2:
                        break
                    if n == 0 or b[h + n:h + n + 2] != b"\r\n":
                        self.buf = b[1:]
                        continue
                    self.buf = b[h + n + 2:]
                    yield "sweep", [-v / 2 for v in b[h:h + n]]
                elif len(b) < 2:
                    break
                else:
                    self.buf = b[1:]
            if not chunk:
                yield "idle", None


def wait_config(rd, timeout=4.0):
    """Returns (models, fw, config) after #C0."""
    models = fw = cfg = None
    t = time.time()
    for kind, val in rd.items():
        if kind == "txt" and val.startswith("#C2-M:"):
            p = val[6:].split(",")
            models, fw = p[:2], (p[2] if len(p) > 2 else "")
        elif kind == "txt" and val.startswith("#C2-F:"):
            cfg = val[6:].split(",")
        if cfg and models:
            return models, fw, cfg
        if time.time() - t > timeout:
            sys.exit("no answer from the RF Explorer (unplug and replug?)")


def resample(vals, n):
    if len(vals) == n:
        return vals
    m = len(vals)
    return [vals[min(m - 1, round(i * (m - 1) / (n - 1)))] for i in range(n)]


def main(argv):
    s = open_port()
    time.sleep(0.2)
    s.reset_input_buffer()
    send(s, b"C0")
    rd = Reader(s)
    models, fw, cfg = wait_config(rd)
    if cfg[5] != "1":  # main module active: switch to the 15-7500 MHz expansion
        send(s, b"CM\x01")
        time.sleep(0.5)
        send(s, b"C0")
        models, fw, cfg = wait_config(rd)
    lo, hi = int(cfg[7]) / 1000, int(cfg[8]) / 1000

    if argv[:1] == ["-l"]:
        print(f"Device 0: RF Explorer (modules {models[0]}/{models[1]}, fw {fw}, {lo:.0f}-{hi:.0f} MHz)")
        for i, (name, a, b) in enumerate(RANGES):
            if a >= lo and b <= hi:
                step = (b - a) / (POINTS - 1) * 1000
                print(f'Range {i}: "{name}" {a}MHz-{b}MHz @ {step:.2f}KHz, {POINTS} samples')
        sys.stdout.flush()
        return
    if argv[:1] != ["-r"] or len(argv) < 2:
        sys.exit("usage : rfe_raw -l | -r N")
    name, a, b = RANGES[int(argv[1])]
    send(s, f"C2-F:{a * 1000:07d},{b * 1000:07d},-010,-120".encode())
    # The device does not always confirm the new range: ignore sweeps from the first half second.
    settle = last = time.time()
    for kind, val in rd.items():
        if kind == "sweep":
            if time.time() - settle < 0.6:
                continue
            last = time.time()
            print("rfe: " + " ".join(str(round(v)) for v in resample(val, POINTS)), flush=True)
        if time.time() - last > 10:
            sys.exit("plus de balayage du RF Explorer depuis 10 s")


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except (BrokenPipeError, KeyboardInterrupt):
        pass
