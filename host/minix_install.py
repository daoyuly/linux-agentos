#!/usr/bin/env python3
"""Install one regular file into a Linux 0.11 Minix disk image.

The image used by this tree has a partition starting at byte 512.
Only direct zones are written, so the file must fit in 7 KiB.
"""

import struct
import sys

FS_BASE = 512
BLOCK = 1024


def bit_test(buf, bit):
    return (buf[bit // 8] >> (bit % 8)) & 1


def bit_set(buf, bit):
    buf[bit // 8] |= 1 << (bit % 8)


class Image:
    def __init__(self, path):
        with open(path, "rb") as fh:
            self.data = bytearray(fh.read())
        self.path = path
        sb = FS_BASE + BLOCK
        (
            self.ninodes,
            self.nzones,
            self.imap_blocks,
            self.zmap_blocks,
            self.first_data,
            self.log_zone,
        ) = struct.unpack_from("<HHHHHH", self.data, sb)
        magic = struct.unpack_from("<H", self.data, sb + 16)[0]
        if magic != 0x137F:
            raise SystemExit("not a Minix v1 superblock at offset %s" % sb)
        if self.log_zone != 0:
            raise SystemExit("zone size is not 1024")
        self.imap_off = FS_BASE + 2 * BLOCK
        self.zmap_off = self.imap_off + self.imap_blocks * BLOCK
        self.inode_off = self.zmap_off + self.zmap_blocks * BLOCK

    def save(self):
        with open(self.path, "wb") as fh:
            fh.write(self.data)

    def inode(self, number):
        off = self.inode_off + (number - 1) * 32
        mode, uid, size, mtime, gid, nlinks = struct.unpack_from("<HHIIBB", self.data, off)
        zones = list(struct.unpack_from("<9H", self.data, off + 14))
        return {
            "off": off,
            "mode": mode,
            "uid": uid,
            "size": size,
            "mtime": mtime,
            "gid": gid,
            "nlinks": nlinks,
            "zones": zones,
        }

    def write_inode(self, number, info):
        raw = struct.pack(
            "<HHIIBB",
            info["mode"],
            info["uid"],
            info["size"],
            info["mtime"],
            info["gid"],
            info["nlinks"],
        )
        raw += struct.pack("<9H", *info["zones"])
        self.data[info["off"] : info["off"] + 32] = raw

    def read_file(self, number):
        info = self.inode(number)
        out = bytearray()
        for zone in info["zones"][:7]:
            if not zone:
                break
            start = FS_BASE + zone * BLOCK
            out += self.data[start : start + BLOCK]
            if len(out) >= info["size"]:
                break
        return bytes(out[: info["size"]])

    def dir_entries(self, number):
        raw = self.read_file(number)
        entries = []
        for i in range(0, len(raw), 16):
            ino = struct.unpack_from("<H", raw, i)[0]
            name = raw[i + 2 : i + 16].split(b"\0", 1)[0]
            entries.append((ino, name))
        return entries

    def lookup(self, parent, name):
        want = name.encode()
        for ino, ent in self.dir_entries(parent):
            if ino and ent == want:
                return ino
        return 0

    def alloc_bit(self, off, blocks, limit):
        buf = self.data[off : off + blocks * BLOCK]
        for bit in range(limit):
            if not bit_test(buf, bit):
                bit_set(buf, bit)
                self.data[off : off + blocks * BLOCK] = buf
                return bit
        raise SystemExit("bitmap is full")

    def alloc_inode(self):
        bit = self.alloc_bit(self.imap_off, self.imap_blocks, self.ninodes)
        if bit == 0:
            raise SystemExit("inode 0 was free")
        return bit

    def alloc_zone(self):
        bit = self.alloc_bit(self.zmap_off, self.zmap_blocks, self.nzones)
        zone = bit + self.first_data - 1
        if zone >= self.nzones:
            raise SystemExit("zone out of range")
        start = FS_BASE + zone * BLOCK
        self.data[start : start + BLOCK] = b"\0" * BLOCK
        return zone


def install(image_path, dir_inode, name, payload):
    if len(name) > 14:
        raise SystemExit("name longer than 14 bytes")
    if len(payload) > 7 * BLOCK:
        raise SystemExit("file needs an indirect zone")
    image = Image(image_path)
    if image.lookup(dir_inode, name):
        raise SystemExit("%s already exists" % name)
    parent = image.inode(dir_inode)
    if parent["size"] + 16 > BLOCK:
        raise SystemExit("directory needs another zone")
    zones_needed = (len(payload) + BLOCK - 1) // BLOCK
    zones = [image.alloc_zone() for _ in range(zones_needed)]
    for index, zone in enumerate(zones):
        chunk = payload[index * BLOCK : (index + 1) * BLOCK]
        start = FS_BASE + zone * BLOCK
        image.data[start : start + len(chunk)] = chunk
    ino = image.alloc_inode()
    info = image.inode(ino)
    info["mode"] = 0o100755
    info["uid"] = 0
    info["gid"] = 0
    info["size"] = len(payload)
    info["mtime"] = parent["mtime"]
    info["nlinks"] = 1
    info["zones"] = zones + [0] * (9 - len(zones))
    image.write_inode(ino, info)
    ent_off = FS_BASE + parent["zones"][0] * BLOCK + parent["size"]
    image.data[ent_off : ent_off + 16] = struct.pack("<H14s", ino, name.encode())
    parent["size"] += 16
    image.write_inode(dir_inode, parent)
    image.save()
    return ino


def overwrite_file(image_path, parent, name, payload):
    image = Image(image_path)
    ino = image.lookup(parent, name)
    if not ino:
        raise SystemExit("missing %s" % name)
    info = image.inode(ino)
    zones = [zone for zone in info["zones"][:7] if zone]
    need = max(1, (len(payload) + BLOCK - 1) // BLOCK)
    if need > len(zones):
        raise SystemExit("%s needs another zone" % name)
    for index, zone in enumerate(zones):
        chunk = payload[index * BLOCK : (index + 1) * BLOCK]
        start = FS_BASE + zone * BLOCK
        image.data[start : start + BLOCK] = b"\0" * BLOCK
        image.data[start : start + len(chunk)] = chunk
    info["size"] = len(payload)
    image.write_inode(ino, info)
    image.save()


def patch_profile(image_path):
    image = Image(image_path)
    ino = image.lookup(4, "profile")
    if not ino:
        raise SystemExit("missing /etc/profile")
    text = image.read_file(ino)
    if b"PATH=" in text:
        return
    old = b"export TERM PS1 PS2\n"
    new = b"PATH=/bin\nexport PATH TERM PS1 PS2\n"
    if old not in text:
        raise SystemExit("/etc/profile has no export line")
    overwrite_file(image_path, 4, "profile", text.replace(old, new, 1))


def main():
    if len(sys.argv) == 3 and sys.argv[1] == "--profile":
        patch_profile(sys.argv[2])
        return
    if len(sys.argv) != 4:
        raise SystemExit("usage: minix_install.py IMAGE /bin/NAME FILE")
    image_path, path, src = sys.argv[1:]
    if not path.startswith("/bin/"):
        raise SystemExit("only /bin/FILE is supported")
    name = path[len("/bin/") :]
    with open(src, "rb") as fh:
        payload = fh.read()
    ino = install(image_path, 2, name, payload)
    check = Image(image_path)
    found = check.lookup(2, name)
    if found != ino or check.read_file(found) != payload:
        raise SystemExit("installed file does not read back")
    print("installed %s inode %s bytes %s" % (path, ino, len(payload)))


if __name__ == "__main__":
    main()
