#!/usr/bin/env python3
"""Capture 802.11 frames with an ESP32-C5 running esp32c5/sensor, as a pcap on stdout.

Runs ON THE SENSOR, sent over SSH (`ssh host python3 - <ch> <snaplen> <filter> <seconds> < esp_capture.py`),
so nothing is installed there. Python standard library only.

    ch       1-14 or a 5 GHz channel (36-177), 20 MHz
    snaplen  bytes kept per frame (64-2346)
    filter   any of m, c, d (management, control, data), e.g. mcd
    seconds  0 = until stopped (Ctrl+C / SSH closed)

stdout: pcap (radiotap) with wall-clock timestamps, ready for `wireshark -k -i -`.
stderr: progress and errors. Exit code 0 on success, 1 on error.
Never writes to the board's flash. Refuses a port another program holds open.
"""
import fcntl
import glob
import os
import select
import signal
import struct
import sys
import termios
import time

ESPRESSIF_VID = "303a"


def die(msg):
    sys.stderr.write("esp_capture: " + msg + "\n")
    sys.exit(1)


def find_board():
    for tty in sorted(glob.glob("/sys/class/tty/ttyACM*")):
        usb = os.path.dirname(os.path.realpath(os.path.join(tty, "device")))
        try:
            if open(os.path.join(usb, "idVendor")).read().strip() != ESPRESSIF_VID:
                continue
            serial = open(os.path.join(usb, "serial")).read().strip()
        except OSError:
            serial = ""
        return "/dev/" + os.path.basename(tty), serial
    die("no ESP32-C5 (Espressif USB serial) found on this sensor")


def busy(path):
    target = os.path.realpath(path)
    for fd_dir in glob.glob("/proc/[0-9]*/fd"):
        if fd_dir.split("/")[2] == str(os.getpid()):
            continue
        try:
            for fd in os.listdir(fd_dir):
                if os.path.realpath(os.path.join(fd_dir, fd)) == target:
                    return fd_dir.split("/")[2]
        except OSError:
            pass
    return None


try:
    ch, snap, filt = int(sys.argv[1]), int(sys.argv[2]), sys.argv[3]
    duration = float(sys.argv[4]) if len(sys.argv) > 4 else 0.0
except (IndexError, ValueError):
    die("usage: esp_capture.py <channel> <snaplen> <filter m/c/d> [seconds]")

port, serial = find_board()
pid = busy(port)
if pid:
    die(f"{port} is in use by another program (pid {pid}): stop it first")

fd = os.open(port, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
a = termios.tcgetattr(fd)
a[0] = a[1] = a[3] = 0
a[2] = termios.CS8 | termios.CREAD | termios.CLOCAL
a[4] = a[5] = termios.B115200
termios.tcsetattr(fd, termios.TCSANOW, a)


def reset():
    """Reboot the firmware (USB-Serial/JTAG: RTS pulse with DTR low). Flash untouched."""
    fcntl.ioctl(fd, termios.TIOCMBIC, struct.pack("I", termios.TIOCM_DTR))
    fcntl.ioctl(fd, termios.TIOCMBIS, struct.pack("I", termios.TIOCM_RTS))
    time.sleep(0.1)
    fcntl.ioctl(fd, termios.TIOCMBIC, struct.pack("I", termios.TIOCM_RTS))


buf = bytearray()


def fill(deadline):
    """Read what is available into buf. False once the deadline has passed."""
    if time.time() > deadline:
        return False
    r, _, _ = select.select([fd], [], [], 0.2)
    if r:
        try:
            buf.extend(os.read(fd, 65536))
        except (BlockingIOError, OSError):
            time.sleep(0.05)
    return True


def line(deadline):
    while b"\n" not in buf:
        if not fill(deadline):
            return None
    i = buf.index(b"\n")
    out = bytes(buf[:i]).decode("utf-8", errors="replace").strip("\r")
    del buf[:i + 1]
    return out


# 1. reset and wait for the READY prompt (the firmware waits 1.5 s for a command)
termios.tcflush(fd, termios.TCIFLUSH)
reset()
deadline = time.time() + 12
saw_scan = False
while True:
    ln = line(deadline)
    if ln is None:
        die("no READY from the ESP32-C5 in 12 s" +
            (" (it prints scans: it runs esp32c5/wifi-scan, flash esp32c5/sensor)" if saw_scan else
             " (is it running esp32c5/sensor?)"))
    if ln.startswith("APLINE|") or ln.startswith("SCANDONE|"):
        saw_scan = True
    if ln.startswith("READY|"):
        break

# 2. send the command and wait for PCAP
os.write(fd, f"CAPTURE {ch} {snap} {filt}\n".encode())
deadline = time.time() + 5
while True:
    ln = line(deadline)
    if ln is None:
        die("the ESP32-C5 did not start the capture (no PCAP line)")
    if ln.startswith("ERR|"):
        die("ESP32-C5: " + ln[4:])
    if ln == "PCAP":
        break
sys.stderr.write(f"esp_capture: ESP32-C5 {serial} capturing on channel {ch} "
                 f"(snaplen {snap}, filter {filt})\n")
sys.stderr.flush()

# 3. relay the pcap, rewriting timestamps (µs since boot) to wall-clock time
out = sys.stdout.buffer
stop = [False]
signal.signal(signal.SIGTERM, lambda *_: stop.__setitem__(0, True))
signal.signal(signal.SIGPIPE, signal.SIG_DFL)          # reader gone (Wireshark closed): just exit
end = time.time() + duration if duration > 0 else float("inf")
far = float("inf")
offset = None
frames = 0


def need(n):
    while len(buf) < n:
        if stop[0] or time.time() > end:
            return False
        fill(far)
    return True


try:
    if not need(24):
        sys.exit(0)
    magic, = struct.unpack_from("<I", buf, 0)
    if magic != 0xA1B2C3D4:
        die("bad pcap header from the ESP32-C5")
    out.write(bytes(buf[:24]))
    out.flush()
    del buf[:24]
    while not stop[0] and time.time() < end:
        if not need(16):
            break
        sec, usec, incl, orig = struct.unpack_from("<IIII", buf, 0)
        if incl > 4096 or orig > 4096 or incl > orig:
            die(f"stream out of sync after {frames} frames")
        if not need(16 + incl):
            break
        if offset is None:
            offset = time.time() - (sec + usec / 1e6)
        t = sec + usec / 1e6 + offset
        out.write(struct.pack("<IIII", int(t), int((t % 1) * 1e6), incl, orig))
        out.write(bytes(buf[16:16 + incl]))
        del buf[:16 + incl]
        frames += 1
        if not buf:
            out.flush()
    out.flush()
except KeyboardInterrupt:
    pass
finally:
    try:
        reset()                                        # back to scanning
    except OSError:
        pass
    os.close(fd)
    sys.stderr.write(f"esp_capture: {frames} frames\n")
