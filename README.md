# cap-power

Keep a **CardputerZero** Cap installed without draining the battery. The Cap stays unpowered or asleep while nothing uses it, and wakes when an app needs it. Works on the stock CardputerZero OS and Gh0st OS.

![Cap Power app](docs/screenshot.png)

| Cap | Support | Resources |
|---|---|---|
| Cap LoRa-1262 (SX1262 LoRa + AT6668 GNSS) | tested on hardware | `gnss`, `lora` |
| Cap CC1101 (CC1101 Sub-GHz + ST25R3916 NFC) | **experimental**: pins confirmed from other apps' sources, not yet run with cap-power (please send a `cap-power report`) | `subghz`, `nfc` |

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
sudo apt install ./cap-power_0.4.0-2_arm64.deb
```

Open **Cap Power** from the launcher (reboot if it doesn't show up yet), or use `cap-power status` in a terminal. Fit or remove a Cap only with the device powered off, and always fit the LoRa antenna first.

## How apps get the Cap: usually nothing to do

- **About 40 Store apps that use a Cap are recognised when they start** (Meshtastic and MeshCore clients, APRS, LoRa scanners, GPS and mapping apps, Sub-GHz and NFC tools). capd powers the parts each one uses, within milliseconds where the kernel reports process starts, otherwise within about a second. See `cap-power apps`.
- **cap-power works alongside apps that switch the Cap on themselves** (most Store apps write `ext_5v_out`). capd takes over the switch-on, never puts a part to sleep while a program has its device open, and turns the Cap off after no program uses it. An app switching the Cap off as it exits is respected; capd only switches it back on if something else still needs it.
- **`cap-power log`** shows what capd is doing, even on images without a system journal (Gh0st OS).
- **Auto mode** powers the Cap when any program opens its devices, so unlisted apps work too. Caveat: such an app's very first access can happen before the Cap is ready.
- **gpsd and meshtasticd** are covered by auto mode; optional extras give them the Cap before they open it (see the docs).
- **No root:** the background service runs as an unprivileged system user, with only the groups for the Cap's devices.

### For app developers: one line

- In your `.desktop` file: `X-Cap-Resources=lora;gnss`. Harmless without cap-power, so it's best for Store apps.
- Or in your `Exec`: `Exec=/usr/bin/cap-power use lora -- /usr/bin/myapp`. This guarantees the Cap is ready before your app starts; it needs `Depends: cap-power`.
- Or ship `/usr/share/cap-power/apps.d/myapp.conf` containing `exec=/usr/bin/myapp` and `resources=lora`.

There is also a JSON socket API at `/run/cap/ctl`. Missing a Store app from the list? [Open an issue](https://github.com/swares/cap-power/issues).

Full user and developer documentation: [`pkg/usr/share/doc/cap-power/README.md`](pkg/usr/share/doc/cap-power/README.md) (installed to `/usr/share/doc/cap-power/`).

## Hardware reports (please!)

If you own a Cap, especially the **Cap CC1101**, run this on battery (USB-C unplugged):

```bash
cap-power report
```

Then open an [issue](https://github.com/swares/cap-power/issues/new?labels=hardware-report) with the file it writes. It checks power-enable polarity, chip identities and current in each state.

## Build from source

```
pkg/                      files installed by the .deb (capd daemon, cap-power CLI, systemd unit, tmpfiles rule, config, launcher entry, extras)
store/ + app-builder.json CardputerZero Store listing (icon, screenshots, metadata)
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
- Tested on hardware on **Gh0st OS** only; not yet on the official CardputerZero image (support there is based on its documentation and app template: same launcher entries, same Debian base).
- The known-apps list was built from Store descriptions plus the sources of 14 apps. Coexistence with those apps is tested in simulation; real Store apps have not yet been tested on hardware.
- Cap CC1101: power is never switched off once on (it shares SPI with the display); its chips sleep instead (about 140 µA).

Maintainer: Scott Wares <waresscott@gmail.com>

## License

MIT, see [LICENSE](LICENSE). The app statically links [LVGL](https://github.com/lvgl/lvgl) v9.5.0, which is also MIT licensed.
