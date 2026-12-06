#!/usr/bin/env python3
"""capd - CardputerZero Cap power manager.

Owns the Cap hardware. Apps lease resources over /run/cap/ctl; the Cap stays
unpowered (or asleep) whenever nothing needs it.

Protocol: one JSON object per line, one JSON reply per line.
  {"op":"acquire","res":["lora"],"tag":"myapp"}   lease lives until released or the connection closes
  {"op":"release","lease":3}
  {"op":"hold","name":"gpsd","res":["gnss"]}       named hold, not tied to the connection (gpsd hook)
  {"op":"unhold","name":"gpsd"}
  {"op":"mode","mode":"auto|on|off"}               persisted
  {"op":"set","key":"GNSS_MODE","value":"off"}     persisted (GNSS_MODE, WARM_HOLD, GRACE, AUTO_DETECT_OPENS)
  {"op":"status"} | {"op":"probe"} | {"op":"report"}
"""
import ctypes
import json
import os
import selectors
import signal
import socket
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import caphw  # noqa: E402

VERSION = "0.2.0"
CONF = os.environ.get("CAP_CONF", "/etc/default/cap-power")
STATE_DIR = os.environ.get("CAP_STATE_DIR", "/var/lib/cap-power")
RUN_DIR = os.environ.get("CAP_RUN_DIR", "/run/cap")
DEFAULTS = {
    "CAP_PROFILE": "auto", "MODE": "auto", "AUTO_DETECT_OPENS": "yes",
    "GNSS_MODE": "warm", "WARM_HOLD": "600", "GRACE": "30",
    "GNSS_STANDBY_SECS": "600", "GNSS_DEV": "/dev/serial0", "GNSS_BAUD": "115200",
    "SPI_DEV": "/dev/spidev0.1", "RAIL_LED": "/sys/class/leds/ext_5v_out",
    "PARK_PINS": "no", "CC1101_PWR_ACTIVE_HIGH": "1",
}
RUNTIME_KEYS = {"GNSS_MODE": ("warm", "off"), "WARM_HOLD": None, "GRACE": None,
                "AUTO_DETECT_OPENS": ("yes", "no")}


def log(*a):
    print(*a, file=sys.stderr, flush=True)


def load_conf():
    cfg = dict(DEFAULTS)
    try:
        with open(CONF) as f:
            for line in f:
                line = line.split("#", 1)[0].strip()
                if "=" in line:
                    k, v = line.split("=", 1)
                    cfg[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    try:
        with open(os.path.join(STATE_DIR, "settings.json")) as f:
            cfg.update(json.load(f))
    except (OSError, ValueError):
        pass
    return cfg


# ======================================================================= profiles
class Profile:
    name, experimental, resources = "none", False, ()

    def __init__(self, d):
        self.d = d

    def dev_resources(self):          # device path -> resources (auto mode)
        return {}

    def on_rail_up(self):
        pass

    def activate(self, res):
        pass

    def deactivate(self, res):
        pass

    def before_rail_off(self):
        pass

    def rail_needed_extra(self):
        return False

    def on_timer(self, key):
        pass

    def probe(self):
        return {"profile": self.name}

    def report(self):
        return self.probe()


class NoCap(Profile):
    pass


class Lora1262(Profile):
    """Cap LoRa-1262: SX1262 on spidev0.1 + AT6668 GNSS on serial0 + PI4IOE5V6408 @0x43."""
    name, resources = "lora1262", ("gnss", "lora")

    def __init__(self, d):
        super().__init__(d)
        c = d.cfg
        self.sx = caphw.SX1262(c["SPI_DEV"])
        self.gnss = caphw.Gnss(c["GNSS_DEV"], int(c["GNSS_BAUD"]))
        self.ioe = caphw.PI4IOE()

    def dev_resources(self):
        c = self.d.cfg
        return {c["SPI_DEV"]: ["lora"], os.path.realpath(c["GNSS_DEV"]): ["gnss"]}

    def _gnss_standby(self):
        secs = int(self.d.cfg["GNSS_STANDBY_SECS"])
        for _ in range(2):
            self.gnss.standby(secs)
            time.sleep(0.3)
            if self.gnss.listen(0.6) == 0:
                break
        self.d.state["gnss"] = "standby"
        self.d.timer("gnss-rearm", max(30, secs - 15))

    def on_rail_up(self):
        time.sleep(0.05)
        if not self.d.needed("lora"):
            self.sx.sleep()
            self.d.state["lora"] = "sleep"
        if not self.d.needed("gnss"):
            time.sleep(1.0)                    # let the receiver boot before it accepts commands
            self._gnss_standby()
        else:
            self.d.state["gnss"] = "active"

    def activate(self, res):
        if res == "gnss":
            if self.d.state.get("gnss") == "standby":
                self.gnss.wake()
                time.sleep(0.5)
            self.d.cancel("gnss-rearm")
            self.d.cancel("gnss-warm")
            self.d.state["gnss"] = "active"
        elif res == "lora":
            r = self.sx.check()
            if not r["ok"]:
                log(f"lora: SX1262 did not answer after wake: {r}")
            self.ioe.antenna(True)
            self.d.state["lora"] = "active"

    def deactivate(self, res):
        if res == "gnss":
            self._gnss_standby()
            if self.d.cfg["GNSS_MODE"] == "warm":
                self.d.timer("gnss-warm", int(self.d.cfg["WARM_HOLD"]))
        elif res == "lora":
            try:
                self.ioe.antenna(False)
            except OSError as e:
                log(f"lora: antenna off failed: {e}")
            self.sx.sleep()
            self.d.state["lora"] = "sleep"

    def rail_needed_extra(self):
        return self.d.has_timer("gnss-warm")

    def on_timer(self, key):
        if key == "gnss-rearm" and self.d.rail_on and self.d.state.get("gnss") == "standby":
            self._gnss_standby()
        elif key == "gnss-warm":
            self.d.maybe_rail_off()

    def before_rail_off(self):
        self.d.cancel("gnss-rearm")
        self.d.cancel("gnss-warm")

    def probe(self):
        out = {"profile": self.name, "ioe_present": self.ioe.present()}
        out["sx1262"] = self.sx.check()
        out["gnss_sentences_2s"] = self.gnss.listen(2.0) if self.d.state.get("gnss") == "active" else "standby"
        return out

    def report(self):
        d, r = self.d, {"profile": self.name}
        bat = caphw.battery()
        measure = bat is not None and bat.get("status") == "Discharging"
        r["measure_current"] = measure
        def m(label, secs=15):
            if measure:
                r[f"current_{label}"] = d.measure(secs)
        d.force_rail(False)
        m("rail_off")
        d.force_rail(True)
        time.sleep(1.2)
        r["ioe_present"] = self.ioe.present()
        r["ioe_id"] = self.ioe.i2c.read(0x01) if r["ioe_present"] else None
        r["sx1262"] = self.sx.check()
        r["gnss_sentences_3s"] = self.gnss.listen(3.0)
        m("all_running")
        self.sx.sleep()
        self.gnss.standby(600)
        time.sleep(0.5)
        r["gnss_after_standby_3s"] = self.gnss.listen(3.0)
        m("radio_sleep_gnss_standby")
        t0 = time.monotonic()
        self.gnss.wake()
        r["gnss_wake_sentences_3s"] = self.gnss.listen(3.0)
        r["gnss_wake_window_s"] = round(time.monotonic() - t0, 2)
        try:
            self.ioe.antenna(True)
            r["antenna_on_out_reg"] = self.ioe.i2c.read(0x05)
            self.ioe.antenna(False)
            r["antenna_off_out_reg"] = self.ioe.i2c.read(0x05)
        except OSError as e:
            r["antenna_error"] = str(e)
        d.force_rail(False)
        return r


class CC1101Cap(Profile):
    """Cap CC1101 (CC1101 + ST25R3916). EXPERIMENTAL and unverified on CardputerZero.
    Pins inferred by connector position: CS=G7(CE1) GDO0=G15 RF_SW0=G14 POWER_EN=G26
    NFC_IRQ=G23 NFC_CS=G22 (manual CS)."""
    name, experimental, resources = "cc1101", True, ("subghz", "nfc")

    def __init__(self, d):
        super().__init__(d)
        self.cc = caphw.CC1101(d.cfg["SPI_DEV"])
        self.nfc = caphw.ST25R3916(d.cfg["SPI_DEV"], 22)
        self.pwr = caphw.Pin(26)
        self.high = d.cfg["CC1101_PWR_ACTIVE_HIGH"] == "1"
        self.pwr_on = False
        for bcm in (14, 15):          # RF_SW0 / GDO0: take the pins off the UART; apps configure them
            caphw.Pin(bcm).inp("pn")
        caphw.Pin(22).out(True)       # NFC CS idle (deasserted)

    def dev_resources(self):
        return {self.d.cfg["SPI_DEV"]: ["subghz", "nfc"]}

    def _power(self, on):
        self.pwr.out(on == self.high)
        self.pwr_on = on
        if caphw.SIM:
            caphw.SIM_STATE["cc_pwr"] = on
        if on:
            time.sleep(0.02)

    def on_rail_up(self):
        self._power(True)
        if not self.d.needed("subghz"):
            self.cc.power_down()
            self.d.state["subghz"] = "sleep"
        self.d.state["nfc"] = "sleep"      # ST25R3916 powers up in power-down mode

    def activate(self, res):
        if not self.pwr_on:
            self._power(True)
        if res == "subghz":
            self.cc.strobe(caphw.CC1101.SIDLE)     # CS low wakes it from SPWD
        self.d.state[res] = "active"

    def deactivate(self, res):
        if res == "subghz":
            self.cc.power_down()
        self.d.state[res] = "sleep"

    def before_rail_off(self):
        self._power(False)

    def probe(self):
        return {"profile": self.name, "experimental": True,
                "cc1101": self.cc.ident(), "st25r3916": self.nfc.ident()}

    def report(self):
        d, r = self.d, {"profile": self.name, "experimental": True}
        bat = caphw.battery()
        measure = bat is not None and bat.get("status") == "Discharging"
        r["measure_current"] = measure
        def m(label, secs=15):
            if measure:
                r[f"current_{label}"] = d.measure(secs)
        d.force_rail(False)
        self._power(False)
        m("rail_off")
        d.force_rail(True)
        for polarity in (self.high, not self.high):
            self.pwr.out(polarity)
            if caphw.SIM:
                caphw.SIM_STATE["cc_pwr"] = polarity == self.high
            time.sleep(0.05)
            ident = self.cc.ident()
            r[f"cc1101_with_power_en_{'high' if polarity else 'low'}"] = ident
            if ident["ok"]:
                r["power_en_active"] = "high" if polarity else "low"
                break
        r["st25r3916"] = self.nfc.ident()
        m("powered_idle")
        try:
            self.cc.power_down()
            m("cc1101_spwd")
        except OSError as e:
            r["spwd_error"] = str(e)
        self._power(False)
        m("power_en_off_rail_on")
        d.force_rail(False)
        return r


def detect(d):
    want = d.cfg["CAP_PROFILE"]
    if want in ("lora1262", "cc1101", "none"):
        return {"lora1262": Lora1262, "cc1101": CC1101Cap, "none": NoCap}[want], "config"
    if not d.rail.available():
        log("detect: no rail control (/sys/class/leds/ext_5v_out) - is this a CardputerZero?")
        return NoCap, "no-rail-control"
    was = d.rail.get()
    d.set_rail(True)
    time.sleep(0.3)
    try:
        if caphw.PI4IOE().present():
            return Lora1262, "i2c 0x43 present"
        pin = caphw.Pin(26)
        if caphw.Pin.available():
            high = d.cfg["CC1101_PWR_ACTIVE_HIGH"] == "1"
            pin.out(high)
            if caphw.SIM:
                caphw.SIM_STATE["cc_pwr"] = True
            time.sleep(0.05)
            ok = caphw.CC1101(d.cfg["SPI_DEV"]).ident()["ok"]
            pin.out(not high)
            if caphw.SIM:
                caphw.SIM_STATE["cc_pwr"] = False
            if ok:
                return CC1101Cap, "cc1101 PARTNUM/VERSION"
        return NoCap, "no known cap answered"
    finally:
        if not was:
            d.set_rail(False)


# ======================================================================= inotify (auto mode)
IN_OPEN, IN_NONBLOCK, IN_CLOEXEC = 0x20, 0o4000, 0o2000000


class Inotify:
    def __init__(self, paths):
        libc = ctypes.CDLL(None, use_errno=True)
        self.fd = libc.inotify_init1(IN_NONBLOCK | IN_CLOEXEC)
        if self.fd < 0:
            raise OSError(ctypes.get_errno(), "inotify_init1")
        for p in paths:
            if os.path.exists(p) and libc.inotify_add_watch(self.fd, p.encode(), IN_OPEN) < 0:
                log(f"auto: cannot watch {p}")

    def drain(self):
        try:
            while os.read(self.fd, 4096):
                pass
        except BlockingIOError:
            pass


def holders(paths):
    """Map device path -> set of pids (other than us) that have it open."""
    me, out = os.getpid(), {p: set() for p in paths}
    for pid in os.listdir("/proc"):
        if not pid.isdigit() or int(pid) == me:
            continue
        fddir = f"/proc/{pid}/fd"
        try:
            for fd in os.listdir(fddir):
                try:
                    t = os.readlink(f"{fddir}/{fd}")
                except OSError:
                    continue
                if t in out:
                    out[t].add(int(pid))
        except OSError:
            continue
    return out


def comm(pid):
    try:
        with open(f"/proc/{pid}/comm") as f:
            return f.read().strip()
    except OSError:
        return str(pid)


# ======================================================================= daemon
class Capd:
    def __init__(self):
        self.cfg = load_conf()
        self.mode = self.cfg["MODE"]
        try:
            with open(os.path.join(STATE_DIR, "mode")) as f:
                self.mode = f.read().strip() or self.mode
        except OSError:
            pass
        self.rail = caphw.Rail(self.cfg["RAIL_LED"])
        self.rail_on = False
        self.leases = {}         # id -> {"conn":, "res": [...], "tag":}
        self.holds = {}          # name -> [res]
        self.auto = {}           # res -> [comm names]
        self.timers = {}         # key -> deadline (monotonic)
        self.state = {}          # res -> off|sleep|standby|active
        self.next_id = 1
        self.sel = selectors.DefaultSelector()
        self.conns = {}
        cls, why = detect(self)
        self.profile = cls(self)
        self.detect_reason = why
        for r in self.profile.resources:
            self.state[r] = "off"
        log(f"capd {VERSION}: profile={self.profile.name} ({why}) mode={self.mode}"
            f"{' EXPERIMENTAL' if self.profile.experimental else ''}")
        self.set_rail(False)
        self.ino = None

    # ---------------------------------------------------------- bookkeeping
    def users(self, res):
        u = [l["tag"] for l in self.leases.values() if res in l["res"]]
        u += [f"hold:{n}" for n, rs in self.holds.items() if res in rs]
        u += [f"auto:{c}" for c in self.auto.get(res, [])]
        if self.mode == "on":
            u.append("mode:on")
        return u

    def needed(self, res):
        return bool(self.users(res))

    def timer(self, key, secs):
        self.timers[key] = time.monotonic() + secs

    def cancel(self, key):
        self.timers.pop(key, None)

    def has_timer(self, key):
        return key in self.timers

    # ---------------------------------------------------------- rail
    def set_rail(self, on):
        if caphw.SIM:
            caphw.SIM_STATE["rail"] = on
            if on and not self.rail_on:
                caphw.SIM_STATE["gnss_standby"] = False     # power-up: receiver free-runs
        if self.rail.available():
            self.rail.set(on)
        self.rail_on = on
        if not on:
            for r in self.profile.resources if hasattr(self, "profile") else ():
                self.state[r] = "off"

    def force_rail(self, on):       # used by report
        self.set_rail(on)

    def ensure_rail(self):
        if not self.rail_on:
            log("rail on")
            self.set_rail(True)
            for r in self.profile.resources:
                self.state[r] = "on"
            time.sleep(0.3)
            self.profile.on_rail_up()

    def rail_needed(self):
        if self.mode == "on":
            return True
        if any(self.needed(r) for r in self.profile.resources):
            return True
        if any(k.startswith("release:") for k in self.timers):
            return True
        return self.profile.rail_needed_extra()

    def maybe_rail_off(self):
        if self.rail_on and not self.rail_needed():
            log("rail off")
            self.profile.before_rail_off()
            self.set_rail(False)
            self.publish()

    # ---------------------------------------------------------- resource transitions
    def bring_up(self, res):
        if self.mode == "off":
            raise RuntimeError("cap mode is off")
        if res not in self.profile.resources:
            raise RuntimeError(f"resource '{res}' not available on profile '{self.profile.name}'")
        self.cancel(f"release:{res}")
        self.ensure_rail()
        if self.state.get(res) != "active":
            log(f"{res}: activate")
            self.profile.activate(res)
            self.state[res] = "active"

    def maybe_release(self, res):
        if res in self.profile.resources and not self.needed(res) and self.state.get(res) == "active":
            self.timer(f"release:{res}", int(self.cfg["GRACE"]))

    def run_timers(self):
        now = time.monotonic()
        for key in [k for k, t in self.timers.items() if t <= now]:
            self.timers.pop(key, None)
            if key.startswith("release:"):
                res = key.split(":", 1)[1]
                if not self.needed(res) and self.rail_on:
                    log(f"{res}: idle -> low power")
                    self.profile.deactivate(res)
                self.maybe_rail_off()
            else:
                self.profile.on_timer(key)
            self.publish()

    def set_mode(self, mode):
        if mode not in ("auto", "on", "off"):
            raise RuntimeError("mode must be auto|on|off")
        self.mode = mode
        os.makedirs(STATE_DIR, exist_ok=True)
        with open(os.path.join(STATE_DIR, "mode"), "w") as f:
            f.write(mode)
        if mode == "on":
            for r in self.profile.resources:
                self.bring_up(r)
        elif mode == "off":
            self.leases.clear()
            self.holds.clear()
            self.auto.clear()
            for k in list(self.timers):
                self.cancel(k)
            if self.rail_on:
                self.profile.before_rail_off()
                self.set_rail(False)
        else:
            for r in self.profile.resources:
                self.maybe_release(r)
        self.publish()

    def set_key(self, key, value):
        allowed = RUNTIME_KEYS.get(key, False)
        if allowed is False:
            raise RuntimeError(f"{key} cannot be changed at runtime")
        if allowed and value not in allowed:
            raise RuntimeError(f"{key} must be one of {allowed}")
        if allowed is None and not str(value).isdigit():
            raise RuntimeError(f"{key} must be a number of seconds")
        self.cfg[key] = str(value)
        path = os.path.join(STATE_DIR, "settings.json")
        os.makedirs(STATE_DIR, exist_ok=True)
        try:
            with open(path) as f:
                s = json.load(f)
        except (OSError, ValueError):
            s = {}
        s[key] = str(value)
        with open(path, "w") as f:
            json.dump(s, f)
        self.publish()

    # ---------------------------------------------------------- measurement (report)
    def measure(self, secs):
        vals = []
        for _ in range(secs):
            b = caphw.battery()
            if b:
                vals.append(b["current_ma"])
            time.sleep(1 if not caphw.SIM else 0)
        return round(sum(vals) / len(vals), 1) if vals else None

    # ---------------------------------------------------------- auto mode
    def auto_scan(self):
        if self.cfg["AUTO_DETECT_OPENS"] != "yes" or self.mode == "off":
            if self.auto:
                self.auto.clear()
                for r in self.profile.resources:
                    self.maybe_release(r)
            return
        devres = self.profile.dev_resources()
        if not devres:
            return
        h = holders(list(devres))
        want = {}
        for dev, pids in h.items():
            for r in devres[dev]:
                if pids:
                    want.setdefault(r, []).extend(sorted({comm(p) for p in pids}))
        changed = False
        for r in self.profile.resources:
            before, after = self.auto.get(r), want.get(r)
            if after and not before:
                log(f"auto: {r} opened by {after}")
                self.auto[r] = after
                try:
                    self.bring_up(r)
                except RuntimeError as e:
                    log(f"auto: {e}")
                changed = True
            elif before and not after:
                log(f"auto: {r} closed")
                self.auto.pop(r, None)
                self.maybe_release(r)
                changed = True
            elif after:
                self.auto[r] = after
        if changed:
            self.publish()

    # ---------------------------------------------------------- status
    def status(self):
        now = time.monotonic()
        return {
            "version": VERSION, "profile": self.profile.name,
            "experimental": self.profile.experimental, "detect": self.detect_reason,
            "mode": self.mode, "rail": self.rail_on,
            "settings": {k: self.cfg[k] for k in RUNTIME_KEYS},
            "resources": {r: {"state": self.state.get(r), "users": self.users(r)}
                          for r in self.profile.resources},
            "timers": {k: round(t - now) for k, t in self.timers.items()},
            "battery": caphw.battery(), "time": int(time.time()),
        }

    def publish(self):
        try:
            os.makedirs(RUN_DIR, exist_ok=True)
            tmp = os.path.join(RUN_DIR, ".status.json")
            with open(tmp, "w") as f:
                json.dump(self.status(), f, indent=1)
            os.chmod(tmp, 0o644)
            os.replace(tmp, os.path.join(RUN_DIR, "status.json"))
            self.publish_txt()
        except OSError as e:
            log(f"status: {e}")

    def publish_txt(self):
        """Flat key=value status for the LVGL app (no JSON parser needed in C)."""
        st = self.status()
        b = st["battery"] or {}
        lines = [f"profile={st['profile']}", f"experimental={int(st['experimental'])}",
                 f"detect={st['detect']}", f"mode={st['mode']}", f"rail={int(st['rail'])}"]
        lines += [f"{k}={v}" for k, v in st["settings"].items()]
        for r, v in st["resources"].items():
            lines.append(f"res={r}|{v['state'] or '-'}|{','.join(v['users'])}")
        lines.append("timers=" + ", ".join(f"{k} {v}s" for k, v in st["timers"].items()))
        if b:
            lines += [f"battery_ma={b['current_ma']:.0f}", f"battery_pct={b['capacity']}",
                      f"battery_status={b['status']}"]
        tmp = os.path.join(RUN_DIR, ".status.txt")
        with open(tmp, "w") as f:
            f.write("\n".join(lines) + "\n")
        os.chmod(tmp, 0o644)
        os.replace(tmp, os.path.join(RUN_DIR, "status.txt"))

    # ---------------------------------------------------------- requests
    def handle(self, conn, req):
        op = req.get("op")
        if op == "acquire":
            res = req.get("res") or []
            res = [res] if isinstance(res, str) else res
            lid = self.next_id
            self.next_id += 1
            self.leases[lid] = {"conn": conn, "res": res, "tag": req.get("tag") or "lease"}
            try:
                for r in res:
                    self.bring_up(r)
            except RuntimeError:
                del self.leases[lid]
                raise
            self.publish()
            return {"ok": True, "lease": lid, "profile": self.profile.name}
        if op == "release":
            l = self.leases.pop(req.get("lease"), None)
            for r in (l or {}).get("res", []):
                self.maybe_release(r)
            self.publish()
            return {"ok": True}
        if op == "hold":
            res = req.get("res") or []
            res = [res] if isinstance(res, str) else res
            self.holds[req["name"]] = res
            try:
                for r in res:
                    self.bring_up(r)
            except RuntimeError:
                self.holds.pop(req["name"], None)
                raise
            self.publish()
            return {"ok": True}
        if op == "unhold":
            for r in self.holds.pop(req.get("name"), []):
                self.maybe_release(r)
            self.publish()
            return {"ok": True}
        if op == "mode":
            self.set_mode(req.get("mode"))
            return {"ok": True, "mode": self.mode}
        if op == "set":
            self.set_key(req.get("key"), req.get("value"))
            return {"ok": True}
        if op == "status":
            return {"ok": True, "status": self.status()}
        if op in ("probe", "report"):
            busy = [r for r in self.profile.resources if self.needed(r)]
            if op == "report" and busy:
                raise RuntimeError(f"cap in use ({busy}); stop those apps first")
            if op == "probe":
                self.ensure_rail()
                out = self.profile.probe()
                self.maybe_rail_off()
            else:
                out = self.profile.report()
                self.set_rail(False)
            out["detect"] = self.detect_reason
            out["capd_version"] = VERSION
            self.publish()
            return {"ok": True, op: out}
        raise RuntimeError(f"unknown op {op!r}")

    def drop_conn(self, conn):
        self.sel.unregister(conn)
        self.conns.pop(conn, None)
        for lid in [i for i, l in self.leases.items() if l["conn"] is conn]:
            for r in self.leases.pop(lid)["res"]:
                self.maybe_release(r)
        conn.close()
        self.publish()

    # ---------------------------------------------------------- main loop
    def serve(self):
        os.makedirs(RUN_DIR, exist_ok=True)
        path = os.path.join(RUN_DIR, "ctl")
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(path)
        os.chmod(path, 0o666)       # any local app may ask for the Cap; worst case is battery drain
        srv.listen(16)
        srv.setblocking(False)
        self.sel.register(srv, selectors.EVENT_READ, "srv")
        try:
            paths = list(self.profile.dev_resources())
            if paths:
                self.ino = Inotify(paths)
                self.sel.register(self.ino.fd, selectors.EVENT_READ, "ino")
        except OSError as e:
            log(f"auto: inotify unavailable: {e}")
        if self.mode == "on":
            self.set_mode("on")
        self.publish()
        last_scan = last_pub = 0.0
        stop = []
        signal.signal(signal.SIGTERM, lambda *a: stop.append(1))
        signal.signal(signal.SIGINT, lambda *a: stop.append(1))
        while not stop:
            nxt = min(self.timers.values(), default=time.monotonic() + 5)
            timeout = max(0.05, min(5.0, nxt - time.monotonic()))
            for key, _ in self.sel.select(timeout):
                if key.data == "srv":
                    try:
                        c, _ = srv.accept()
                        c.setblocking(True)
                        self.sel.register(c, selectors.EVENT_READ, "conn")
                        self.conns[c] = b""
                    except BlockingIOError:
                        pass
                elif key.data == "ino":
                    self.ino.drain()
                    self.auto_scan()
                    last_scan = time.monotonic()
                else:
                    self.on_conn(key.fileobj)
            now = time.monotonic()
            if self.auto and now - last_scan > 3:       # catch closes
                self.auto_scan()
                last_scan = now
            self.run_timers()
            if now - last_pub > 10:
                self.publish()
                last_pub = now
        log("stopping: cap off")
        try:
            os.unlink(path)
        except OSError:
            pass
        if self.rail_on:
            self.profile.before_rail_off()
            self.set_rail(False)
        self.publish()

    def on_conn(self, c):
        try:
            data = c.recv(4096)
        except OSError:
            data = b""
        if not data:
            self.drop_conn(c)
            return
        buf = self.conns.get(c, b"") + data
        while b"\n" in buf:
            line, buf = buf.split(b"\n", 1)
            try:
                rep = self.handle(c, json.loads(line))
            except Exception as e:      # noqa: BLE001 - report every failure to the client
                rep = {"ok": False, "error": str(e)}
            try:
                c.sendall((json.dumps(rep) + "\n").encode())
            except OSError:
                self.drop_conn(c)
                return
        self.conns[c] = buf


def main():
    if os.geteuid() != 0 and not caphw.SIM:
        log("capd must run as root")
        return 1
    Capd().serve()
    return 0


if __name__ == "__main__":
    sys.exit(main())
