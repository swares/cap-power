#!/usr/bin/env python3
"""capd - CardputerZero Cap power manager.

Owns the Cap's power policy. The Cap stays unpowered (or asleep) whenever nothing needs it,
and is ready when something does. "Something" is any of:
  * a lease over /run/cap/ctl (`cap-power use`, the socket API, the gpsd hook)
  * a known app running (exec-watch: shipped Store list, X-Cap-Resources= in a .desktop file,
    or /usr/share/cap-power/apps.d/*.conf)
  * a process holding the Cap's devices open (auto mode)
It also coexists with apps that switch the Cap's power themselves (/sys/class/leds/ext_5v_out):
an external switch-on is adopted, and an external switch-off while capd has users is reverted.

Protocol: one JSON object per line, one JSON reply per line.
  {"op":"acquire","res":["lora"],"tag":"myapp"}   lease lives until released or the connection closes
  {"op":"release","lease":3}
  {"op":"hold","name":"gpsd","res":["gnss"]}       named hold, not tied to the connection
  {"op":"unhold","name":"gpsd"}
  {"op":"mode","mode":"auto|on|off"}               persisted
  {"op":"set","key":"GNSS_MODE","value":"off"}     persisted (GNSS_MODE, WARM_HOLD, GRACE, AUTO_DETECT_OPENS, EXEC_WATCH)
  {"op":"status"} | {"op":"probe"} | {"op":"report"} | {"op":"apps"}
"""
import ctypes
import glob
import json
import os
import selectors
import shlex
import signal
import socket
import struct
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import caphw  # noqa: E402

VERSION = "0.4.0"
CONF = os.environ.get("CAP_CONF", "/etc/default/cap-power")
STATE_DIR = os.environ.get("CAP_STATE_DIR", "/var/lib/cap-power")
RUN_DIR = os.environ.get("CAP_RUN_DIR", "/run/cap")
SHARE_DIR = os.environ.get("CAP_SHARE_DIR", "/usr/share/cap-power")
DEFAULTS = {
    "CAP_PROFILE": "auto", "MODE": "auto", "AUTO_DETECT_OPENS": "yes", "EXEC_WATCH": "yes",
    "EXTERNAL_RAIL": "adopt", "GNSS_MODE": "warm", "WARM_HOLD": "600", "GRACE": "30",
    "GNSS_IDLE_AFTER_POWERUP": "3", "GNSS_STANDBY_SECS": "600",
    "GNSS_DEV": "/dev/serial0", "GNSS_BAUD": "115200",
    "SPI_DEV": "/dev/spidev0.1", "NFC_SPI_DEV": "/dev/spidev0.2",
    "RAIL_LED": "/sys/class/leds/ext_5v_out",
    "APP_DESKTOP_DIRS": "/usr/share/APPLaunch/applications /usr/share/gh0st/applications",
    "APP_CONF_DIRS": "/usr/share/cap-power/apps.d /etc/cap-power/apps.d",
    "DPKG_INFO": "/var/lib/dpkg/info",
    "CC1101_SETTLE_MS": "1500",
}
RUNTIME_KEYS = {"GNSS_MODE": ("warm", "off"), "WARM_HOLD": None, "GRACE": None,
                "AUTO_DETECT_OPENS": ("yes", "no"), "EXEC_WATCH": ("yes", "no")}
LOW_POWER = ("sleep", "standby", "off")


LOG_KEEP = 400
_log_lines = []


def log(*a):
    """stderr (journal, where the image keeps one) plus /run/cap/capd.log (RAM, last LOG_KEEP
    lines) so `cap-power log` works on images without a journal (Gh0st OS turns logging off)."""
    msg = " ".join(str(x) for x in a)
    print(msg, file=sys.stderr, flush=True)
    _log_lines.append(time.strftime("%Y-%m-%d %H:%M:%S ") + msg)
    path = os.path.join(RUN_DIR, "capd.log")
    try:
        os.makedirs(RUN_DIR, exist_ok=True)
        if len(_log_lines) > LOG_KEEP:
            del _log_lines[:-LOG_KEEP // 2]
            with open(path, "w") as f:          # trim the file to the kept tail
                f.write("\n".join(_log_lines) + "\n")
        else:
            with open(path, "a") as f:
                f.write(_log_lines[-1] + "\n")
        os.chmod(path, 0o644)
    except OSError:
        pass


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
    settle = 0.0              # seconds after the rail comes up before the Cap answers
    can_cut_power = True      # False: never switch the Cap off once powered (Cap CC1101)

    def __init__(self, d):
        self.d = d

    def dev_resources(self):          # device path -> resources (auto mode, holder checks)
        return {}

    def on_rail_up(self):             # set states for a freshly powered Cap. Must not sleep parts.
        pass

    def idle_delay(self, res):        # seconds an unused part stays up after power-up
        return int(self.d.cfg["GRACE"])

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
    name, resources, settle = "lora1262", ("gnss", "lora"), 0.1

    def __init__(self, d):
        super().__init__(d)
        c = d.cfg
        self.sx = caphw.SX1262(c["SPI_DEV"])
        self.gnss = caphw.Gnss(c["GNSS_DEV"], int(c["GNSS_BAUD"]))
        self.ioe = caphw.PI4IOE()

    def dev_resources(self):
        c = self.d.cfg
        return {c["SPI_DEV"]: ["lora"], os.path.realpath(c["GNSS_DEV"]): ["gnss"]}

    def idle_delay(self, res):
        if res == "gnss":
            return int(self.d.cfg["GNSS_IDLE_AFTER_POWERUP"])
        return int(self.d.cfg["GRACE"])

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
        # Power-on state: GNSS free-runs, SX1262 in STDBY_RC. Nothing is put to sleep here:
        # an app may already be talking to the radio. Idle parts go down later, via timers.
        self.d.state["gnss"] = "running"
        self.d.state["lora"] = "idle"

    def activate(self, res):
        if res == "gnss":
            if self.d.state.get("gnss") == "standby":
                self.gnss.wake()
                time.sleep(0.5)
            self.d.cancel("gnss-rearm")
            self.d.cancel("gnss-warm")
        elif res == "lora":
            if self.d.state.get("lora") == "sleep":      # only touch the radio if we slept it
                r = self.sx.check()
                if not r["ok"]:
                    log(f"lora: SX1262 did not answer after wake: {r}")
            try:
                self.ioe.antenna(True)
            except OSError as e:
                log(f"lora: antenna switch: {e}")

    def deactivate(self, res):
        if res == "gnss":
            was_used = self.d.state.get("gnss") == "active"
            self._gnss_standby()
            # warm hold only after real use: a GNSS that was never used (power-up for LoRa,
            # an app's own switch-on) goes down with the rest of the Cap
            if was_used and self.d.cfg["GNSS_MODE"] == "warm":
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
        if key == "gnss-rearm" and self.d.rail_on and self.d.state.get("gnss") == "standby" \
                and not self.d.held("gnss"):
            self._gnss_standby()
        elif key == "gnss-warm":
            self.d.maybe_rail_off()

    def before_rail_off(self):
        self.d.cancel("gnss-rearm")
        self.d.cancel("gnss-warm")

    def probe(self):
        out = {"profile": self.name, "ioe_present": self.ioe.present()}
        out["sx1262"] = self.sx.check()
        out["gnss_sentences_2s"] = self.gnss.listen(2.0) if self.d.state.get("gnss") == "running" else "standby"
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
    """Cap CC1101 (CC1101 + ST25R3916). EXPERIMENTAL: pins confirmed from ZeroSub/SubGHz sources,
    not yet run on hardware by cap-power.
      CC1101: spidev0.1 (CE1), GDO0=G15, RF_SW0=G14 (RF_SW1 is driven by the CC1101's GDO2)
      POWER_EN=G26 active high, plus ext_5v_out; the Cap needs ~1.5 s after power-on
      ST25R3916 NFC: spidev0.2 (BSP overlay spi0-spidev2-gpio22-overlay, CS2=G22), mode 1, IRQ=G23
    Power is never switched off once on: the Cap shares SPI with the LCD and cutting its I/O supply
    can freeze the display (M5Stack's own Cap-CC1101 apps never switch it off either). Idle = chip
    sleep (~140 uA)."""
    name, experimental, resources, can_cut_power = "cc1101", True, ("subghz", "nfc"), False

    def __init__(self, d):
        super().__init__(d)
        self.cc = caphw.CC1101(d.cfg["SPI_DEV"])
        self.nfc = caphw.ST25R3916(d.cfg["NFC_SPI_DEV"], 22)
        self.pwr = caphw.Pin(26)
        self.settle_pwr = int(d.cfg["CC1101_SETTLE_MS"]) / 1000

    def dev_resources(self):
        return {self.d.cfg["SPI_DEV"]: ["subghz"], self.d.cfg["NFC_SPI_DEV"]: ["nfc"]}

    def power_en(self, on):
        self.pwr.out(on)

    def on_rail_up(self):
        self.power_en(True)
        time.sleep(self.settle_pwr if not caphw.SIM else 0)
        self.d.state["subghz"] = "idle"    # CC1101 powers up in IDLE (~1.7 mA)
        self.d.state["nfc"] = "sleep"      # ST25R3916 powers up in power-down mode

    def activate(self, res):
        if res == "subghz" and self.d.state.get("subghz") == "sleep":
            self.cc.strobe(caphw.CC1101.SIDLE)         # CS low wakes it from SPWD

    def deactivate(self, res):
        if res == "subghz":
            self.cc.power_down()
        self.d.state[res] = "sleep"

    def before_rail_off(self):
        pass                                           # never cut (see class docstring)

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
        d.ensure_rail()
        r["cc1101_power_en_high"] = self.cc.ident()
        r["power_en_active"] = "high" if r["cc1101_power_en_high"]["ok"] else "unknown"
        r["st25r3916"] = self.nfc.ident()
        r["nfc_spidev"] = os.path.exists(self.d.cfg["NFC_SPI_DEV"])
        m("powered_cc1101_idle")
        try:
            self.cc.power_down()
            d.state["subghz"] = "sleep"
            m("cc1101_spwd")
        except OSError as e:
            r["spwd_error"] = str(e)
        r["note"] = "power is never cut on this Cap (display freeze risk), so there is no rail-off figure"
        return r


def detect(d):
    """Returns (profile class, reason, leave_powered)."""
    want = d.cfg["CAP_PROFILE"]
    if want in ("lora1262", "cc1101", "none"):
        cls = {"lora1262": Lora1262, "cc1101": CC1101Cap, "none": NoCap}[want]
        return cls, "config", False
    if not d.rail.available():
        if os.path.exists(d.cfg["RAIL_LED"]):
            log(f"detect: cannot write {d.cfg['RAIL_LED']}/brightness - is the tmpfiles rule applied? "
                "(sudo systemd-tmpfiles --create /usr/lib/tmpfiles.d/cap-power.conf)")
        else:
            log("detect: no rail control (/sys/class/leds/ext_5v_out) - is this a CardputerZero?")
        return NoCap, "no-rail-control", False
    was = d.rail.get()
    d.rail.set(True)
    time.sleep(0.3 if not caphw.SIM else 0)
    if caphw.PI4IOE().present():
        if not was:
            d.rail.set(False)
        return Lora1262, "i2c 0x43 present", False
    if caphw.Pin.available():
        pin = caphw.Pin(26)
        pin.out(True)
        time.sleep(int(d.cfg["CC1101_SETTLE_MS"]) / 1000 if not caphw.SIM else 0)
        if caphw.CC1101(d.cfg["SPI_DEV"]).ident()["ok"]:
            return CC1101Cap, "cc1101 PARTNUM/VERSION", True      # keep powered (never cut)
        pin.out(False)
    if not was:
        d.rail.set(False)
    return NoCap, "no known cap answered", False


# ======================================================================= inotify (auto mode)
IN_CLOSE_WRITE, IN_CLOSE_NOWRITE, IN_OPEN, IN_Q_OVERFLOW = 0x08, 0x10, 0x20, 0x4000
IN_NONBLOCK, IN_CLOEXEC = 0o4000, 0o2000000


class Inotify:
    """Counts opens and closes of the Cap's device nodes, by any process of any user.
    capd runs without root, so it can't look into other users' /proc/<pid>/fd; the kernel
    still reports every open and close of a watched inode. capd's own brief opens show up
    as an open/close pair and cancel out."""

    def __init__(self, paths):
        libc = ctypes.CDLL(None, use_errno=True)
        self.fd = libc.inotify_init1(IN_NONBLOCK | IN_CLOEXEC)
        if self.fd < 0:
            raise OSError(ctypes.get_errno(), "inotify_init1")
        self.wd = {}
        self.count = {}
        for p in paths:
            w = libc.inotify_add_watch(self.fd, p.encode(), IN_OPEN | IN_CLOSE_WRITE | IN_CLOSE_NOWRITE)
            if w < 0:
                log(f"auto: cannot watch {p} (errno {ctypes.get_errno()})")
            else:
                self.wd[w] = p
                self.count[p] = 0

    def drain(self):
        """Apply queued events. Returns True if the queue overflowed (counts unreliable)."""
        overflow = False
        while True:
            try:
                buf = os.read(self.fd, 8192)
            except BlockingIOError:
                return overflow
            i = 0
            while i + 16 <= len(buf):
                wd, mask, _cookie, ln = struct.unpack_from("=iIII", buf, i)
                i += 16 + ln
                if mask & IN_Q_OVERFLOW:
                    overflow = True
                p = self.wd.get(wd)
                if p is None:
                    continue
                if mask & IN_OPEN:
                    self.count[p] += 1
                if mask & (IN_CLOSE_WRITE | IN_CLOSE_NOWRITE):
                    self.count[p] = max(0, self.count[p] - 1)

    def seed(self, visible):
        """Start from what /proc shows (exact for root or same-user processes)."""
        for p, pids in visible.items():
            if p in self.count:
                self.count[p] = len(pids)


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


# ======================================================================= exec-watch (known apps)
INTERPRETERS = {"sh", "bash", "dash", "python3", "python", "env", "vim", "vi", "nano"}


def exec_targets(exec_line):
    """Absolute program paths named by a .desktop Exec= line (script for interpreters)."""
    try:
        argv = shlex.split(exec_line)
    except ValueError:
        argv = exec_line.split()
    argv = [a for a in argv if not a.startswith("%")]
    out = []
    for i, a in enumerate(argv[:3]):
        base = os.path.basename(a)
        if a.startswith("/"):
            out.append(os.path.realpath(a))
            if base not in INTERPRETERS:
                break
        elif base not in INTERPRETERS:
            break
    return out


def read_desktop(path):
    keys = {}
    try:
        with open(path, errors="replace") as f:
            for line in f:
                if "=" in line and not line.startswith("#"):
                    k, v = line.split("=", 1)
                    keys.setdefault(k.strip(), v.strip())
    except OSError:
        pass
    return keys


def split_list(s):
    return [x for x in s.replace(";", ",").replace(" ", ",").split(",") if x]


class AppRegistry:
    """Programs that need the Cap. Sources, later ones win for the same name:
    1. shipped list /usr/share/cap-power/known-apps.list ("<package> <resources> [title]")
    2. /usr/share/cap-power/apps.d/*.conf and /etc/cap-power/apps.d/*.conf
       (name=, package=, exec=, resources=)
    3. X-Cap-Resources= in .desktop files of the launcher directories"""

    def __init__(self, cfg):
        self.cfg = cfg
        self.rules = {}           # name -> {"resources": [...], "targets": set(), "source": str}
        self.stamp = None

    def _dirs(self):
        return (split_list(self.cfg["APP_DESKTOP_DIRS"]) + split_list(self.cfg["APP_CONF_DIRS"])
                + [SHARE_DIR, self.cfg["DPKG_INFO"]])

    def changed(self):
        st = []
        for d in self._dirs():
            try:
                st.append(os.stat(d).st_mtime_ns)
            except OSError:
                st.append(0)
        if st != self.stamp:
            self.stamp = st
            return True
        return False

    def package_targets(self, pkg):
        info = self.cfg["DPKG_INFO"]
        files = []
        for lst in (f"{info}/{pkg}.list", f"{info}/{pkg}:arm64.list", f"{info}/{pkg}:all.list"):
            try:
                with open(lst) as f:
                    files += [l.strip() for l in f if l.strip()]
            except OSError:
                continue
        if not files:
            return set()
        out = set()
        for p in files:
            if p.endswith(".desktop") and "/applications/" in p:
                out.update(exec_targets(read_desktop(p).get("Exec", "")))
            elif (("/bin/" in p or "/sbin/" in p or "/libexec/" in p or p.startswith("/opt/"))
                  and os.path.isfile(p) and os.access(p, os.X_OK)):
                out.add(os.path.realpath(p))
        return out

    def load(self):
        rules = {}
        known = os.path.join(SHARE_DIR, "known-apps.list")
        try:
            with open(known) as f:
                for line in f:
                    line = line.split("#", 1)[0].strip()
                    if not line:
                        continue
                    parts = line.split(None, 2)
                    if len(parts) < 2:
                        continue
                    pkg, res = parts[0], split_list(parts[1])
                    t = self.package_targets(pkg)
                    if t:
                        rules[pkg] = {"resources": res, "targets": t, "source": "known-apps"}
        except OSError:
            pass
        for d in split_list(self.cfg["APP_CONF_DIRS"]):
            for p in sorted(glob.glob(os.path.join(d, "*.conf"))):
                kv = {}
                with open(p, errors="replace") as f:
                    for line in f:
                        line = line.split("#", 1)[0].strip()
                        if "=" in line:
                            k, v = line.split("=", 1)
                            kv[k.strip()] = v.strip()
                name = kv.get("name") or os.path.splitext(os.path.basename(p))[0]
                t = {os.path.realpath(x) for x in kv.get("exec", "").split()}
                if kv.get("package"):
                    t |= self.package_targets(kv["package"])
                res = split_list(kv.get("resources", ""))
                if t and res:
                    rules[name] = {"resources": res, "targets": t, "source": p}
        for d in split_list(self.cfg["APP_DESKTOP_DIRS"]):
            for p in sorted(glob.glob(os.path.join(d, "*.desktop"))):
                k = read_desktop(p)
                res = split_list(k.get("X-Cap-Resources", ""))
                t = set(exec_targets(k.get("Exec", "")))
                if res and t:
                    name = os.path.splitext(os.path.basename(p))[0]
                    rules[name] = {"resources": res, "targets": t, "source": p}
        self.rules = rules
        self.index = {}
        for name, r in rules.items():
            for t in r["targets"]:
                self.index[t] = name
        return len(rules)

    def match(self, pid):
        """Name of the rule this process belongs to, or None."""
        cands = []
        try:
            cands.append(os.path.realpath(f"/proc/{pid}/exe"))
        except OSError:
            pass
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                argv = f.read().split(b"\0")      # whole command line: launchers wrap apps (sh -c, bwrap)
            for a in argv:
                a = a.decode(errors="replace")
                if a.startswith("/"):
                    cands.append(os.path.realpath(a))
        except OSError:
            return None
        for c in cands:
            if c in self.index:
                return self.index[c]
        return None


NETLINK_CONNECTOR, CN_IDX_PROC = 11, 1
PROC_EVENT_EXEC, PROC_EVENT_EXIT = 0x00000002, 0x80000000


class ProcConnector:
    """Kernel process events (exec/exit) - needs root. Lets capd power the Cap within
    milliseconds of a known app starting, before it touches the hardware."""

    def __init__(self):
        self.sock = socket.socket(socket.AF_NETLINK, socket.SOCK_DGRAM, NETLINK_CONNECTOR)
        self.sock.bind((os.getpid(), CN_IDX_PROC))
        cn = struct.pack("=IIIIHH", CN_IDX_PROC, 1, 0, 0, 4, 0) + struct.pack("=I", 1)
        self.sock.send(struct.pack("=IHHII", 16 + len(cn), 3, 0, 0, os.getpid()) + cn)
        self.sock.setblocking(False)
        self.self_test()

    def self_test(self):
        """Subscribing works even on kernels built without CONFIG_PROC_EVENTS, where no event
        ever arrives. Start a throwaway process and require its exec event."""
        import subprocess
        import select as _select
        child = subprocess.Popen(["/bin/true"])
        child.wait()
        end = time.monotonic() + 1.0
        while time.monotonic() < end:
            if _select.select([self.sock], [], [], 0.1)[0]:
                if any(k == "exec" and p == child.pid for k, p, _ in self.events()):
                    return
        self.sock.close()
        raise OSError("none arrive - CONFIG_PROC_EVENTS off?")

    def events(self):
        out = []
        while True:
            try:
                d = self.sock.recv(4096)
            except BlockingIOError:
                return out
            if len(d) < 60:
                continue
            what, = struct.unpack_from("=I", d, 36)
            ts, = struct.unpack_from("=Q", d, 44)            # ns, CLOCK_MONOTONIC
            pid, tgid = struct.unpack_from("=ii", d, 52)
            if what == PROC_EVENT_EXEC:
                out.append(("exec", tgid, ts))
            elif what == PROC_EVENT_EXIT and pid == tgid:
                out.append(("exit", tgid, ts))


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
        self.auto_pids = {}      # res -> {pids holding its devices}
        self.scan_seen = {}      # pid -> start time (ticks): already checked, not an app
        self.apps = {}           # pid -> rule name (exec-watch)
        self.held_res = set()    # resources whose devices some process has open (last scan)
        self.timers = {}         # key -> deadline (monotonic)
        self.state = {}          # res -> off|on|running|idle|active|sleep|standby
        self.next_id = 1
        self.sel = selectors.DefaultSelector()
        self.conns = {}
        self.ino = self.pc = None
        self.registry = AppRegistry(self.cfg)
        cls, why, leave_on = detect(self)
        self.profile = cls(self)
        self.detect_reason = why
        for r in self.profile.resources:
            self.state[r] = "off"
        log(f"capd {VERSION}: profile={self.profile.name} ({why}) mode={self.mode}"
            f"{' EXPERIMENTAL' if self.profile.experimental else ''}")
        if leave_on:
            self.rail_on = True
            self.profile.on_rail_up()
            self.schedule_idle()
        elif self.rail.get() and self.profile.resources:
            self.adopt_external()           # an app powered the Cap before we started

    # ---------------------------------------------------------- bookkeeping
    def users(self, res):
        u = [l["tag"] for l in self.leases.values() if res in l["res"]]
        u += [f"hold:{n}" for n, rs in self.holds.items() if res in rs]
        u += [f"auto:{c}" for c in self.auto.get(res, [])]
        u += sorted({f"app:{n}" for n in self.apps.values()
                     if res in self.registry.rules.get(n, {}).get("resources", [])})
        if self.mode == "on":
            u.append("mode:on")
        return u

    def needed(self, res):
        return bool(self.users(res))

    def held(self, res):
        """Is a device of this resource open by some process right now?"""
        devs = [d for d, rs in self.profile.dev_resources().items() if res in rs and os.path.exists(d)]
        if not devs:
            return False
        if self.ino:
            self.ino.drain()
            if any(self.ino.count.get(d, 0) > 0 for d in devs):
                return True
        return any(holders(devs).values())

    def timer(self, key, secs):
        self.timers[key] = time.monotonic() + secs

    def cancel(self, key):
        self.timers.pop(key, None)

    def has_timer(self, key):
        return key in self.timers

    # ---------------------------------------------------------- rail
    def set_rail(self, on):
        if self.rail.available():
            self.rail.set(on)
        self.rail_on = on
        if not on:
            for r in self.profile.resources:
                self.state[r] = "off"
            for k in [k for k in self.timers if k.startswith("release:")]:
                self.cancel(k)

    def force_rail(self, on):       # used by report
        self.set_rail(on)

    def schedule_idle(self):
        for r in self.profile.resources:
            if not self.needed(r) and self.state.get(r) not in LOW_POWER:
                self.timer(f"release:{r}", self.profile.idle_delay(r))

    def ensure_rail(self):
        if not self.rail_on:
            log("rail on")
            self.set_rail(True)
            for r in self.profile.resources:
                self.state[r] = "on"
            time.sleep(self.profile.settle if not caphw.SIM else 0)
            self.profile.on_rail_up()
            self.schedule_idle()

    def adopt_external(self):
        log("rail: switched on outside capd (an app?) - adopting it")
        self.rail_on = True
        for r in self.profile.resources:
            self.state[r] = "on"
        self.profile.on_rail_up() if self.profile.can_cut_power else None
        if not self.profile.can_cut_power:
            for r in self.profile.resources:
                self.state[r] = "idle" if r == "subghz" else "sleep"
        for r in self.profile.resources:            # nothing goes down before GRACE when an app did this
            if not self.needed(r):
                self.timer(f"release:{r}", int(self.cfg["GRACE"]))

    def owner_of(self, pid):
        """The app a process belongs to (it or an ancestor matched exec-watch), else the process."""
        p = pid
        for _ in range(16):
            if p in self.apps:
                return f"app:{self.apps[p]}"
            try:
                with open(f"/proc/{p}/stat") as f:
                    p = int(f.read().rsplit(")", 1)[1].split()[1])
            except (OSError, ValueError, IndexError):
                break
            if p <= 1:
                break
        return f"pid:{pid}"

    def owners(self):
        """Distinct parties using the Cap right now."""
        o = set()
        if self.mode == "on":
            o.add("mode:on")
        o |= {f"lease:{l['tag']}" for l in self.leases.values()}
        o |= {f"hold:{n}" for n in self.holds}
        o |= {f"app:{n}" for n in self.apps.values()}
        for pids in self.auto_pids.values():
            o |= {self.owner_of(p) for p in pids}
        if self.held_res and not self.apps and not any(self.auto_pids.values()):
            o.add("device")             # open by a process capd can't see (another user)
        return o

    def check_rail(self):
        if not self.rail.available() or not self.profile.resources:
            return
        try:
            actual = self.rail.get()
        except OSError:
            return
        if actual and not self.rail_on:
            if self.mode == "off" or self.cfg["EXTERNAL_RAIL"] != "adopt":
                self.rail_on = True          # note it, don't manage it
                return
            self.adopt_external()
            self.publish()
        elif not actual and self.rail_on:
            users = sorted({u for r in self.profile.resources for u in self.users(r)})
            owners = self.owners()
            self.set_rail(False)
            if users and len(owners) <= 1 and all(o.startswith(("app:", "pid:", "device")) for o in owners):
                # The only user is one app (with its own open devices): it switched the Cap off
                # itself, normally as it exits. Respect that instead of power-cycling the Cap.
                log(f"rail: switched off by its only user {sorted(owners)} - accepting")
                self.profile.before_rail_off()
            elif users and self.mode != "off":
                log(f"rail: switched off outside capd while in use by {users} - switching it back on")
                for r in self.profile.resources:
                    if self.needed(r):
                        try:
                            self.bring_up(r)
                        except RuntimeError as e:
                            log(f"rail: {e}")
            else:
                log("rail: switched off outside capd")
                self.profile.before_rail_off()
            self.publish()

    def rail_needed(self):
        if self.mode == "on":
            return True
        if any(self.needed(r) for r in self.profile.resources):
            return True
        if self.held_res:
            return True
        if any(k.startswith("release:") for k in self.timers):
            return True
        return self.profile.rail_needed_extra()

    def maybe_rail_off(self):
        if not self.rail_on or self.rail_needed():
            return
        if not self.profile.can_cut_power:
            for r in self.profile.resources:
                if self.state.get(r) not in LOW_POWER:
                    self.profile.deactivate(r)
            return
        log("rail off")
        self.profile.before_rail_off()
        self.set_rail(False)
        self.publish()

    # ---------------------------------------------------------- resource transitions
    def bring_up(self, res):
        if self.mode == "off":
            raise RuntimeError("cap-power mode is off")
        if res not in self.profile.resources:
            raise RuntimeError(f"resource '{res}' not available on profile '{self.profile.name}'")
        self.cancel(f"release:{res}")
        self.ensure_rail()
        if self.state.get(res) != "active":
            log(f"{res}: activate")
            self.profile.activate(res)
            self.state[res] = "active"

    def maybe_release(self, res):
        if res in self.profile.resources and not self.needed(res) \
                and self.state.get(res) not in LOW_POWER:
            self.timer(f"release:{res}", int(self.cfg["GRACE"]))

    def run_timers(self):
        now = time.monotonic()
        for key in [k for k, t in self.timers.items() if t <= now]:
            self.timers.pop(key, None)
            if key.startswith("release:"):
                res = key.split(":", 1)[1]
                if self.needed(res) or not self.rail_on:
                    pass
                elif self.held(res):
                    self.timer(key, int(self.cfg["GRACE"]))      # a process still has it open
                    continue
                elif self.state.get(res) not in LOW_POWER:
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
                if self.profile.can_cut_power:
                    self.profile.before_rail_off()
                    self.set_rail(False)
                else:
                    for r in self.profile.resources:
                        if self.state.get(r) not in LOW_POWER:
                            self.profile.deactivate(r)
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

    # ---------------------------------------------------------- auto mode (device holders)
    def auto_scan(self):
        devres = self.profile.dev_resources()
        if not devres:
            return
        h = holders([d for d in devres if os.path.exists(d)])      # only what capd may see
        if self.ino and self.ino.drain():
            log("auto: event queue overflowed - recounting from what /proc shows")
            self.ino.seed(h)
        want, want_pids = {}, {}
        for dev, pids in h.items():
            n = self.ino.count.get(dev, 0) if self.ino else len(pids)
            if not pids and n <= 0:
                continue
            for r in devres[dev]:
                names = sorted({comm(p) for p in pids}) or ["(device open)"]
                want.setdefault(r, []).extend(names)
                want_pids.setdefault(r, set()).update(pids)
        self.held_res = set(want)
        self.auto_pids = want_pids
        if self.cfg["AUTO_DETECT_OPENS"] != "yes" or self.mode == "off":
            if self.auto:
                self.auto.clear()
                for r in self.profile.resources:
                    self.maybe_release(r)
            return
        changed = False
        for r in self.profile.resources:
            before, after = self.auto.get(r), want.get(r)
            if after and not before:
                pids = ",".join(map(str, sorted(want_pids.get(r, ()))))
                log(f"auto: {r} opened by {after}" + (f" (pid {pids})" if pids else ""))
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

    # ---------------------------------------------------------- exec-watch
    def app_started(self, pid, name, via="scan"):
        if pid in self.apps:
            return
        first = name not in self.apps.values()
        self.apps[pid] = name
        res = [r for r in self.registry.rules[name]["resources"] if r in self.profile.resources]
        if first:
            log(f"app: {name} started (pid {pid}, seen via {via}) -> {res or 'nothing on this Cap'}")
        if self.mode == "off":
            return
        for r in res:
            try:
                self.bring_up(r)
            except RuntimeError as e:
                log(f"app: {e}")
        self.publish()

    def app_exited(self, pid):
        name = self.apps.pop(pid, None)
        if name is None:
            return
        if name not in self.apps.values():
            log(f"app: {name} exited")
        for r in self.registry.rules.get(name, {}).get("resources", []):
            self.maybe_release(r)
        self.publish()

    def app_scan(self):
        if self.cfg["EXEC_WATCH"] != "yes" or not self.registry.rules:
            for pid in list(self.apps):
                self.app_exited(pid)
            return
        # Runs every second. Kernel start events miss apps launched inside Gh0st's sandbox
        # (their own namespaces), so this scan is what catches those. To stay cheap it only
        # looks at processes it hasn't checked yet, plus young ones (a launcher's helper often
        # becomes the app a moment after it starts).
        if self.pc:
            self.on_proc_events()               # pending start events win over the scan
        try:
            with open("/proc/uptime") as f:
                uptime = float(f.read().split()[0])
        except OSError:
            uptime = None
        tck = os.sysconf("SC_CLK_TCK")
        alive, seen = set(), {}
        for p in os.listdir("/proc"):
            if not p.isdigit():
                continue
            pid = int(p)
            if pid in self.apps:
                alive.add(pid)
                continue
            try:
                with open(f"/proc/{pid}/stat") as f:
                    start = int(f.read().rsplit(")", 1)[1].split()[19])
            except (OSError, ValueError, IndexError):
                continue
            young = uptime is not None and uptime - start / tck < 5
            if self.scan_seen.get(pid) == start and not young:
                seen[pid] = start
                continue
            name = self.registry.match(pid)
            if name:
                alive.add(pid)
                self.app_started(pid, name)
            else:
                seen[pid] = start
        self.scan_seen = seen
        for pid in [p for p in self.apps if p not in alive]:
            self.app_exited(pid)

    def on_proc_events(self):
        for kind, pid, ts in self.pc.events():
            if self.cfg["EXEC_WATCH"] != "yes":
                continue
            self.scan_seen.pop(pid, None)
            if kind == "exec":
                name = self.registry.match(pid)
                if name:
                    lag = (time.monotonic_ns() - ts) / 1e6
                    self.app_started(pid, name, f"exec event, +{lag:.0f} ms")
                elif pid in self.apps:           # exec'd into something else
                    self.app_exited(pid)
            else:
                self.app_exited(pid)

    def reload_registry(self):
        n = self.registry.load()
        self.scan_seen = {}
        log(f"apps: {n} known app(s) installed")
        self.app_scan()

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
            "apps_running": sorted(set(self.apps.values())),
            "apps_known": len(self.registry.rules),
            "exec_watch": ("off" if self.cfg["EXEC_WATCH"] != "yes"
                           else "proc-connector" if self.pc else "scan"),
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
        lines.append("apps=" + ",".join(st["apps_running"]))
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
            if req.get("key") == "EXEC_WATCH":
                self.app_scan()
            return {"ok": True}
        if op == "status":
            return {"ok": True, "status": self.status()}
        if op == "apps":
            return {"ok": True, "apps": {n: {"resources": r["resources"], "source": r["source"],
                                             "programs": sorted(r["targets"])}
                                         for n, r in sorted(self.registry.rules.items())},
                    "running": {str(p): n for p, n in self.apps.items()}}
        if op in ("probe", "report"):
            busy = [r for r in self.profile.resources if self.needed(r) or self.held(r)]
            if op == "report" and busy:
                raise RuntimeError(f"cap in use ({busy}); stop those apps first")
            if op == "probe":
                self.ensure_rail()
                out = self.profile.probe()
                self.maybe_rail_off()
            else:
                out = self.profile.report()
                if self.profile.can_cut_power:
                    self.set_rail(False)
                else:
                    self.schedule_idle()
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
            paths = [p for p in self.profile.dev_resources() if os.path.exists(p)]
            if paths:
                self.ino = Inotify(paths)
                self.ino.seed(holders(paths))
                self.sel.register(self.ino.fd, selectors.EVENT_READ, "ino")
        except OSError as e:
            log(f"auto: inotify unavailable: {e}")
        if self.profile.resources:
            try:
                if os.environ.get("CAP_NO_PROC_EVENTS") == "1":     # tests: behave like a sandboxed launch
                    raise OSError("disabled by CAP_NO_PROC_EVENTS")
                self.pc = ProcConnector()
                self.sel.register(self.pc.sock, selectors.EVENT_READ, "proc")
            except OSError as e:
                log(f"apps: kernel process events unavailable ({e}); scanning /proc every second instead")
            self.registry.changed()
            self.reload_registry()
        if self.mode == "on":
            self.set_mode("on")
        self.auto_scan()
        self.publish()
        last = {"scan": 0.0, "pub": 0.0, "rail": 0.0, "apps": 0.0, "reg": time.monotonic()}
        stop = []
        signal.signal(signal.SIGTERM, lambda *a: stop.append(1))
        signal.signal(signal.SIGINT, lambda *a: stop.append(1))
        signal.signal(signal.SIGHUP, lambda *a: self.reload_registry())
        while not stop:
            nxt = min(self.timers.values(), default=time.monotonic() + 1)
            timeout = max(0.05, min(1.0, nxt - time.monotonic()))
            ready = self.sel.select(timeout)
            # process starts first, then device opens: an app that starts and opens a device in
            # the same instant is then seen as the app it is, not just as an open device
            ready.sort(key=lambda e: {"proc": 0, "ino": 1}.get(e[0].data, 2))
            for key, _ in ready:
                if key.data == "srv":
                    try:
                        c, _ = srv.accept()
                        c.setblocking(True)
                        self.sel.register(c, selectors.EVENT_READ, "conn")
                        self.conns[c] = b""
                    except BlockingIOError:
                        pass
                elif key.data == "ino":
                    if self.pc:
                        self.on_proc_events()
                    if self.profile.resources:
                        self.app_scan()         # attribute the opener to its app first
                    self.auto_scan()
                    last["scan"] = time.monotonic()
                elif key.data == "proc":
                    self.on_proc_events()
                else:
                    self.on_conn(key.fileobj)
            now = time.monotonic()
            if now - last["rail"] >= 1:
                self.check_rail()
                last["rail"] = now
            if (self.auto or self.held_res) and now - last["scan"] > 3:      # catch closes
                self.auto_scan()
                last["scan"] = now
            if self.profile.resources and now - last["apps"] >= 1:
                self.app_scan()
                last["apps"] = now
            if self.profile.resources and now - last["reg"] >= 10:
                if self.registry.changed():
                    self.reload_registry()
                last["reg"] = now
            self.run_timers()
            if now - last["pub"] > 10:
                self.publish()
                last["pub"] = now
        if self.rail_on and self.profile.can_cut_power:
            log("stopping: cap off")
            self.profile.before_rail_off()
            self.set_rail(False)
        elif self.rail_on:
            log("stopping: cap parts asleep (power kept on for this Cap)")
            for r in self.profile.resources:
                if self.state.get(r) not in LOW_POWER:
                    self.profile.deactivate(r)
        try:
            os.unlink(path)
        except OSError:
            pass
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
    Capd().serve()
    return 0


if __name__ == "__main__":
    sys.exit(main())
