# cap-power: keep your CardputerZero Cap asleep until an app needs it

`cap-power` lets you leave a Cap fitted without draining the battery. The Cap is unpowered or asleep while nothing uses it, and it wakes when an app needs it. It works on the stock CardputerZero OS and on Gh0st OS, and alongside the Store apps that switch the Cap on by themselves.

| Cap | Support | Resources |
|---|---|---|
| Cap LoRa-1262 (SX1262 + AT6668 GNSS) | tested on hardware | `gnss`, `lora` |
| Cap CC1101 (CC1101 + ST25R3916 NFC) | **experimental**: pins confirmed from other apps' sources, not yet run with cap-power (please run `cap-power report`) | `subghz`, `nfc` |

## What it saves (Cap LoRa-1262, measured at the battery)

| State | Extra current |
|---|---|
| Cap powered and unmanaged | about +51 mA (about 21% less idle runtime) |
| LoRa in use, GNSS in standby | about +8–11 mA |
| GNSS in standby, radio asleep (warm mode) | about +7 mA |
| Cap off (default whenever nothing needs it) | 0 |

## Install

```bash
sudo apt install ./cap-power_0.4.0-1_arm64.deb
```

Releases and hardware reports: <https://github.com/swares/cap-power>.

The background service (capd) runs **without root**, as an unprivileged system user with only the groups for the Cap's devices (gpio, spi, i2c, dialout). A tmpfiles rule lets the `gpio` group switch the Cap's 5 V supply; many Store apps ship the same rule.

Install and remove the Cap only with the device **powered off**, and always fit the LoRa antenna first.

## The Cap Power app

Open **Cap Power** from the launcher (stock or Gh0st). It shows:
- which Cap is fitted, whether it's powered, and battery %/mA
- each part's state (off / idle / running / sleep / standby / active) and what is using it

| Setting | Values | What it does |
|---|---|---|
| Mode | Auto / On / Off | on demand / always powered / never powered |
| GNSS when idle | Warm / Off | after the last GPS user: standby for the warm time, or Cap off |
| Warm time | 1–60 min | how long Warm keeps the GPS in standby |

Keys: **Up/Down** (or `;` `.`) select a setting, **Left/Right** (or `,` `/`, Enter) change it, **hold Esc** (or `` ` ``) to exit. The app needs no root; it talks to the capd service. `cap-power status` shows the same information in a terminal.

## How apps get the Cap: usually nothing to do

capd powers the Cap whenever any of these is true:

1. **A known app is running.** capd ships a list of the CardputerZero Store apps that use a Cap (`/usr/share/cap-power/known-apps.list`, by package name). It notices when one starts and powers the parts that app uses. Where the kernel sends process events, this happens within milliseconds. Otherwise a light scan of new processes runs every second (`cap-power status` shows `app detection: proc-connector` or `scan`). `cap-power log` shows how and how fast each app was recognised. `cap-power apps` shows the known apps you have installed and which are running.
2. **A program has the Cap's devices open** (auto mode): `/dev/spidev0.1` (LoRa or Sub-GHz), `/dev/ttyS0` (GNSS), `/dev/spidev0.2` (NFC). This also covers apps that aren't on the list. Caveat: such a program's very first access can happen before the Cap is ready. If it fails right after starting, start it again, or add it as described under "For app developers".
3. **`cap-power use`, a systemd service hold, or the socket API.**

gpsd and meshtasticd are covered by auto mode as soon as they open the Cap. For a head start (the Cap ready *before* they open it), see the optional extras under "gpsd and meshtasticd".

**Apps that switch the Cap on by themselves.** Most Store apps write `/sys/class/leds/ext_5v_out` directly. capd works alongside them:
- If an app switches the Cap on, capd takes over. It never puts a part to sleep while a program has that part's device open, and it switches the Cap off only after no program uses it and the delay (`GRACE`, 30 s) has passed.
- If an app switches the Cap off and it is the only user (normally because it's exiting), capd accepts that. If another app, a `cap-power use` lease, a hold or Mode On still needs the Cap, capd switches it back on and logs it.

Set `EXTERNAL_RAIL=ignore` in `/etc/default/cap-power` to leave such apps completely alone.

**Nothing is put to sleep the moment the Cap powers up**, because an app may already be talking to it. The GNSS goes to standby a few seconds after a power-up it wasn't needed for (`GNSS_IDLE_AFTER_POWERUP`). The radio goes to sleep only after `GRACE` with nobody holding it open. Warm hold applies only after the GNSS was actually used.

| Command | What it does |
|---|---|
| `cap-power status` | profile, mode, power, each part's state and users, running apps, battery current |
| `cap-power apps [-v]` | known Cap apps installed (with their programs when `-v` is given), and which are running |
| `cap-power mode auto\|on\|off` | on demand / always powered / never powered |
| `cap-power set GNSS_MODE warm\|off` | warm: GNSS standby for `WARM_HOLD` after use (fast wake). off: Cap off (next fix is a ~23 s cold start) |
| `cap-power set WARM_HOLD 600` / `cap-power set GRACE 30` | seconds |
| `cap-power log [-f]` | capd's recent log (`-f` follows it). Kept in RAM at `/run/cap/capd.log`, so it works on images without a system journal, such as Gh0st OS. |
| `cap-power probe` | quick hardware check |
| `cap-power report` | full hardware and power report to share (unplug USB-C first so current can be measured) |

Defaults live in `/etc/default/cap-power`. Changes made with `cap-power set` or `cap-power mode` are kept in `/var/lib/cap-power`.

## For app developers: one line, and it just works

Pick one:

| Where | Add | Behaviour |
|---|---|---|
| your launcher entry's `Exec=` | `Exec=/usr/bin/cap-power use lora -- /usr/bin/myapp` | **guaranteed:** the Cap is ready before your program starts, and released when it exits. If capd isn't running, your program still starts. Needs cap-power installed, so add `Depends: cap-power`. |
| your launcher entry (`.desktop`) | `X-Cap-Resources=lora;gnss` | capd powers those parts when your `Exec` program starts: within milliseconds where the kernel sends process events, otherwise within about 1 s. Harmless where cap-power isn't installed, so this is the best choice for Store apps. If your app needs the Cap in its first second, use `cap-power use` instead. |
| a file in your package | `/usr/share/cap-power/apps.d/myapp.conf` with `exec=/usr/bin/myapp` and `resources=lora` | the same as above, for services and programs without a launcher entry |
| a systemd unit | `ExecStartPre=-/usr/bin/cap-power hold myapp lora` and `ExecStopPost=-/usr/bin/cap-power unhold myapp` | held for the service's lifetime |

Resources: `lora`, `gnss` (Cap LoRa-1262); `subghz`, `nfc` (Cap CC1101). Resources that don't exist on the fitted Cap are ignored.

You don't need to write `ext_5v_out` yourself. If you do, capd works alongside it (see above).

**When your app starts:**
- `lora`: the SX1262 is awake (STDBY_RC) and the antenna switch (PI4IOE5V6408 P0) is on.
- `gnss`: NMEA is streaming on `/dev/serial0` at 115200.
- `subghz`: the CC1101 is awake.
- `nfc`: the Cap is powered; enable the ST25R3916's oscillator yourself.

**Socket API:** `/run/cap/ctl` (Unix stream socket, open to all local users). Send one JSON object per line and read one JSON reply per line:

```
{"op":"acquire","res":["lora"],"tag":"my-app"}  ->  {"ok":true,"lease":7,"profile":"lora1262"}
```

The lease lasts until you send `{"op":"release","lease":7}` or close the connection, so a crash releases it too. Other ops: `status`, `apps`, `mode`, `set`, `hold`/`unhold`, `probe`, `report`. Live state is in `/run/cap/status.json`, with a flat `key=value` copy in `/run/cap/status.txt`.

Missing a Store app from the list? Open an issue at <https://github.com/swares/cap-power/issues>.

## gpsd and meshtasticd

Auto mode wakes the GNSS when gpsd opens it, and powers the radio when meshtasticd opens it. Two optional extras give them the Cap before they open it. They aren't installed automatically, because each changes another package's configuration (`/usr/share/cap-power/extras/README`):

- gpsd device hook: `sudo ln -s /usr/lib/cap-power/gpsd-device-hook /etc/gpsd/device-hook`, and `DEVICES="/dev/serial0"` in `/etc/default/gpsd`.
- meshtasticd: copy `/usr/share/cap-power/extras/meshtasticd-cap-power.conf` to `/etc/systemd/system/meshtasticd.service.d/cap-power.conf`, then run `sudo systemctl daemon-reload`.

Don't run gpsd with `-n`, which would keep the GNSS open and powered forever.

## Cap CC1101 (experimental)

Pins, confirmed from the ZeroSub and SubGHz apps' sources and M5Stack's reference apps:

| Signal | Zero pin |
|---|---|
| CC1101 CS | G7 (CE1, `/dev/spidev0.1`) |
| GDO0 | G15 |
| RF_SW0 | G14 (RF_SW1 is driven by the CC1101's own GDO2 pin) |
| POWER_EN | G26, active high; the Cap needs about 1.5 s after power-on before it answers |
| NFC (ST25R3916) | `/dev/spidev0.2` via M5Stack's `spi0-spidev2-gpio22-overlay` (CS2 = G22), SPI mode 1; IRQ on G23 |

**Power is never switched off on this Cap once it's on.** It shares its SPI bus with the display, and cutting its supply can freeze the screen; M5Stack's own Cap-CC1101 apps never switch it off either. Instead, capd puts both chips to sleep (about 140 µA) when they aren't used. On this profile, G14 and G15 aren't available for the serial port or gpsd.

**If you own one, please run `cap-power report` and submit the file.**

## Gh0st OS

capd is a system service, so Gh0st's app sandbox doesn't affect it. Gh0st's isolation notes say sandboxed apps keep their user, groups and devices, and that a socket a service opens to them is open to every app, so the Cap Power app and `cap-power use` reach `/run/cap/ctl`. This is tested on hardware on Gh0st OS. The official CardputerZero image is not tested yet; support there is based on its documentation and app template (same launcher entries, same Debian base).

**Without root, capd counts opens and closes of the Cap's devices** (kernel file notifications) rather than reading other processes' file tables. So for a program run by another user, `cap-power status` shows `auto:(device open)` instead of the program's name.

## Known gaps

- Whether satellite data survives GNSS standby (hot fix) isn't measured yet.
- The maximum `PCAS12` duration isn't measured; capd re-sends standby every `GNSS_STANDBY_SECS` (600 s, a value that has been tested).
- Leakage into an unpowered Cap through the shared SPI/UART pins isn't measured yet.
- The known-apps list was built from the Store's descriptions and the sources of 14 apps. Entries for the other apps are based on their descriptions.

## Uninstall

`sudo apt remove cap-power`. Stopping the service switches a Cap LoRa-1262 off; a Cap CC1101 is left powered with both chips asleep.
