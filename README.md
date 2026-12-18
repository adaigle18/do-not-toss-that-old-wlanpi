# Do Not Toss That Old WLAN Pi!

### NanoPi (recycled)

**Turn a retired NanoPi (ex-WLAN Pi, NEO2, NEO3…) into a 24/7 Orb network sensor that can also flip into a remote Wi-Fi packet sniffer — driven from your laptop, with an AI agent on top.**

![NanoPi (recycled) dashboard](docs/img/dashboard.png)

That old WLAN Pi in your drawer still has a quad-core ARM, Gigabit Ethernet and USB. With a fresh Armbian image, a USB Wi-Fi adapter and the scripts in this repo, it becomes:

- **An [Orb](https://orb.net) sensor**: continuous responsiveness, reliability and speed scores *over Wi-Fi*, while Ethernet stays the management path.
- **A remote 802.11 capture probe** (`nanopi-recycled.sh`): one command or one click switches the adapter to monitor mode and streams frames live into Wireshark on your laptop. It goes back to Orb mode automatically when you stop.
- **A sensor you can ask questions**: a local MCP server (`server.py`) lets Claude (or any MCP client) run link checks, scans, pings, traceroutes and iperf3 across all your sensors.
- **A sensor with a face**: it brings the NanoHat OLED back to life and adds a *virtual* OLED, so boards without a screen get one too.

Nothing runs on the sensor except Orb, Tailscale and an optional status screen. All the logic lives on your laptop and talks to the sensors over SSH.

---

## What you need

| | |
|---|---|
| **Board** | NanoPi NEO2 / NEO2 Black (incl. ex-WLAN Pi), NanoPi NEO3. Other Armbian boards should work. |
| **OS** | Armbian minimal (Debian 13 "trixie") for your board, flashed to a *good* microSD card |
| **Wi-Fi** | A USB adapter with a mainline Linux driver. See [docs/adapters.md](docs/adapters.md). |
| **Laptop** | macOS (tested) or Linux, with Python 3.11+, SSH and Wireshark |
| **Accounts** | Orb (free), Tailscale (optional, for sensors off-site) |

## Quick start

```bash
git clone https://github.com/<you>/do-not-toss-that-old-wlanpi.git
cd do-not-toss-that-old-wlanpi

# 1. Laptop side: MCP server venv + sensors.json
bash install-mac.sh

# 2. Flash Armbian, finish the first-boot wizard, then from the laptop:
ssh-copy-id root@192.168.1.50
./provision-sensor.sh root@192.168.1.50 sensor-neo2-01
#    -> hostname, packages, Orb (with scan caps), Wi-Fi (metric 50),
#       regdomain, ARP-flux fix, Tailscale, status screen, sensors.json entry
#    The Wi-Fi password is prompted (hidden) and never stored in this repo.

# 3. Link the sensor in the Orb app, then open the dashboard:
./dashboard.sh            # http://127.0.0.1:8787
```

## The pieces

| File | Runs on | What it does |
|---|---|---|
| `provision-sensor.sh` | laptop | One-shot provisioning of a freshly flashed board (copies and runs `sensor-setup.sh`) |
| `sensor-setup.sh` | sensor | Idempotent setup: Orb, Wi-Fi, Tailscale, sysctls, adapter naming |
| `nanopi-recycled.sh` | laptop | Remote capture: `capture`, `status`, `restore` |
| `dashboard.py` / `dashboard.sh` | laptop | Local web UI: link, sensor health, nearby APs, live OLED, one-click capture |
| `server.py` | laptop | MCP server with 11 tools (see below) |
| `diag.sh` + `sensor-diag.sh` | laptop → sensor | Full health report, streamed over SSH (nothing copied), saved to `reports/` |
| `report2xlsx.py` | laptop | Turns a `diag.sh` report into a formatted workbook (Numbers / Excel); `diag.sh` calls it automatically |
| `backup-sensor.sh` | laptop | Config backup to `backups/` (mode 600, no Tailscale/Orb identity) |
| `install-oled.sh` | sensor | Status screen: `hw` (NanoHat OLED), `web` (virtual) or `both` |
| `prepare-sensor.sh` | sensor | Optional: least-privilege setup for a non-root SSH user |
| `spectrum.py` | laptop | Spectrum view (`/spectre` in the dashboard): live trace, max hold, waterfall, per-channel occupancy, recording, watchdog |
| `rfe_raw.py` | sensor | Optional: makes an RF Explorer look like a Wi-Spy to `spectrum.py` (adds 6 GHz) |

### Remote capture

```bash
./nanopi-recycled.sh capture root@192.168.1.50 -b 5 -c 157            # live Wireshark
./nanopi-recycled.sh capture root@192.168.1.50 -b 6 -c 37 -w 160
./nanopi-recycled.sh capture root@192.168.1.50 -b 5 -c 157 -f "type mgt" -d 60 -o beacons.pcap
./nanopi-recycled.sh capture root@192.168.1.50 -b 2.4 -c 6 -s 256      # headers only
./nanopi-recycled.sh status  root@192.168.1.50
./nanopi-recycled.sh restore root@192.168.1.50                         # force Orb mode
```

Safety nets: the script refuses to start if the sensor has no other wired link (you would lose it). A remote trap restores client mode on disconnect, and a watchdog forces Orb mode back after `-m` seconds (default 30 min) no matter what. Frames stream over SSH; nothing touches the microSD.

### MCP tools

`list_sensors`, `sensor_health`, `net_status`, `wifi_link`, `wifi_scan`, `ping`, `trace_path`, `dns_lookup`, `iperf3_test`, `orb_status`, `compare_wifi`

Targets are validated, commands run over SSH with `BatchMode`, and nothing is installed on the sensor. `install-mac.sh` prints the snippet to add to `claude_desktop_config.json`.

Example prompts: *"Compare the Wi-Fi on all my sensors"*, *"Why is sensor-neo3-01 slow? Check the link, then run iperf3 to 100.64.0.5"*.

### Spectrum analyzer

![Spectrum view: Wi-Spy DBx on a NEO2, 2.4 GHz](docs/img/spectrum.png)

Plug a Wi-Spy DBx into the sensor and click **Spectrum** in the dashboard.

```bash
ssh root@192.168.1.50 'apt install -y spectools && spectool_raw -l'   # on the sensor: check the Wi-Spy is seen
./dashboard.sh                                                        # then http://127.0.0.1:8787/spectre
```

- Sources: a Wi-Spy on any sensor in `sensors.json` (over SSH), or on the laptop itself if `spectool_raw` is installed there.
- Live trace, max hold and waterfall, 2.4 and 5 GHz (Wi-Spy DBx).
- **Per-channel occupancy**: share of time each channel's energy is above the noise floor + 10 dB, with the busiest point and a "narrowband?" hint. It is energy detection, so it does not separate Wi-Fi from non-Wi-Fi.
- **Record** sweeps to `captures/` (CSV, gzip) and **Watchdog**: flags anything that rises above the 90th-percentile baseline by more than the margin, keeps running with the page closed, and logs to CSV.
- **RF Explorer (optional)**: copy `rfe_raw.py` to `/usr/local/bin/rfe_raw` on the sensor (`apt install python3-serial`). It shows up as a second source and adds 6 GHz ranges. Less sensitive than the Wi-Spy to weak or bursty Wi-Fi.

The NEO2 has a single USB port: it runs the Wi-Fi adapter **or** the Wi-Spy, not both (a powered hub may help, but not every hub works). One capture at a time per sensor.

### ESP32-C5 scan and capture

With no Wi-Fi adapter plugged in, the dashboard can **scan** and **capture** with an ESP32-C5 board on the sensor's USB port instead. The board does the radio work; the sensor only relays its serial port over SSH, and Orb keeps measuring over Ethernet.

| | Firmware | What it does |
|---|---|---|
| [`esp32c5/sensor`](esp32c5/sensor) | ESP-IDF, this repo | Scans 2.4 + 5 GHz every 10 s by default; on a `CAPTURE` command at boot, streams a pcap (radiotap: channel, signal, noise) from promiscuous mode |
| [`esp32c5/wifi-scan`](esp32c5/wifi-scan) | ESP-IDF example | Scan only (same output); kept as the minimal starting point |

**Build and flash** (on the laptop, [ESP-IDF](https://docs.espressif.com/projects/esp-idf/) v6.1 or later):

```bash
cd esp32c5/sensor
idf.py set-target esp32c5 && idf.py build
# back up the board first if it runs other firmware:
esptool --chip esp32c5 -p PORT read-flash 0 ALL backup.bin
idf.py -p PORT flash          # PORT: /dev/cu.usbmodem… on macOS
```

To flash from the sensor instead (nothing is compiled there), copy `build/esp32c5_sensor.bin` with `scp` and run `esptool --chip esp32c5 -p /dev/ttyACM0 write-flash 0x10000 esp32c5_sensor.bin` (esptool is pure Python: `pip install esptool` in a venv). Restore a backup with `esptool write-flash 0x0 backup.bin`.

**Tested on** a NanoPi NEO2 and a NanoPi NEO3 (Armbian 26.11 trixie), December 2026. Both work the same way; the NEO3 has far more headroom (2 GB of RAM against 512 MB) and took the board without a hiccup, so it is the safer pick for a demo.

**In the dashboard**, once the board is on the sensor's USB port:

- **Scan** reads one round from the board (about 15 s) and shows `source: ESP32-C5 …` under the list. Click a row to set the capture channel.
- The capture button becomes **Capture with ESP32-C5**: live Wireshark or a `.pcap` file in `captures/`. **■ Stop capture** (or the duration, or closing Wireshark) ends it.
- The helpers ([`esp32c5/host`](esp32c5/host)) are sent over SSH on each use and run with the sensor's Python standard library: nothing is installed. They never write the board's flash and refuse a serial port another program holds.

Limits:

- **20 MHz on the primary channel**, 2.4 and 5 GHz only (no 6 GHz). Wider settings are ignored and logged.
- **Frame-type filter only** (management, control, data). Narrow down further with a Wireshark display filter.
- **Frames are dropped under load**: the ESP32-C5's built-in USB port is full-speed only (12 Mb/s), on any host. In our tests roughly half the beacons of the strongest AP made it through, on the NEO2's USB 2.0 port and on the NEO3's USB 3.0 port alike. Good for demos and for following a connection, not a complete capture. Use a monitor-mode adapter for that.
- **Same single-USB-port rule**: the ESP32-C5 replaces the Wi-Fi adapter, so Orb falls back to Ethernet meanwhile.
- **Power**: the NEO2 rebooted twice right after an ESP32-C5 was plugged in (the NEO3 did not). Use a solid 5 V supply and plug or unplug USB boards with the sensor powered off.
- Opening the port resets the board, so scan and capture each start fresh. The board's own timestamps are rewritten to wall-clock time on the sensor.

### Virtual OLED

![Virtual OLED](docs/img/virtual-oled.png)

The same 128×64 frames the NanoHat displays, served as PNG on the sensor (port 8088) and shown in the center of the dashboard.

## Architecture

```
 Laptop (macOS/Linux)                          NanoPi sensor (Armbian)
 ┌──────────────────────────────┐   SSH /     ┌─────────────────────────────┐
 │ Claude ── MCP ── server.py   │  Tailscale  │ Orb ── wlan0 (metric 50)    │
 │ Browser ── dashboard.py      │ ──────────▶ │ eth0 (mgmt, metric 100)     │
 │ Wireshark ◀─ nanopi-recycled │ ◀── pcap ── │ tcpdump (monitor mode)      │
 │ diag.sh / backup-sensor.sh   │             │ oled-status (hw / web)      │
 └──────────────────────────────┘             └─────────────────────────────┘
```

## Security notes

- `sensors.json`, `reports/`, `captures/` and `backups/` are git-ignored. Keep it that way: they hold IPs, scan results and Wi-Fi passwords.
- Captures can contain other people's traffic. Only capture networks you own or are authorized to test; use `-s 256` (headers only) when you can.
- The Wi-Fi PSK is read with a hidden prompt and passed base64-encoded over SSH. It lands in netplan on the sensor (root-only) and in backups (mode 600).
- Prefer a dedicated SSH key. If you would rather not use root, run `prepare-sensor.sh` (journal read access plus `sudo` for `iw` only).

## More

- [docs/adapters.md](docs/adapters.md): tested USB Wi-Fi adapters
- [docs/hardware-neo2.md](docs/hardware-neo2.md): NEO2 hardware inventory (SoC, RAM, storage, USB, Wi-Fi, OLED) and its constraints
- [docs/gotchas.md](docs/gotchas.md): everything that bit me, so it doesn't bite you

## Credits

Built on the shoulders of the [WLAN Pi](https://www.wlanpi.com) project and community, [Armbian](https://www.armbian.com), [Orb](https://orb.net), [Tailscale](https://tailscale.com), [luma.oled](https://github.com/rm-hull/luma.oled) and the [Model Context Protocol](https://modelcontextprotocol.io). Not affiliated with any of them.

Will present at #WLPC Phoenix 2027 (February 16–18, 2027): *"Recycling the Original WLAN Pi: Orb Sensor, Frame Capture and Spectrum Analyzer"*.

## License

MIT. See [LICENSE](LICENSE).
