#!/usr/bin/env python3
"""Build the Linux 0.11 a.out /bin/agentd.

The program calls sys_agent_wait. A result of 2 dumps a process table
through sys_agent_stat and sys_agent_ctl. A result of 1 forks a child
that busy-loops. A result of 3 runs a deferred memory, file or install
command through sys_agent_ctl. The snapshot buffer is virtual address 1024.
"""

import struct
import sys


class Asm:
    def __init__(self):
        self.buf = bytearray()
        self.labels = {}
        self.fixups = []
        self.fixups32 = []

    def label(self, name):
        self.labels[name] = len(self.buf)

    def emit(self, *raw):
        self.buf.extend(raw)

    def rel8(self, name):
        self.fixups.append((len(self.buf), name))
        self.buf.append(0)

    def u32(self, value):
        self.buf.extend(struct.pack("<I", value & 0xFFFFFFFF))

    def rel32(self, name):
        self.fixups32.append((len(self.buf), name))
        self.u32(0)

    def finish(self):
        for pos, name in self.fixups:
            rel = self.labels[name] - (pos + 1)
            if rel < -128 or rel > 127:
                raise SystemExit("relative jump to %s is %s" % (name, rel))
            self.buf[pos] = rel & 0xFF
        for pos, name in self.fixups32:
            rel = self.labels[name] - (pos + 4)
            self.buf[pos : pos + 4] = struct.pack("<i", rel)
        return bytes(self.buf)


def machine_code():
    a = Asm()
    a.label("emit_sys")
    a.emit(0xB8)
    a.u32(72)  # sys_agent_stat
    a.emit(0xBB)
    a.u32(1024)  # buffer
    a.emit(0xB9)
    a.u32(480)  # length
    a.emit(0xCD, 0x80)
    a.emit(0x89, 0xC2)  # edx = length
    a.emit(0xB8)
    a.u32(73)  # sys_agent_ctl
    a.emit(0xBB)
    a.u32(3)  # dump buffer to COM2
    a.emit(0xB9)
    a.u32(1024)
    a.emit(0xCD, 0x80)
    a.label("loop")
    a.emit(0xB8)
    a.u32(75)  # sys_agent_wait
    a.emit(0xCD, 0x80)
    a.emit(0x83, 0xF8, 3)  # cmp eax, 3
    a.emit(0x74)
    a.rel8("work")
    a.emit(0x83, 0xF8, 2)  # cmp eax, 2
    a.emit(0x74)
    a.rel8("emit_sys")
    a.emit(0x83, 0xF8, 1)  # cmp eax, 1
    a.emit(0x75)
    a.rel8("loop")
    a.emit(0xB8)
    a.u32(2)  # fork
    a.emit(0xCD, 0x80)
    a.emit(0x85, 0xC0)  # test eax, eax
    a.emit(0x75)
    a.rel8("loop")
    a.label("spin")
    a.emit(0xEB, 0xFE)  # jmp spin
    a.label("work")
    a.emit(0xB8)
    a.u32(73)  # sys_agent_ctl
    a.emit(0xBB)
    a.u32(4)  # run the deferred command
    a.emit(0xCD, 0x80)
    a.emit(0xEB)
    a.rel8("loop")
    return a.finish()


def build_aout():
    text = machine_code().ljust(1024, b"\x90")
    data = bytes(512)
    # ZMAGIC, text at file offset 1024, which is BLOCK_SIZE.
    header = struct.pack(
        "<IIIIIIII",
        0o413,
        len(text),
        len(data),
        0,
        0,
        0,
        0,
        0,
    )
    blob = header + bytes(1024 - len(header)) + text + data
    if blob[1024] != 0xB8:
        raise SystemExit("text does not start at the ZMAGIC offset")
    return blob


def main():
    if len(sys.argv) != 2:
        raise SystemExit("usage: gen_agentd.py OUTPUT")
    blob = build_aout()
    with open(sys.argv[1], "wb") as fh:
        fh.write(blob)


if __name__ == "__main__":
    main()
