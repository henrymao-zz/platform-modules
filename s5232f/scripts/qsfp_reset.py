#!/usr/bin/python3
# Pulse ResetL on all QSFP modules of the S5232F system FPGA.
#
# QSFP modules are powered from the standby rail and keep their internal
# (CDR/control) state across a warm reboot. A freshly re-initialised host
# SerDes frequently fails to re-lock with the stale module state, which
# leaves the port at PCS local-fault with the link down (e.g. Ethernet124
# / ce31 on S5232F) until the next full power cycle. Pulsing ResetL (FPGA
# per-port control register bit 4, active low) re-initialises the modules.
#
# Called from s5232f_platform.sh at boot, BEFORE switchdevd starts (the
# platform-modules service is ordered Before=switchdevd.service): the
# pulse lands before any SerDes training, so no link exists yet that the
# reset could break, and the modules enter training in a clean state.
#
# Port control slots live at BAR0 offset 0x4000 + <port> * 16:
#   bit 4  = ResetL  (active low)
#   bit 6  = LPMode  (active high)
import mmap
import struct
import time

BASE_RES_PATH = "/sys/bus/pci/devices/0000:04:00.0/resource0"
PORT_START = 0
PORT_END = 31         # 32 QSFP ports: slots 0..31
CTRL_BASE = 0x4000
RETL_MASK = 1 << 4
PULSE_SECONDS = 3


def main():
    fd = open(BASE_RES_PATH, "r+b")
    mm = mmap.mmap(fd.fileno(), 0)
    try:
        # assert ResetL on all QSFP ports (bit 4 low), LPMode unchanged
        for port in range(PORT_START, PORT_END + 1):
            off = CTRL_BASE + port * 16
            mm.seek(off)
            val = struct.unpack("<I", mm.read(4))[0]
            mm.seek(off)
            mm.write(struct.pack("<I", val & ~RETL_MASK))
        time.sleep(PULSE_SECONDS)
        # release ResetL (bit 4 high), LPMode unchanged
        for port in range(PORT_START, PORT_END + 1):
            off = CTRL_BASE + port * 16
            mm.seek(off)
            val = struct.unpack("<I", mm.read(4))[0]
            mm.seek(off)
            mm.write(struct.pack("<I", val | RETL_MASK))
    finally:
        mm.close()
        fd.close()


if __name__ == "__main__":
    main()