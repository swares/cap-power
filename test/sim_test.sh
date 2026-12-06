#!/usr/bin/env bash
# Simulated end-to-end test of capd + cap (no hardware). Usage: test/sim_test.sh
# Exec-watch tests need root (kernel process events) or fall back to the /proc scan.
set -u
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
T=$(mktemp -d)
export CAP_SIM=1 CAP_RUN_DIR=$T/run CAP_STATE_DIR=$T/state CAP_CONF=$T/conf CAP_SHARE_DIR=$T/share
export CAP_SIM_RAIL_FILE=$T/rail
mkdir -p "$T/share" "$T/apps.d" "$T/desktop" "$T/dpkg" "$T/bin"
touch "$T/spidev" "$T/tty" "$T/spidev2"
echo 0 >"$T/rail"
cat >"$T/conf" <<C
GRACE=2
WARM_HOLD=4
GNSS_IDLE_AFTER_POWERUP=1
GNSS_STANDBY_SECS=60
SPI_DEV=$T/spidev
NFC_SPI_DEV=$T/spidev2
GNSS_DEV=$T/tty
APP_DESKTOP_DIRS=$T/desktop
APP_CONF_DIRS=$T/apps.d
DPKG_INFO=$T/dpkg
REPORT_URL=https://github.com/swares/cap-power/issues/new
C
# three fake apps, one per registration method
# exitapp behaves like the Store apps: opens the radio, then on exit restores ext_5v_out to 0
printf '#!/usr/bin/env python3\nimport time\nf=open("%s")\ntime.sleep(1.5)\nopen("%s","w").write("0")\ntime.sleep(1)\n' "$T/spidev" "$T/rail" >"$T/bin/exitapp"; chmod +x "$T/bin/exitapp"
printf 'name=exitapp\nexec=%s\nresources=lora\n' "$T/bin/exitapp" >"$T/apps.d/exitapp.conf"
for a in myapp deskapp storeapp; do
  printf '#!/usr/bin/env python3\nimport time\ntime.sleep(2.5)\n' >"$T/bin/$a"; chmod +x "$T/bin/$a"
done
printf 'name=myapp\nexec=%s\nresources=lora\n' "$T/bin/myapp" >"$T/apps.d/myapp.conf"
printf '[Desktop Entry]\nType=Application\nName=Desk\nExec=%s\nX-Cap-Resources=gnss\n' "$T/bin/deskapp" >"$T/desktop/deskapp.desktop"
printf '%s\n' "$T/bin/storeapp" >"$T/dpkg/fakestore.list"
printf 'fakestore lora  Fake Store App\n' >"$T/share/known-apps.list"

CAP="python3 $ROOT/pkg/usr/bin/cap-power"
FAIL=0
start() { python3 "$ROOT/pkg/usr/lib/cap-power/capd.py" 2>>"$T/capd.log" & PID=$!; for _ in $(seq 50); do [ -S $T/run/ctl ] && break; sleep 0.1; done; }
stop()  { kill $PID 2>/dev/null; wait $PID 2>/dev/null; [ ! -S $T/run/ctl ] || { echo "  FAIL socket left behind"; FAIL=1; }; }
st()    { $CAP status --json | python3 -c "import json,sys;s=json.load(sys.stdin);print(eval(sys.argv[1],{},{'s':s}))" "$1"; }
check() { local got; got=$(st "$1"); if [[ "$got" == "$2" ]]; then echo "  ok   $3"; else echo "  FAIL $3: $1 = '$got' (want '$2')"; FAIL=1; fi; }
railfile() { local got; got=$(cat "$T/rail"); if [[ "$got" == "$1" ]]; then echo "  ok   $2"; else echo "  FAIL $2: rail file '$got' (want '$1')"; FAIL=1; fi; }

echo "== lora1262 profile"
start
check "s['profile']" lora1262 "detected LoRa-1262 via 0x43"
check "s['rail']" False "rail off at start"
grep -q '^profile=lora1262$' "$T/run/status.txt" && grep -q '^res=lora|off|$' "$T/run/status.txt" && echo "  ok   status.txt for the app" || { echo "  FAIL status.txt"; FAIL=1; }
check "s['apps_known']" 4 "4 known apps (apps.d x2, X-Cap-Resources, Store list)"
echo "-- cap-power use lora: fast power-up, nothing slept at power-up"
$CAP use lora --tag demo -- python3 -c "import time;time.sleep(2.5)" & J=$!
sleep 0.5
check "s['rail']" True "rail on while app runs"
check "s['resources']['lora']['state']" active "lora active"
check "s['resources']['gnss']['state']" running "gnss left running at power-up (not slept yet)"
sleep 1.2
check "s['resources']['gnss']['state']" standby "gnss to standby after GNSS_IDLE_AFTER_POWERUP"
wait $J; sleep 0.5
check "'release:lora' in s['timers']" True "grace timer after app exit"
sleep 2.5
check "s['rail']" False "rail off after grace"
railfile 0 "sysfs rail really off"
echo "-- open-device protection: radio not slept while a process has it open"
$CAP set AUTO_DETECT_OPENS no >/dev/null
python3 -c "import time;f=open('$T/spidev');time.sleep(5)" & H=$!
$CAP hold t gnss
sleep 3
check "s['resources']['lora']['state']" idle "lora NOT slept: spidev held by another process"
kill $H; wait $H 2>/dev/null; sleep 3.5
check "s['resources']['lora']['state']" sleep "lora slept once nobody holds it"
$CAP unhold t; $CAP set AUTO_DETECT_OPENS yes >/dev/null; sleep 7
check "s['rail']" False "rail off afterwards (warm hold ended)"
echo "-- an app switches the Cap on by itself (ext_5v_out)"
echo 255 >"$T/rail"; sleep 1.5
check "s['rail']" True "external switch-on adopted"
check "s['resources']['lora']['state']" idle "nothing touched right away"
sleep 3
check "s['rail']" False "turned off after GRACE with no users"
railfile 0 "sysfs rail off again"
echo "-- an app switches the Cap off while capd has a user"
$CAP use lora --tag keeper -- python3 -c "import time;time.sleep(3)" & J=$!
sleep 0.6; echo 0 >"$T/rail"; sleep 1.5
check "s['rail']" True "rail switched back on for the user"
railfile 255 "sysfs rail re-asserted"
check "s['resources']['lora']['state']" active "lora re-activated"
wait $J; sleep 3.5
echo "-- an app switches the Cap off as it exits, and is the only user: accepted"
"$T/bin/exitapp" & J=$!; sleep 1.3
check "'app:exitapp' in s['resources']['lora']['users']" True "exitapp holds lora"
sleep 1.3
check "s['rail']" False "its own switch-off accepted (no power-cycle)"
railfile 0 "sysfs rail stays off"
wait $J; sleep 1
grep -q "switched off by its only user" "$T/run/capd.log" && echo "  ok   logged as accepted" || { echo "  FAIL accept log"; FAIL=1; }
echo "-- same app while a lease also uses the Cap: reverted"
$CAP use lora --tag other -- python3 -c "import time;time.sleep(4)" & K=$!
sleep 0.5; "$T/bin/exitapp" & J=$!; sleep 2.6
check "s['rail']" True "switched back on for the other user"
railfile 255 "sysfs rail re-asserted"
wait $J; wait $K; sleep 3
echo "-- exec-watch: apps.d rule"
"$T/bin/myapp" & J=$!; sleep 1.3
check "'app:myapp' in s['resources']['lora']['users']" True "myapp start powers lora"
check "s['apps_running']" "['myapp']" "listed as running"
if [ "$(st "s['exec_watch']")" = proc-connector ]; then
  grep -q "app: myapp started (pid [0-9]*, seen via exec event" "$T/run/capd.log" && echo "  ok   recognised from the kernel start event" || { echo "  FAIL exec event"; grep 'app: myapp' "$T/run/capd.log"; FAIL=1; }
else
  echo "  ok   (no kernel process events as $(id -un): recognised by the 1 s scan)"
fi
wait $J; sleep 1.5
check "s['resources']['lora']['users']" "[]" "myapp exit releases"
echo "-- exec-watch: X-Cap-Resources in a .desktop file"
"$T/bin/deskapp" & J=$!; sleep 1.3
check "'app:deskapp' in s['resources']['gnss']['users']" True "deskapp start powers gnss"
wait $J
echo "-- exec-watch: Store known-apps list (package -> programs)"
"$T/bin/storeapp" & J=$!; sleep 1.3
check "'app:fakestore' in s['resources']['lora']['users']" True "store app (by package) powers lora"
wait $J
$CAP apps | grep -q '^fakestore' && echo "  ok   cap-power apps lists it" || { echo "  FAIL cap-power apps"; FAIL=1; }
sleep 8
echo "-- gpsd hook (hold/unhold), warm mode"
$CAP hold gpsd gnss
check "s['resources']['gnss']['state']" active "gnss active under gpsd hold"
$CAP unhold gpsd
sleep 2.6
check "s['resources']['gnss']['state']" standby "gnss standby after grace"
check "s['rail']" True "rail kept on during warm hold"
sleep 4.5
check "s['rail']" False "rail off after warm hold"
echo "-- GNSS_MODE=off"
$CAP set GNSS_MODE off >/dev/null
$CAP hold gpsd gnss; $CAP unhold gpsd; sleep 3.5
check "s['rail']" False "rail off right after grace in off mode"
$CAP set GNSS_MODE warm >/dev/null
echo "-- auto mode (device open detection)"
python3 -c "import time;f=open('$T/spidev');time.sleep(2.5)" & J=$!
sleep 1
check "s['resources']['lora']['state']" active "auto: open of spidev powers lora"
check "any(u.startswith('auto:') for u in s['resources']['lora']['users'])" True "auto user listed"
wait $J; sleep 4
check "s['resources']['lora']['users']" "[]" "auto: close detected"
sleep 3
check "s['rail']" False "auto: rail off after close + grace"
echo "-- modes"
$CAP mode on >/dev/null
check "s['rail']" True "mode on: rail on"
$CAP mode off >/dev/null
check "s['rail']" False "mode off: rail off"
if $CAP use lora -- true 2>&1 | grep -q 'could not power'; then echo "  ok   mode off refuses leases (app still runs)"; else echo "  FAIL mode off"; FAIL=1; fi
$CAP mode auto >/dev/null
check "s['mode']" auto "mode persisted/auto"
echo "-- cap-power log"
[ "$($CAP log -n 5 | wc -l)" = 5 ] && $CAP log -n 5 | grep -q '^20[0-9-]* [0-9:]* ' && echo "  ok   cap-power log shows capd's log" || { echo "  FAIL cap-power log"; FAIL=1; }
echo "-- report"
HOME=$T $CAP report >"$T/report.out" 2>&1
if grep -q 'Report written' "$T/report.out" && grep -q '"sx1262"' $T/cap-report-lora1262-*.md; then echo "  ok   report file written"; else echo "  FAIL report"; cat "$T/report.out"; FAIL=1; fi
grep -q 'labels=hardware-report' "$T/report.out" && echo "  ok   report submit URL" || { echo "  FAIL url"; FAIL=1; }
stop

echo "== no kernel start events (like apps in Gh0st's sandbox): 1 s scan"
echo 0 >"$T/rail"
CAP_NO_PROC_EVENTS=1 start
check "s['exec_watch']" scan "falls back to scanning"
: >"$T/run/capd.log.mark"
"$T/bin/exitapp" & J=$!; sleep 0.4
python3 - "$T/run/capd.log" <<'PY' && echo "  ok   app recognised before/with its device open" || { echo "  FAIL ordering"; tail -5 "$T/run/capd.log"; FAIL=1; }
import sys
lines = [l for l in open(sys.argv[1]) if "exitapp" in l or "auto: lora opened" in l]
app = next((i for i, l in enumerate(lines) if "app: exitapp started" in l), None)
dev = next((i for i, l in enumerate(lines) if "auto: lora opened" in l), None)
sys.exit(0 if app is not None and (dev is None or app < dev) else 1)
PY
check "'app:exitapp' in s['resources']['lora']['users']" True "attributed to the app"
wait $J
"$T/bin/myapp" & J=$!; sleep 1.3
check "'app:myapp' in s['resources']['lora']['users']" True "app without device open found by the 1 s scan"
wait $J
stop

echo "== cc1101 profile (experimental)"
echo 0 >"$T/rail"
CAP_SIM_KIND=cc1101 start
check "s['profile']" cc1101 "detected CC1101 via PARTNUM/VERSION"
check "s['experimental']" True "flagged experimental"
check "s['rail']" True "left powered after detection (never cut)"
$CAP use subghz -- python3 -c "import time;time.sleep(1)" & J=$!
sleep 0.6
check "s['resources']['subghz']['state']" active "subghz active"
check "s['resources']['nfc']['state']" sleep "nfc left asleep"
wait $J; sleep 3
check "s['resources']['subghz']['state']" sleep "subghz to chip sleep after grace"
check "s['rail']" True "power still on (never cut)"
railfile 255 "sysfs rail still on"
$CAP mode off >/dev/null
check "s['rail']" True "mode off: chips asleep, power kept"
$CAP mode auto >/dev/null
HOME=$T $CAP report >/dev/null 2>&1
grep -q '"power_en_active": "high"' $T/cap-report-cc1101-*.md && echo "  ok   cc1101 report: POWER_EN active high" || { echo "  FAIL cc1101 report"; FAIL=1; }
stop
railfile 255 "service stop keeps CC1101 Cap powered"
echo "== no cap"
echo 0 >"$T/rail"
CAP_SIM_KIND=none start
check "s['profile']" none "no cap -> profile none"
$CAP use gnss -- true 2>&1 | grep -q "not available" && echo "  ok   unknown resource refused" || { echo "  FAIL none"; FAIL=1; }
stop
echo; [ $FAIL = 0 ] && echo "ALL PASSED" || { echo "FAILURES - capd log:"; tail -50 "$T/capd.log"; }
rm -rf "$T"; exit $FAIL
