"""caphw - stdlib-only hardware access for CardputerZero Caps.

Everything here is synchronous and small. capd (root) is the only intended caller.
Set CAP_SIM=1 to replace all hardware with an in-memory simulation (used for tests).
"""
import ctypes
import fcntl
import os
import select
import shutil
import struct
import subprocess
import termios
import time

SIM = os.environ.get("CAP_SIM") == "1"
SIM_LOG = []          # (time, op) records in simulation mode


def _sim(op):
    SIM_LOG.append((time.monotonic(), op))


# --------------------------------------------------------------------- rail
class Rail:
    """Cap 5 V enable. Stock overlay exposes PYG13_HAT_EN as gpio-leds 'ext_5v_out'."""

    def __init__(self, led="/sys/class/leds/ext_5v_out"):
        self.led = led
        # simulation: the "sysfs" value lives in a file so tests can play an app that switches it
        self._simfile = os.environ.get("CAP_SIM_RAIL_FILE")

    def available(self):
        return SIM or os.access(os.path.join(self.led, "brightness"), os.W_OK)

    def get(self):
        if SIM:
            try:
                with open(self._simfile) as f:
                    on = f.read().strip() not in ("", "0")
                SIM_STATE["rail"] = on
                return on
            except (OSError, TypeError):
                return SIM_STATE.get("rail", False)
        with open(os.path.join(self.led, "brightness")) as f:
            return int(f.read().strip() or 0) > 0

    def set(self, on):
        if SIM:
            SIM_STATE["rail"] = bool(on)
            if self._simfile:
                with open(self._simfile, "w") as f:
                    f.write("255" if on else "0")
            _sim(f"rail {int(on)}")
            return
        trig = os.path.join(self.led, "trigger")
        try:
            with open(trig) as f:
                if "[none]" not in f.read():
                    with open(trig, "w") as w:
                        w.write("none")
        except OSError:
            pass
        with open(os.path.join(self.led, "brightness"), "w") as f:
            f.write("255" if on else "0")


# --------------------------------------------------------------------- GPIO (Raspberry Pi pinctrl)
class Pin:
    """Direct BCM pin control with the Raspberry Pi `pinctrl` tool (raspi-utils).
    pinctrl sets the pin without holding a request, so the state persists after it exits."""

    def __init__(self, bcm):
        self.bcm = bcm

    @staticmethod
    def available():
        return SIM or shutil.which("pinctrl") is not None

    def _run(self, *args):
        if SIM:
            _sim(f"pinctrl {self.bcm} {' '.join(args)}")
            if self.bcm == 26 and args and args[0] == "op":
                SIM_STATE["cc_pwr"] = args[1] == "dh"
            return ""
        return subprocess.run(["pinctrl", "set", str(self.bcm), *args],
                              check=True, capture_output=True, text=True).stdout

    def out(self, high):
        self._run("op", "dh" if high else "dl")

    def inp(self, pull="pn"):
        self._run("ip", pull)

    def func(self, alt):
        self._run(alt)


# --------------------------------------------------------------------- I2C (SMBus byte data via ioctl)
class _SmbusData(ctypes.Union):
    _fields_ = [("byte", ctypes.c_uint8), ("word", ctypes.c_uint16),
                ("block", ctypes.c_uint8 * 34)]


class _SmbusIoctl(ctypes.Structure):
    _fields_ = [("read_write", ctypes.c_uint8), ("command", ctypes.c_uint8),
                ("size", ctypes.c_uint32), ("data", ctypes.POINTER(_SmbusData))]


I2C_SLAVE, I2C_SMBUS = 0x0703, 0x0720
I2C_SMBUS_READ, I2C_SMBUS_WRITE, I2C_SMBUS_BYTE_DATA = 1, 0, 2


class I2C:
    def __init__(self, bus=1, addr=0x43):
        self.bus, self.addr = bus, addr
        self.simregs = {0x01: 0xA0, 0x03: 0x00, 0x05: 0x00, 0x07: 0xFF}

    def _xfer(self, rw, reg, val=0):
        fd = os.open(f"/dev/i2c-{self.bus}", os.O_RDWR)
        try:
            fcntl.ioctl(fd, I2C_SLAVE, self.addr)
            d = _SmbusData()
            d.byte = val
            a = _SmbusIoctl(rw, reg, I2C_SMBUS_BYTE_DATA, ctypes.pointer(d))
            fcntl.ioctl(fd, I2C_SMBUS, a)
            return d.byte
        finally:
            os.close(fd)

    def read(self, reg):
        if SIM:
            if SIM_STATE.get("cap_kind") != "lora1262" or not SIM_STATE.get("rail"):
                raise OSError(121, "Remote I/O error (sim)")
            return self.simregs.get(reg, 0)
        return self._xfer(I2C_SMBUS_READ, reg)

    def write(self, reg, val):
        if SIM:
            self.simregs[reg] = val & 0xFF
            _sim(f"i2c 0x{self.addr:02x} [{reg:#04x}]={val:#04x}")
            return
        self._xfer(I2C_SMBUS_WRITE, reg, val & 0xFF)

    def present(self):
        try:
            self.read(0x01)
            return True
        except OSError:
            return False


SIM_STATE = {"rail": False, "cap_kind": os.environ.get("CAP_SIM_KIND", "lora1262"), "gnss_standby": False}


# --------------------------------------------------------------------- SPI (spidev)
def _iow(nr, size):
    return (1 << 30) | (size << 16) | (ord("k") << 8) | nr


SPI_IOC_WR_MODE = _iow(1, 1)
SPI_IOC_WR_BITS = _iow(3, 1)
SPI_IOC_WR_SPEED = _iow(4, 4)
SPI_IOC_MESSAGE_1 = _iow(0, 32)
XFER_FMT = "<QQIIHBBBBBB"
SPI_NO_CS = 0x40


class Spi:
    def __init__(self, dev="/dev/spidev0.1", hz=1_000_000, mode=0):
        self.dev, self.hz, self.mode = dev, hz, mode
        self.fd = None

    def __enter__(self):
        if not SIM:
            self.fd = os.open(self.dev, os.O_RDWR)
            fcntl.ioctl(self.fd, SPI_IOC_WR_MODE, struct.pack("B", self.mode))
            fcntl.ioctl(self.fd, SPI_IOC_WR_BITS, struct.pack("B", 8))
            fcntl.ioctl(self.fd, SPI_IOC_WR_SPEED, struct.pack("<I", self.hz))
        return self

    def __exit__(self, *a):
        if self.fd is not None:
            os.close(self.fd)

    def xfer(self, data):
        data = bytes(data)
        n = len(data)
        if SIM:
            _sim(f"spi {data.hex()}")
            return _sim_spi(data)
        tx = ctypes.create_string_buffer(data, n)
        rx = ctypes.create_string_buffer(n)
        tr = struct.pack(XFER_FMT, ctypes.addressof(tx), ctypes.addressof(rx),
                         n, self.hz, 0, 8, 0, 0, 0, 0, 0)
        fcntl.ioctl(self.fd, SPI_IOC_MESSAGE_1, tr)
        return rx.raw[:n]


def _sim_spi(data):
    if not SIM_STATE.get("rail"):
        return b"\x00" * len(data)
    kind = SIM_STATE.get("cap_kind")
    if kind == "lora1262":
        if data[0] == 0xC0:
            return b"\x00\x2a"
        if data[0] == 0x1D:
            return b"\x00" * 4 + b"\x14\x24"[: len(data) - 4]
    if kind == "cc1101" and SIM_STATE.get("cc_pwr"):
        if data[0] == 0xF0:
            return b"\x0f\x00"
        if data[0] == 0xF1:
            return b"\x0f\x14"
    return b"\x00" * len(data)


# --------------------------------------------------------------------- SX1262
SX_MODES = {2: "STDBY_RC", 3: "STDBY_XOSC", 4: "FS", 5: "RX", 6: "TX"}


class SX1262:
    def __init__(self, dev="/dev/spidev0.1"):
        self.dev = dev

    def check(self):
        """Wake (NSS edge) and read status + LoRa sync word. Returns dict."""
        with Spi(self.dev) as s:
            s.xfer([0xC0, 0x00])
            time.sleep(0.010)
            st = s.xfer([0xC0, 0x00])[1]
            sync = s.xfer([0x1D, 0x07, 0x40, 0x00, 0x00, 0x00])[4:]
        ok = st not in (0x00, 0xFF) and sync not in (b"\x00\x00", b"\xff\xff")
        return {"ok": ok, "status": st, "mode": SX_MODES.get((st >> 4) & 7, "?"),
                "sync": sync.hex()}

    def sleep(self):
        with Spi(self.dev) as s:
            s.xfer([0xC0, 0x00])
            time.sleep(0.010)
            s.xfer([0x84, 0x00])      # SetSleep, cold start


# --------------------------------------------------------------------- PI4IOE5V6408 (Cap LoRa-1262)
class PI4IOE:
    def __init__(self, bus=1, addr=0x43):
        self.i2c = I2C(bus, addr)

    def present(self):
        return self.i2c.present()

    def antenna(self, on):
        """P0 drives the SX1262 RF switch. On: output high. Off: back to hi-z input."""
        d, o, h = self.i2c.read(0x03), self.i2c.read(0x05), self.i2c.read(0x07)
        if on:
            self.i2c.write(0x05, o | 0x01)
            self.i2c.write(0x03, d | 0x01)
            self.i2c.write(0x07, h & 0xFE)
        else:
            self.i2c.write(0x05, o & 0xFE)
            self.i2c.write(0x07, h | 0x01)
            self.i2c.write(0x03, d & 0xFE)


# --------------------------------------------------------------------- GNSS (AT6668, CASIC)
BAUDS = {9600: termios.B9600, 38400: termios.B38400, 57600: termios.B57600,
         115200: termios.B115200}


def nmea_cs(body):
    x = 0
    for c in body.encode("ascii"):
        x ^= c
    return f"{x:02X}"


def valid_sentences(buf):
    out = []
    for line in buf.split(b"\n"):
        line = line.strip()
        if not line.startswith(b"$") or b"*" not in line:
            continue
        try:
            body, cs = line[1:].decode("ascii").rsplit("*", 1)
        except (UnicodeDecodeError, ValueError):
            continue
        if cs[:2].upper() == nmea_cs(body):
            out.append("$" + body)
    return out


class Gnss:
    def __init__(self, dev="/dev/serial0", baud=115200):
        self.dev, self.baud = dev, baud

    def _open(self):
        fd = os.open(self.dev, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        a = termios.tcgetattr(fd)
        a[0] = a[1] = a[3] = 0
        a[2] = termios.CS8 | termios.CREAD | termios.CLOCAL
        a[4] = a[5] = BAUDS[self.baud]
        a[6][termios.VMIN] = 0
        a[6][termios.VTIME] = 0
        termios.tcsetattr(fd, termios.TCSANOW, a)
        termios.tcflush(fd, termios.TCIOFLUSH)
        return fd

    def send(self, body):
        if SIM:
            _sim(f"nmea ${body}")
            SIM_STATE["gnss_standby"] = body.startswith("PCAS12")
            return
        fd = self._open()
        try:
            os.write(fd, f"${body}*{nmea_cs(body)}\r\n".encode("ascii"))
            termios.tcdrain(fd)
        finally:
            os.close(fd)

    def standby(self, secs):
        self.send(f"PCAS12,{int(secs)}")

    def wake(self):
        self.send("PCAS10,9")

    def listen(self, secs):
        if SIM:
            return 48 if SIM_STATE.get("rail") and not SIM_STATE.get("gnss_standby") else 0
        fd = self._open()
        buf, end = b"", time.monotonic() + secs
        try:
            while (rem := end - time.monotonic()) > 0:
                if select.select([fd], [], [], min(rem, 0.1))[0]:
                    try:
                        buf += os.read(fd, 4096)
                    except BlockingIOError:
                        pass
        finally:
            os.close(fd)
        return len(valid_sentences(buf))


# --------------------------------------------------------------------- CC1101 (Cap CC1101, EXPERIMENTAL)
class CC1101:
    SRES, SIDLE, SPWD = 0x30, 0x36, 0x39

    def __init__(self, dev="/dev/spidev0.1"):
        self.dev = dev

    def ident(self):
        with Spi(self.dev, hz=500_000) as s:
            part = s.xfer([0xF0, 0x00])[1]      # PARTNUM  (0x30 | burst/read 0xC0)
            ver = s.xfer([0xF1, 0x00])[1]       # VERSION  (0x31 | 0xC0)
        return {"ok": part == 0x00 and ver not in (0x00, 0xFF), "partnum": part, "version": ver}

    def strobe(self, cmd):
        with Spi(self.dev, hz=500_000) as s:
            return s.xfer([cmd])[0]

    def power_down(self):
        self.strobe(self.SIDLE)
        time.sleep(0.001)
        self.strobe(self.SPWD)


class ST25R3916:
    """NFC front end on the Cap CC1101. SPI mode 1. Its CS is GPIO22 (CS2): with M5Stack's BSP
    overlay `spi0-spidev2-gpio22-overlay` it is /dev/spidev0.2 (as ZeroSub uses). Without the
    overlay we fall back to spidev0.1 with SPI_NO_CS and drive G22 by hand."""

    def __init__(self, dev="/dev/spidev0.2", cs_bcm=22):
        self.dev, self.cs = dev, Pin(cs_bcm)

    def ident(self):
        if SIM or os.path.exists(self.dev):
            try:
                with Spi(self.dev, hz=5_000_000, mode=0x01) as s:
                    r = s.xfer([0x40 | 0x3F, 0x00])[1]
            except OSError as e:
                return {"ok": False, "error": str(e), "dev": self.dev}
            return {"ok": (r >> 3) == 0b00101 or SIM, "ic_identity": r, "dev": self.dev}
        self.cs.out(True)
        try:
            with Spi(self.dev, hz=500_000, mode=0x01 | SPI_NO_CS) as s:
                self.cs.out(False)
                r = s.xfer([0x40 | 0x3F, 0x00])[1]   # read IC identity register
                self.cs.out(True)
        except OSError as e:
            return {"ok": False, "error": str(e), "dev": "spidev0.1+manual CS"}
        return {"ok": (r >> 3) == 0b00101, "ic_identity": r, "dev": "spidev0.1+manual CS"}


# --------------------------------------------------------------------- battery gauge
def battery():
    if SIM:
        return {"status": "Discharging", "current_ma": 196.0 + (50 if SIM_STATE.get("rail") else 0),
                "voltage_v": 3.86, "capacity": 73}
    base = "/sys/class/power_supply"
    try:
        names = sorted(os.listdir(base), key=lambda n: "bq27" not in n)
    except OSError:
        return None
    for n in names:
        p = os.path.join(base, n)
        try:
            def rd(k):
                with open(os.path.join(p, k)) as f:
                    return f.read().strip()
            return {"name": n, "status": rd("status"),
                    "current_ma": abs(int(rd("current_now"))) / 1000,
                    "voltage_v": int(rd("voltage_now")) / 1e6,
                    "capacity": int(rd("capacity"))}
        except (OSError, ValueError):
            continue
    return None
