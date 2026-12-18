#!/usr/bin/env python3
"""Read one Wi-Fi scan round from an ESP32-C5 running esp32c5/wifi-scan.

Runs ON THE SENSOR, sent over SSH by dashboard.py (`ssh host python3 - < esp_scan.py`),
so nothing is installed there. Python standard library only.

The firmware prints, every round:
    APLINE|round|channel|band|rssi|bssid|ssid
    SCANDONE|round|total
The script resets the ESP32-C5 first, so a fresh round starts right away.

Output: one JSON object on stdout:
    {"ok": true, "board": "10:BD:...", "round": 1, "total": 21, "aps": [...]}
    {"ok": false, "error": "..."}
Never writes to the board's flash. Refuses a port another program holds open.
"""
import fcntl
import glob
import json
import os
import select
import struct
import sys
import termios
import time

ESPRESSIF_VID = "303a"
TIMEOUT = float(sys.argv[1]) if len(sys.argv) > 1 else 45.0


def out(obj):
    print(json.dumps(obj))
    sys.exit(0)


def find_boards():
    boards = []
    for tty in sorted(glob.glob("/sys/class/tty/ttyACM*")):
        dev = os.path.realpath(os.path.join(tty, "device"))
        usb = os.path.dirname(dev)                      # interface -> USB device
        try:
            vid = open(os.path.join(usb, "idVendor")).read().strip()
        except OSError:
            continue
        if vid != ESPRESSIF_VID:
            continue
        try:
            serial = open(os.path.join(usb, "serial")).read().strip()
        except OSError:
            serial = ""
        boards.append(("/dev/" + os.path.basename(tty), serial))
    return boards


def holders(path):
    """PIDs (other than ours) that have this device open."""
    target = os.path.realpath(path)
    pids = []
    for fd_dir in glob.glob("/proc/[0-9]*/fd"):
        pid = fd_dir.split("/")[2]
        if pid == str(os.getpid()):
            continue
        try:
            for fd in os.listdir(fd_dir):
                if os.path.realpath(os.path.join(fd_dir, fd)) == target:
                    pids.append(pid)
                    break
        except OSError:
            pass
    return pids


def cmdline(pid):
    try:
        return open(f"/proc/{pid}/cmdline", "rb").read().replace(b"\0", b" ").decode(errors="replace").strip()[:120]
    except OSError:
        return "?"


boards = find_boards()
if not boards:
    out({"ok": False, "error": "no ESP32-C5 (Espressif USB serial) found on this sensor"})
port, serial = boards[0]

busy = holders(port)
if busy:
    out({"ok": False, "board": serial,
         "error": f"{port} is in use by another program ({cmdline(busy[0])}): stop it first"})

try:
    fd = os.open(port, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
except OSError as e:
    out({"ok": False, "board": serial, "error": f"cannot open {port}: {e}"})

attrs = termios.tcgetattr(fd)
attrs[0] = 0                                           # iflag: raw
attrs[1] = 0                                           # oflag: raw
attrs[2] = termios.CS8 | termios.CREAD | termios.CLOCAL
attrs[3] = 0                                           # lflag: raw
attrs[4] = attrs[5] = termios.B115200
termios.tcsetattr(fd, termios.TCSANOW, attrs)

# Reset the board (USB-Serial/JTAG: pulse RTS with DTR low) so that a full scan round
# starts now instead of waiting for the round in progress. This reboots the firmware only;
# it never touches the flash.
termios.tcflush(fd, termios.TCIFLUSH)
fcntl.ioctl(fd, termios.TIOCMBIC, struct.pack("I", termios.TIOCM_DTR))
fcntl.ioctl(fd, termios.TIOCMBIS, struct.pack("I", termios.TIOCM_RTS))
time.sleep(0.1)
fcntl.ioctl(fd, termios.TIOCMBIC, struct.pack("I", termios.TIOCM_RTS))

buf = b""
armed = False                 # True once we know the next round starts from its beginning
rounds = {}                   # round -> list of APs
deadline = time.time() + TIMEOUT
result = None

while time.time() < deadline and result is None:
    r, _, _ = select.select([fd], [], [], 0.5)
    if not r:
        continue
    try:
        chunk = os.read(fd, 4096)
    except BlockingIOError:
        continue
    except OSError:           # the board re-enumerated (reset): keep waiting
        time.sleep(0.5)
        continue
    buf += chunk
    *lines, buf = buf.split(b"\n")
    for raw in lines:
        line = raw.decode("utf-8", errors="replace").strip("\r")
        if "app_main" in line or line.startswith("entry 0x"):
            armed, rounds = True, {}              # boot seen: round 1 is complete
        elif line.startswith("APLINE|") and armed:
            p = line.split("|", 6)
            if len(p) == 7:
                try:
                    rounds.setdefault(int(p[1]), []).append({
                        "ch": int(p[2]), "band": p[3], "signal": int(p[4]),
                        "bssid": p[5].lower(), "ssid": p[6]})
                except ValueError:
                    pass
        elif line.startswith("SCANDONE|"):
            p = line.split("|")
            try:
                rnd, total = int(p[1]), int(p[2])
            except (IndexError, ValueError):
                continue
            if armed and (rnd in rounds or total == 0):
                result = {"ok": True, "board": serial, "round": rnd, "total": total, "aps": rounds.get(rnd, [])}
                break
            armed, rounds = True, {}              # partial round: the next one is complete

os.close(fd)
if result is None:
    out({"ok": False, "board": serial,
         "error": f"no complete scan from the ESP32-C5 in {TIMEOUT:.0f} s "
                  "(is it running esp32c5/sensor or esp32c5/wifi-scan?)"})
out(result)
