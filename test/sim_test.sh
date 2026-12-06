#!/usr/bin/env bash
# Simulated end-to-end test of capd + cap (no hardware). Usage: test/sim_test.sh
set -u
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
T=$(mktemp -d)
export CAP_SIM=1 CAP_RUN_DIR=$T/run CAP_STATE_DIR=$T/state CAP_CONF=$T/conf
touch "$T/spidev" "$T/tty"
cat >"$T/conf" <<C
GRACE=2
WARM_HOLD=4
GNSS_STANDBY_SECS=60
SPI_DEV=$T/spidev
GNSS_DEV=$T/tty
REPORT_URL=https://github.com/OWNER/REPO/issues/new
C
CAP="python3 $ROOT/pkg/usr/bin/cap"
FAIL=0
start() { python3 "$ROOT/pkg/usr/lib/cap-power/capd.py" 2>>"$T/capd.log" & PID=$!; for _ in $(seq 50); do [ -S $T/run/ctl ] && break; sleep 0.1; done; }
stop()  { kill $PID 2>/dev/null; wait $PID 2>/dev/null; [ ! -S $T/run/ctl ] || { echo "  FAIL socket left behind"; FAIL=1; }; }
st()    { $CAP status --json | python3 -c "import json,sys;s=json.load(sys.stdin);print(eval(sys.argv[1],{},{'s':s}))" "$1"; }
check() { local got; got=$(st "$1"); if [[ "$got" == "$2" ]]; then echo "  ok   $3"; else echo "  FAIL $3: $1 = '$got' (want '$2')"; FAIL=1; fi; }

echo "== lora1262 profile"
start
check "s['profile']" lora1262 "detected LoRa-1262 via 0x43"
check "s['rail']" False "rail off at start"
grep -q '^profile=lora1262$' "$T/run/status.txt" && grep -q '^res=lora|off|$' "$T/run/status.txt" && echo "  ok   status.txt for the app" || { echo "  FAIL status.txt"; FAIL=1; }
echo "-- cap use lora"
$CAP use lora --tag demo -- python3 -c "import time;time.sleep(1.5)" & J=$!
sleep 0.9
check "s['rail']" True "rail on while app runs"
check "s['resources']['lora']['state']" active "lora active"
check "s['resources']['gnss']['state']" standby "gnss put in standby (not needed)"
check "s['resources']['lora']['users']" "['demo']" "lease user listed"
wait $J
sleep 0.5
check "'release:lora' in s['timers']" True "grace timer after app exit"
sleep 2.5
check "s['rail']" False "rail off after grace"
echo "-- gpsd hook (hold/unhold), warm mode"
$CAP hold gpsd gnss
check "s['resources']['gnss']['state']" active "gnss active under gpsd hold"
$CAP unhold gpsd
sleep 2.6
check "s['resources']['gnss']['state']" standby "gnss standby after grace"
check "s['rail']" True "rail kept on during warm hold"
sleep 4.5
check "s['rail']" False "rail off after warm hold"
echo "-- warm re-use wakes from standby"
$CAP hold gpsd gnss; $CAP unhold gpsd; sleep 2.6
$CAP hold gpsd gnss
check "s['resources']['gnss']['state']" active "gnss woken from standby"
grep -q 'nmea \$PCAS10,9' "$T/capd.log" || true
$CAP unhold gpsd
echo "-- GNSS_MODE=off"
$CAP set GNSS_MODE off >/dev/null; sleep 7
$CAP hold gpsd gnss; $CAP unhold gpsd; sleep 2.8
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
echo "-- report"
HOME=$T $CAP report >"$T/report.out" 2>&1
if grep -q 'Report written' "$T/report.out" && grep -q '"sx1262"' $T/cap-report-lora1262-*.md; then echo "  ok   report file written"; else echo "  FAIL report"; cat "$T/report.out"; FAIL=1; fi
grep -q 'labels=hardware-report' "$T/report.out" && echo "  ok   report submit URL" || { echo "  FAIL url"; FAIL=1; }
stop

echo "== cc1101 profile (experimental)"
CAP_SIM_KIND=cc1101 start
check "s['profile']" cc1101 "detected CC1101 via PARTNUM/VERSION"
check "s['experimental']" True "flagged experimental"
$CAP use subghz -- python3 -c "import time;time.sleep(1)" & J=$!
sleep 0.6
check "s['resources']['subghz']['state']" active "subghz active"
check "s['resources']['nfc']['state']" sleep "nfc left asleep"
wait $J
HOME=$T $CAP report >/dev/null 2>&1
grep -q '"power_en_active": "high"' $T/cap-report-cc1101-*.md && echo "  ok   cc1101 report finds POWER_EN polarity" || { echo "  FAIL cc1101 report"; FAIL=1; }
stop
echo "== no cap"
CAP_SIM_KIND=none start
check "s['profile']" none "no cap -> profile none"
$CAP use gnss -- true 2>&1 | grep -q "not available" && echo "  ok   unknown resource refused" || { echo "  FAIL none"; FAIL=1; }
stop
echo; [ $FAIL = 0 ] && echo "ALL PASSED" || { echo "FAILURES - capd log:"; tail -40 "$T/capd.log"; }
rm -rf "$T"; exit $FAIL
