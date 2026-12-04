#!/usr/bin/env python3
"""Build /bin/agentos.

The program prints a prompt and blocks in sys_agent_ask. The host owns
the keyboard for that turn, so the question can be UTF-8. A negative
return leaves the program and restores the shell. The reply buffer is
virtual address 1024 and holds 2048 bytes.
"""

import struct
import sys

from gen_agentd import Asm


OUT_ADDR = 1024
OUT_LEN = 2048


def machine_code():
    a = Asm()
    a.emit(0xB8)
    a.u32(4)  # write banner
    a.emit(0xBB)
    a.u32(1)
    a.emit(0xB9)
    a.u32(0)
    banner_at = len(a.buf) - 4
    a.emit(0xBA)
    a.u32(0)
    banner_len_at = len(a.buf) - 4
    a.emit(0xCD, 0x80)
    a.label("prompt")
    a.emit(0xB8)
    a.u32(4)  # write prompt
    a.emit(0xBB)
    a.u32(1)
    a.emit(0xB9)
    a.u32(0)
    prompt_at = len(a.buf) - 4
    a.emit(0xBA)
    a.u32(0)
    prompt_len_at = len(a.buf) - 4
    a.emit(0xCD, 0x80)
    a.emit(0xB8)
    a.u32(76)  # sys_agent_ask
    a.emit(0x31, 0xDB)  # ebx = NULL, the host reads the question
    a.emit(0xB9)
    a.u32(OUT_ADDR)
    a.emit(0xBA)
    a.u32(OUT_LEN)
    a.emit(0xCD, 0x80)
    a.emit(0x83, 0xF8, 0x00)  # cmp eax, 0
    a.emit(0x7C)
    a.rel8("leave")
    a.emit(0x74)
    a.rel8("prompt")
    a.emit(0x89, 0xC2)  # edx = length
    a.emit(0xB8)
    a.u32(4)
    a.emit(0xBB)
    a.u32(1)
    a.emit(0xB9)
    a.u32(OUT_ADDR)
    a.emit(0xCD, 0x80)
    a.emit(0xB8)
    a.u32(4)
    a.emit(0xBB)
    a.u32(1)
    a.emit(0xB9)
    a.u32(0)
    nl_at = len(a.buf) - 4
    a.emit(0xBA)
    a.u32(1)
    a.emit(0xCD, 0x80)
    a.emit(0xE9)
    a.rel32("prompt")
    a.label("leave")
    a.emit(0xB8)
    a.u32(1)  # exit
    a.emit(0x31, 0xDB)
    a.emit(0xCD, 0x80)
    a.label("banner")
    banner = b"agentos\n"
    a.emit(*banner)
    a.label("ask")
    prompt = b"agentos> "
    a.emit(*prompt)
    a.label("newline")
    a.emit(0x0A)
    a.buf[banner_at : banner_at + 4] = struct.pack("<I", a.labels["banner"])
    a.buf[banner_len_at : banner_len_at + 4] = struct.pack("<I", len(banner))
    a.buf[prompt_at : prompt_at + 4] = struct.pack("<I", a.labels["ask"])
    a.buf[prompt_len_at : prompt_len_at + 4] = struct.pack("<I", len(prompt))
    a.buf[nl_at : nl_at + 4] = struct.pack("<I", a.labels["newline"])
    return a.finish()


def build_aout():
    text = machine_code().ljust(1024, b"\x90")
    data = bytes(OUT_LEN)
    header = struct.pack("<IIIIIIII", 0o413, len(text), len(data), 0, 0, 0, 0, 0)
    blob = header + bytes(1024 - len(header)) + text + data
    if blob[1024] != 0xB8:
        raise SystemExit("text does not start at the ZMAGIC offset")
    return blob


def main():
    if len(sys.argv) != 2:
        raise SystemExit("usage: gen_agentos.py OUTPUT")
    with open(sys.argv[1], "wb") as fh:
        fh.write(build_aout())


if __name__ == "__main__":
    main()
