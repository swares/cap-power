# cap-power: keep your CardputerZero Cap asleep until an app needs it

`cap-power` lets you leave a Cap fitted without draining the battery. The Cap is unpowered or asleep while nothing uses it, and it wakes when an app needs it. It works on the stock CardputerZero OS and on Gh0st OS.

| Cap | Support | Resources |
|---|---|---|
| Cap LoRa-1262 (SX1262 + AT6668 GNSS) | tested | `gnss`, `lora` |
| Cap CC1101 (CC1101 + ST25R3916 NFC) | **experimental, untested** (please run `cap report`) | `subghz`, `nfc` |

## What it saves (Cap LoRa-1262, measured at the battery)

| State | Extra current |
|---|---|
| Cap powered and unmanaged | about +51 mA (about 21% less idle runtime) |
| GNSS in standby, radio asleep (warm mode) | about +7 mA |
| Cap off (default whenever nothing needs it) | 0 |

## Install

```bash
sudo apt install ./cap-power_0.2.0-1_arm64.deb
```

Releases and hardware reports: <https://github.com/swares/cap-power>.

## The Cap Power app

Open **Cap Power** from the launcher (stock or Gh0st). It shows:
- which Cap is fitted, whether it's powered, and battery %/mA
- each part's state (off / sleep / standby / active) and which app is using it

| Setting | Values | What it does |
|---|---|---|
| Mode | Auto / On / Off | on demand / always powered / never powered |
| GNSS when idle | Warm / Off | after the last GPS user: standby for the warm time, or Cap off |
| Warm time | 1–60 min | how long Warm keeps the GPS in standby |

Keys: **Up/Down** (or `;` `.`) select a setting, **Left/Right** (or `,` `/`, Enter) change it, **hold Esc** (or `` ` ``) to exit. The app needs no root; it talks to the capd service.

`cap status` shows the same information in a terminal.

Install and remove the Cap only with the device **powered off**, and always fit the LoRa antenna first.

## Everyday use

You usually don't need to do anything:
- **gpsd clients** (any GPS app that uses gpsd) wake the GNSS automatically through the gpsd device hook.
- **Auto mode** (on by default) powers the Cap whenever any program opens `/dev/spidev0.1` or `/dev/ttyS0`. **Caveat:** such a program's very first access can happen before the Cap is ready. If an app fails right after starting, start it again, or launch it with `cap use`.

| Command | What it does |
|---|---|
| `cap status` | profile, mode, power, each resource's state and users, battery current |
| `cap mode auto\|on\|off` | on demand / always powered / never powered |
| `cap set GNSS_MODE warm\|off` | warm: GNSS standby for `WARM_HOLD` after use (fast wake). off: Cap off (next fix is a ~23 s cold start) |
| `cap set WARM_HOLD 600` / `cap set GRACE 30` | seconds |
| `cap probe` | quick hardware check |
| `cap report` | full hardware and power report to share (unplug USB-C first so current can be measured) |

Defaults live in `/etc/default/cap-power`. Changes made with `cap set` or `cap mode` are kept in `/var/lib/cap-power`.

## For app developers

The most reliable way: wrap your program so the Cap is ready before it starts and released when it exits:

```
cap use lora -- /usr/bin/my-lora-app --args
cap use gnss,lora -- /usr/bin/my-tracker
```

In a systemd unit: `ExecStart=/usr/bin/cap use lora -- /usr/bin/my-lora-app`.

If capd isn't running, `cap use` prints a warning and runs your program anyway.

**Socket API:** `/run/cap/ctl` (Unix stream socket, open to all local users). Send one JSON object per line and read one JSON reply per line:

```
{"op":"acquire","res":["lora"],"tag":"my-app"}  ->  {"ok":true,"lease":7,"profile":"lora1262"}
```

The lease lasts until you send `{"op":"release","lease":7}` or close the connection, so a crash releases it too. Other ops: `status`, `mode`, `set`, `hold`/`unhold` (named holds), `probe`, `report`. Live state is in `/run/cap/status.json`, with a flat `key=value` copy in `/run/cap/status.txt`.

**When your lease starts:**
- `lora`: the SX1262 is awake (STDBY_RC) and the antenna switch (PI4IOE5V6408 P0) is on.
- `gnss`: NMEA is streaming on `/dev/serial0` at 115200.
- `subghz`: the CC1101 is woken from power-down; the Cap's POWER_EN (G26) is on.

Don't run gpsd with `-n` (it would keep the GNSS open and powered forever).

## gpsd

Point gpsd at the Cap's GNSS in `/etc/default/gpsd`: `DEVICES="/dev/serial0"`. The package links `/etc/gpsd/device-hook` to its hook, unless you already have a hook; in that case it prints a line to add to yours.

## Cap CC1101 (experimental)

The pins below are inferred from M5Stack's documentation by connector position, and are **not verified**:

| Signal | Zero pin |
|---|---|
| CC1101 CS | G7 (CE1, `/dev/spidev0.1`) |
| GDO0 | G15 |
| RF_SW0 | G14 |
| POWER_EN | G26 (assumed active high) |
| NFC IRQ | G23 |
| NFC CS | G22 (not a hardware chip select; manual) |

RF_SW1 isn't on the connector. On this profile, G14 and G15 are taken off the UART, so the serial port and gpsd are not available.

**If you own one, please run `cap report` and submit the file.** It checks the POWER_EN polarity, the CC1101 and ST25R3916 identity, and the current in each state.

## Gh0st OS

capd is a system service, so Gh0st's app sandbox doesn't affect it. Gh0st's isolation notes say sandboxed apps keep their user, groups and devices, and that a socket a root service opens to them is open to every app. So the Cap Power app and `cap use` should reach `/run/cap/ctl` from the sandbox. This isn't tested on a device yet; if the app says "Service not running" while `cap status` works in a terminal, please report it.

## Known gaps

- GNSS standby uses `$PCAS12,<s>` and wakes on `$PCAS10,9`. Whether satellite data survives standby (hot fix) isn't measured yet.
- The maximum `PCAS12` duration isn't measured; capd re-sends standby every `GNSS_STANDBY_SECS` (600 s, a value that has been tested).
- Leakage into an unpowered Cap through the shared SPI/UART pins isn't measured yet.

## Uninstall

`sudo apt remove cap-power`. Stopping the service switches the Cap off.
