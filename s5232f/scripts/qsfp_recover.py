#!/usr/bin/python3
# S5232F QSFP link recovery, runs after switchdevd (SDK) is up.
#
# QSFP modules are powered from the standby rail and keep their internal
# CDR state across a warm reboot. The freshly booted SerDes can fail to
# lock against the stale module state and then never recovers by itself:
# the port stays at PCS local-fault (link down, e.g. Ethernet124/ce31)
# until the next power cycle, even though the module answers I2C and the
# optics have light both ways.
#
# Recovery: once the SAI/SDK has brought its ports up, repeatedly pulse
# ResetL on the QSFP modules and bounce every front-panel port that is
# still NO-CARRIER. The port bounce must go through the Broadcom diag
# shell (bcm port enable off/on), which re-runs the SDK portmod/SerDes
# state machine; an ip link admin bounce does NOT re-train the SerDes
# and does not recover the link. The module/SerDes re-lock is not
# deterministic, so retry until every port is up.
#
# FPGA port register slots live at BAR0 0x4000 + <port> * 16:
#   bit 4  = ResetL  (active low)
#   bit 6  = LPMode  (active high)
import mmap
import socket
import struct
import subprocess
import time

BASE_RES = "/sys/bus/pci/devices/0000:04:00.0/resource0"
PORT_CONFIG = "/usr/share/sonic/hwsku/port_config.ini"
DIAG_SOCKET = "/var/run/switchdevd/diag.socket"

CTRL_BASE = 0x4000
RETL_MASK = 1 << 4
MODPRS_MASK = 1 << 4       # ModPrsL in the status slot, active low
QSFP_PORTS = 32          # slots 0..31

PULSE_SECONDS = 3
SETTLE_SECONDS = 20
SETTLE_WAIT_PORT_S = 25
MAX_ATTEMPTS = 10


def read_port_config():
    """Return [(eth_name, 1-based port index)] from port_config.ini."""
    out = []
    try:
        for line in open(PORT_CONFIG):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            tokens = line.split()
            # name lanes alias index [speed]
            if len(tokens) >= 4 and tokens[0].startswith("Ethernet"):
                try:
                    out.append((tokens[0], int(tokens[3])))
                except ValueError:
                    pass
    except OSError:
        pass
    return out


def carrier_up(name):
    try:
        return open("/sys/class/net/%s/carrier" % name).read().strip() == "1"
    except OSError:
        return False


def module_present(slot):
    """Read ModPrsL from the FPGA status slot of the given 0-based QSFP
    slot. Bit 4 is active low: clear = module present. Ports without a
    module can never come up and must not be pulsed or bounced."""
    fd = open(BASE_RES, "r+b")
    mm = mmap.mmap(fd.fileno(), 0)
    try:
        off = CTRL_BASE + slot * 16 + 4
        mm.seek(off)
        val = struct.unpack("<I", mm.read(4))[0]
        return (val & MODPRS_MASK) == 0
    except Exception:
        # unreadable status: assume present so a real module is not
        # starved of recovery attempts
        return True
    finally:
        mm.close()
        fd.close()


def pulse_modules(slots):
    """Assert ResetL on the given QSFP slots (bit 4, active low) for
    PULSE_SECONDS, then release. Only pulse slots of ports that are
    currently down: resetting a working module would drop a healthy
    link and force it through the same non-deterministic re-lock."""
    fd = open(BASE_RES, "r+b")
    mm = mmap.mmap(fd.fileno(), 0)
    try:
        for i in slots:
            off = CTRL_BASE + i * 16
            mm.seek(off)
            val = struct.unpack("<I", mm.read(4))[0]
            mm.seek(off)
            mm.write(struct.pack("<I", val & ~RETL_MASK))
        time.sleep(PULSE_SECONDS)
        for i in slots:
            off = CTRL_BASE + i * 16
            mm.seek(off)
            val = struct.unpack("<I", mm.read(4))[0]
            mm.seek(off)
            mm.write(struct.pack("<I", val | RETL_MASK))
    finally:
        mm.close()
        fd.close()


def diag_command(cmd):
    """Send one line to the Broadcom SAI diag shell socket."""
    try:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(30)
        s.connect(DIAG_SOCKET)
        try:
            s.sendall((cmd + "\n").encode())
            s.shutdown(socket.SHUT_WR)
            while True:
                try:
                    if not s.recv(4096):
                        break
                except socket.timeout:
                    break
        finally:
            s.close()
    except OSError:
        pass


def wait_for_switchdevd():
    for _ in range(60):
        if subprocess.run(
                ["systemctl", "is-active", "--quiet", "switchdevd"]).returncode == 0:
            return
        time.sleep(2)


def wait_for_port_creation():
    """Wait until the daemon log 'port fec set' count (one per created
    port) stops growing; the netdevs exist since linux-bcm-knet load, so
    netdev presence is NOT a usable signal."""
    prev, stable = -1, 0
    for _ in range(90):
        out = subprocess.run(
            ["journalctl", "-u", "switchdevd", "--no-pager"],
            capture_output=True, text=True).stdout
        n = out.count("port fec set")
        if n < 30:
            stable = 0
        elif n == prev:
            stable += 1
            if stable >= 5:
                break
        else:
            stable = 0
        prev = n
        time.sleep(2)
    time.sleep(SETTLE_SECONDS)


def main():
    wait_for_switchdevd()
    wait_for_port_creation()

    ports = read_port_config()
    for attempt in range(1, MAX_ATTEMPTS + 1):
        # only act on ports that have a module installed: empty cages are
        # always NO-CARRIER and would otherwise be pulsed and bounced on
        # every attempt of every boot for nothing
        down = [(name, idx) for name, idx in ports
                if not carrier_up(name) and module_present(idx - 1)]
        if not down:
            return
        print("attempt %d: %d port(s) down with module present"
              % (attempt, len(down)), flush=True)

        # pulse only the modules of ports that are down, then bounce those
        # ports through the diag shell (bcm port enable off/on re-runs the
        # SDK portmod/SerDes state machine)
        pulse_modules([idx - 1 for name, idx in down])
        time.sleep(5)

        for name, idx in down:
            ce = "ce%d" % (idx - 1)
            diag_command("port %s en=0" % ce)
            time.sleep(1)
            diag_command("port %s en=1" % ce)
        time.sleep(SETTLE_WAIT_PORT_S)


if __name__ == "__main__":
    main()