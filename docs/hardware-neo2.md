# Hardware inventory: NanoPi NEO2 (ex-WLAN Pi)

Read-only inventory of the reference sensor (`orb-neo2-01`), taken on 2026-12-17 over SSH. Nothing was changed on the board to collect it.

## System

| | |
|---|---|
| Board (Armbian) | `nanopineo2black`: "NanoPi Neo 2 Black", family `sun50iw2` |
| Board (device tree) | `friendlyarm,nanopi-neo-core2`: "FriendlyARM NanoPi NEO Core2" |
| SoC | Allwinner H5 (`allwinner,sun50i-h5`), 4 × Cortex-A53, arm64 |
| OS | Armbian 26.11.0-trunk (nightly image), Debian 13 "trixie" |
| Kernel | `6.18.57-current-sunxi64` (branch `current`) |
| Temperature | CPU 29 °C, GPU 32 °C (idle, no case fan) |

Note: the board name in the Armbian image and the model in the device tree don't match. The board runs fine this way, but keep it in mind when you pick an image or a DT overlay.

## Memory

| | |
|---|---|
| RAM | 468 MiB usable (512 MB board); about 310 MiB available with Orb, Tailscale and the status screen running |
| Swap | `zram0`: 1.4 GiB, zstd-compressed, in RAM (no swap on the microSD) |
| Logs | `zram1`: 50 MiB at `/var/log` (Armbian ramlog, synced to the card periodically) |
| tmpfs | `/tmp` and `/dev/shm`: 234 MiB each (both in RAM) |

Top resident processes: `tailscaled` (~8 %), `orb` (~8 %), `oled-status` Python (~6 %).

## Storage

| | |
|---|---|
| Boot / root | microSD `mmcblk0`, 14.6 GiB (card reports "NCard"), one ext4 partition |
| Usage | 1.9 GB of 15 GB (14 %) |
| Mount options | `rw,relatime,errors=remount-ro,commit=120` (Armbian default, fewer writes) |

## Network interfaces

| Interface | Driver | Role |
|---|---|---|
| `end0` | `dwmac-sun8i` (on-board Ethernet) | Management, route metric 100. The board is Gigabit, but this link **negotiated 100 Mb/s full duplex** (check the cable or switch port). |
| `wlan0` | `rtw88_8812au` (USB) | Orb measurements, route metric 50 (default route) |
| `tailscale0` | Tailscale | Remote access (`ssh neo2`) |
| `usb0` | `g_cdc` (USB gadget) | Micro-USB OTG port running as a CDC gadget (serial + Ethernet). Down, nothing attached. |

## USB

| Bus | Controller | Device |
|---|---|---|
| 1 | EHCI (480 Mb/s) | empty |
| 2 | EHCI (480 Mb/s) | **RTL8812AU** Wi-Fi adapter (`0bda:8812`) on the single USB-A port |
| 3, 4 | OHCI (12 Mb/s) | empty (USB 1.1 companions) |

The micro-USB port is the OTG controller (`musb-hdrc`), configured as a gadget. It is not a second host port.

## Wi-Fi adapters

| Interface | Adapter / chipset | USB ID | Driver (in-tree) | Bands | Streams / widths | Interface modes (`iw list`) | Monitor |
|---|---|---|---|---|---|---|---|
| `wlan0` (`phy1`) | Realtek RTL8812AU, 802.11ac 2T2R | `0bda:8812` | `rtw88_8812au` (+ `rtw88_8812a`, `rtw88_88xxa`, `rtw88_usb`, `rtw88_core`) | 2.4 GHz (HT) and 5 GHz (HT + VHT); no 6 GHz | 2×2, 20/40/80 MHz (no 160 or 80+80) | IBSS, managed, AP, AP/VLAN, monitor | ✅ listed by `iw` (not exercised during this inventory) |

Details from `iw phy phy1 info`:

- **Antennas**: TX 0x3 / RX 0x3 (both chains on).
- **2.4 GHz**: HT20/HT40, MCS 0-15, channels 1-11 enabled, 12-14 disabled (CA regulatory domain).
- **5 GHz**: VHT MCS 0-9 on 1 and 2 streams, up to 780 Mb/s, short GI at 80 MHz, SU/MU beamformee. Channels 36-48 and 149-165 enabled, 52-144 enabled with radar detection (DFS), 120-128 disabled.
- **Interface combinations: not supported.** The adapter can't run a managed interface and a monitor interface at the same time. That is why `nanopi-recycled.sh` switches `wlan0` into monitor mode for a capture and back to managed mode afterwards: Orb stops measuring during a capture.
- The driver is the in-kernel `rtw88` (no DKMS, nothing to compile on the board).
- Regulatory domain: `CA` (DFS-FCC).

At the time of the inventory the adapter was associated in managed mode on 5 GHz channel 36, 20 MHz wide.

## NanoHat OLED (I2C)

`i2c-tools` is installed. Two I2C buses exist (`i2c-0`, `i2c-1`, `mv64xxx`). A read-only scan (`i2cdetect -y -r`) found:

| Bus | Address | Device |
|---|---|---|
| `i2c-0` | `0x3c` | SSD1306-class OLED: the **NanoHat OLED** is present |
| `i2c-1` | none | nothing |

The `oled-status` service drives it (`OLED_MODE=both`, bus 0, address `0x3c`) and also serves the virtual screen on port 8088.

## Constraints

**RAM.** With 468 MiB usable and about 310 MiB free, keep the sensor lean:

- Don't compile on the board: no `make`, no DKMS, no `pip install` that builds a C extension. Use Debian/Armbian packages or prebuilt aarch64 wheels, or cross-build on the laptop (e.g. Docker `--platform linux/arm64`) and copy the binary over.
- The zram swap is compressed RAM. It absorbs short peaks, but it doesn't add real memory.
- Keep the processing on the laptop. The sensor only runs Orb, Tailscale, the status screen and, when asked, `tcpdump`, `spectool_raw` or `rfe_raw`.

**USB.** There is a single USB-A host port (USB 2.0, 480 Mb/s shared):

- It holds **one** of the following at a time: the Wi-Fi adapter (Orb + capture), the Wi-Spy DBx or the RF Explorer (spectrum). Unplug the Wi-Fi adapter to run the spectrum view, and Orb loses its Wi-Fi link meanwhile.
- A USB hub tried on this board was not recognized at all. If you try another one, use a powered hub.
- USB 2.0 caps real Wi-Fi throughput around 300 Mb/s, whatever the adapter's PHY rate.
- The micro-USB port is a gadget port, not a second host port.

**Storage.** The microSD is the only storage and the weakest part of the board:

- Logs, `/tmp` and swap live in RAM (zram/tmpfs) to save writes. Don't move them to the card.
- Captures (`nanopi-recycled.sh`) and spectrum recordings (`spectrum.py`) stream to the laptop over SSH. Nothing should write continuously to the card.
- Watch that `/tmp` and `/var/log` stay small: they eat RAM.
- Use a good-quality card and keep a backup (`backup-sensor.sh`). A failing card is the most common cause of a "dead" NanoPi.

**Ethernet.** The management link must stay up during a capture (`nanopi-recycled.sh` refuses to start otherwise). At 100 Mb/s it is enough for SSH, headers-only captures and spectrum sweeps. A full-frame capture on a busy channel can saturate it.
