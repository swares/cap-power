# cap-power

Keep a **CardputerZero** Cap installed without draining the battery. The Cap stays unpowered or asleep while nothing uses it, and wakes when an app needs it. Works on the stock CardputerZero OS and Gh0st OS.

![Cap Power app](docs/screenshot.png)

| Cap | Support | Resources |
|---|---|---|
| Cap LoRa-1262 (SX1262 LoRa + AT6668 GNSS) | tested on hardware | `gnss`, `lora` |
| Cap CC1101 (CC1101 Sub-GHz + ST25R3916 NFC) | **experimental, untested**: please send a `cap report` | `subghz`, `nfc` |

## What it saves (Cap LoRa-1262, measured at the battery)

| State | Extra current |
|---|---|
| Cap powered and unmanaged (no cap-power) | about +51 mA (about 21% less idle runtime) |
| LoRa in use, GNSS in standby | about +8–11 mA |
| GNSS in warm standby, radio asleep | about +7 mA |
| Cap off (whenever nothing needs it) | 0 |

## Install

Download the `.deb` from [Releases](https://github.com/swares/cap-power/releases), then:

```bash
sudo apt install ./cap-power_0.2.0-2_arm64.deb
```

Open **Cap Power** from the launcher (reboot if it doesn't show up yet), or use `cap status` in a terminal. Fit or remove a Cap only with the device powered off, and always fit the LoRa antenna first.

## How apps get the Cap

- **GPS apps using gpsd** wake the GNSS automatically (gpsd device hook). Set `DEVICES="/dev/serial0"` in `/etc/default/gpsd`.
- **Auto mode** (default) powers the Cap when any program opens `/dev/spidev0.1` or `/dev/ttyS0`. Caveat: that program's very first access can happen before the Cap is ready; if it fails at startup, start it again or use `cap use`.
- **App developers:** `cap use lora -- /usr/bin/my-app` guarantees the Cap is ready before your app starts and releases it when the app exits. There is also a small JSON socket API at `/run/cap/ctl`.

Full user and developer documentation: [`pkg/usr/share/doc/cap-power/README.md`](pkg/usr/share/doc/cap-power/README.md) (installed to `/usr/share/doc/cap-power/`).

## Hardware reports (please!)

If you own a Cap, especially the **Cap CC1101**, run this on battery (USB-C unplugged):

```bash
cap report
```

Then open an [issue](https://github.com/swares/cap-power/issues/new?labels=hardware-report) with the file it writes. It checks power-enable polarity, chip identities and current in each state.

## Build from source

```
pkg/                      files installed by the .deb (capd daemon, cap CLI, gpsd hook, systemd unit, config, launcher entry)
app/                      "Cap Power" LVGL v9.5 app (C)
DEBIAN/                   package metadata and maintainer scripts
build.sh                  -> dist/cap-power_<ver>_arm64.deb  (cross-builds the app)
test/sim_test.sh          end-to-end test of capd + cap with simulated hardware
```

On Debian/Ubuntu: `sudo apt install cmake ninja-build gcc-aarch64-linux-gnu g++-aarch64-linux-gnu dpkg`, then `./build.sh` (it downloads LVGL v9.5.0) and `test/sim_test.sh`.

App screenshots without a device: `cmake -S app -B build/shot -DCAP_SCREENSHOT=ON && cmake --build build/shot`, then `build/shot/cap-power-shot status.txt out.ppm`.

## Known gaps

- Whether the GNSS keeps satellite data through standby (hot fix) isn't measured yet.
- The maximum `$PCAS12` standby duration isn't measured; capd re-arms every 600 s.
- Leakage into an unpowered Cap through the shared SPI/UART pins isn't measured yet.
- Gh0st OS: tested with the Gh0st launcher on the stock image, not yet on the standalone Gh0st image.

Maintainer: Scott Wares <waresscott@gmail.com>

## License

MIT, see [LICENSE](LICENSE). The app statically links [LVGL](https://github.com/lvgl/lvgl) v9.5.0, which is also MIT licensed.
