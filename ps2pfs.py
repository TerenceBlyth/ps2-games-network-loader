"""Look inside the PS2 hard drive: its partitions, and the folders and files in the
ones that hold files (PFS, Sony's file system - used by +OPL, __common, __system...).

READ ONLY. Nothing in this module writes to the drive.

Everything talks to a "device" object with  read(offset, length)  and  size
(see hdlbridge.NBDBackend/FileBackend), and takes partitions from ps2hdd.read_chain.

How PFS is laid out (all numbers little-endian):
  * the partition is cut into "zones" of zone_size bytes; a place on the drive is
    (sub-partition, zone number, number of zones) - 8 bytes: <I B B H>
  * the superblock is 4 MB into the main partition and names the root folder
  * every file and folder has a 1024-byte "inode" (magic SEGD): a 40-byte header,
    114 places, then mode / times / size. Place 0 is the inode itself, the rest is data
  * a file in more pieces than that carries on in "SEGI" blocks: the same 40-byte
    header, then 123 places, of which place 0 is again the block itself
  * a folder is a file of 512-byte blocks of entries: <I inode, B sub, B name length,
    H record length (low 12 bits) + type (high 4 bits)>, then the name
"""

import os
import re
import struct

import ps2hdd

SECTOR = 512
SUPER_AT = 0x400000                   # superblock: sector 8192 of the main partition
SUPER_MAGIC = 0x50465300              # "PFS"
SEGD, SEGI = 0x53454744, 0x53454749   # inode / continuation block
BLOCK = 1024                          # size of an inode or continuation block
DIRECT, INDIRECT = 114, 123           # places in an inode / in a continuation block
PLACES_AT = 40                        # where the places start in both kinds of block
NEXT_AT = 16                          # the place of the next continuation block
IFMT, IFDIR, IFREG, IFLNK = 0xF000, 0x1000, 0x2000, 0x4000
DENTRY_BLOCK = 512
CHUNK = 64 * 1024
MAX_DIR_BYTES = 32 << 20              # a folder listing bigger than this is damage, not a folder
MAX_DEPTH = 64
TEXT_MAX = 1 << 20                    # the biggest file offered for reading as text
VIEW_MAX = 4 << 20                    # the biggest file read just to be looked at (pictures, raw view)
RAW_SHOWN = 64 * 1024                 # how much of a non-text file the raw view lists


class PfsError(Exception):
    pass


def partitions(dev, chain=None):
    """What is on the drive, in drive order: list of
    {name, kind ('files', 'game', 'system', 'free' or 'other'), title, size, part}."""
    out = []
    for p in chain or ps2hdd.read_chain(dev):
        if p["flags"] & ps2hdd.FLAG_SUB:
            continue                                    # counted with its main partition
        size = (p["length"] + sum(length for _s, length in p["subs"])) * SECTOR
        kind, title = "other", ""
        if p["type"] == ps2hdd.TYPE_PFS:
            kind = "files"
        elif p["type"] == ps2hdd.TYPE_HDL:
            kind = "game"
            info = ps2hdd.hdl_game_info(dev, p)
            title = f"{info[1]}  ({info[0]})" if info else ""
        elif p["type"] == ps2hdd.TYPE_MBR:
            kind = "system"
        elif p["type"] == 0:
            kind = "free"
        out.append({"name": p["id"], "kind": kind, "title": title, "size": size, "part": p})
    return out


def _place(raw, offset):
    number, sub, _pad, count = struct.unpack_from("<IBBH", raw, offset)
    return sub, number, count


def _name(raw):
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("latin-1")


class Pfs:
    """The files in one partition. part: a main partition from ps2hdd.read_chain."""

    def __init__(self, dev, part):
        self.dev = dev
        self.name = part["id"]
        self.subs = [(part["start"] * SECTOR, part["length"] * SECTOR)] + \
                    [(start * SECTOR, length * SECTOR) for start, length in part["subs"]]
        if self.subs[0][1] < SUPER_AT + BLOCK:
            raise PfsError(f"'{part['id']}' is too small to hold files")
        raw = dev.read(self.subs[0][0] + SUPER_AT, BLOCK)
        magic, _version, _modver, _fsck, zone, _nsub = struct.unpack_from("<6I", raw)
        if magic != SUPER_MAGIC:
            raise PfsError(f"'{part['id']}' has not been formatted to hold files (it is empty)")
        if zone < 2048 or zone > 131072 or zone & (zone - 1):
            raise PfsError(f"'{part['id']}' is damaged (impossible zone size {zone})")
        self.zone = zone
        self.root = _place(raw, 32)[:2]                 # after the journal's place at 24

    # ---- raw access ----
    def _at(self, sub, number, length):
        """Byte position on the drive of a zone, checked to lie inside the partition."""
        if sub >= len(self.subs):
            raise PfsError("damaged: points outside the partition")
        start, size = self.subs[sub]
        offset = number * self.zone
        if offset + length > size:
            raise PfsError("damaged: points past the end of the partition")
        return start + offset

    def _block(self, sub, number, magic):
        raw = self.dev.read(self._at(sub, number, BLOCK), BLOCK)
        if struct.unpack_from("<I", raw, 4)[0] != magic:
            raise PfsError("damaged: a file's record is not where the folder says it is")
        return raw

    def inode(self, at=None):
        """at: (sub, zone number) from an entry; None is the top folder."""
        sub, number = at or self.root
        raw = self._block(sub, number, SEGD)
        mode = struct.unpack_from("<H", raw, 952)[0]
        _unused, sec, minute, hour, day, month, year = struct.unpack_from("<6BH", raw, 976)
        size = struct.unpack_from("<Q", raw, 984)[0]
        places = struct.unpack_from("<I", raw, 996)[0]
        if places > 1 << 22:
            raise PfsError("damaged: a file claims an impossible number of pieces")
        when = f"{year:04}-{month:02}-{day:02} {hour:02}:{minute:02}" if 1970 <= year < 2200 else ""
        return {"raw": raw, "mode": mode, "size": size, "places": places, "when": when,
                "dir": mode & IFMT == IFDIR, "link": mode & IFMT == IFLNK}

    def extents(self, ino):
        """The pieces of a file's data, in order: (sub, zone number, zones)."""
        seg = ino["raw"]
        for g in range(ino["places"]):
            i = g if g < DIRECT else (g - DIRECT) % INDIRECT
            if g >= DIRECT and i == 0:                  # carries on in the next block
                sub, number, _count = _place(seg, NEXT_AT)
                seg = self._block(sub, number, SEGI)
            if i:                                       # place 0 is the block itself
                yield _place(seg, PLACES_AT + 8 * i)

    def read(self, ino, on_data, cancel=None):
        """Feed a file's contents to on_data(bytes), piece by piece."""
        left = ino["size"]
        for sub, number, count in self.extents(ino):
            if left <= 0:
                break
            span = min(left, count * self.zone)
            pos = self._at(sub, number, span)
            done = 0
            while done < span:
                if cancel is not None and cancel.is_set():
                    raise PfsError("cancelled")
                n = min(CHUNK, span - done)
                # whole sectors only: the PS2's NBD server stops answering if asked for
                # part of one. A piece of a file always starts on a sector and its zones
                # are whole sectors, so rounding up never reads past the piece.
                on_data(self.dev.read(pos + done, -(-n // SECTOR) * SECTOR)[:n])
                done += n
            left -= span
        if left > 0:
            raise PfsError("damaged: a file is shorter on the drive than its size says")

    # ---- folders ----
    def entries(self, at=None):
        """Names in a folder without looking at each file: (name, (sub, zone), type bits)."""
        if at is not None:
            return self._entries(at)
        # the top folder: some partitions (a game installed by the PS2's own software, for
        # one) keep their files scrambled, and then this is where it shows
        try:
            return self._entries(None)
        except PfsError as e:
            if str(e) == "cancelled":
                raise
            raise PfsError(f"'{self.name}' cannot be looked into: the game or PS2 program that made it "
                           "keeps its files in a locked form of its own") from e

    def _entries(self, at):
        ino = self.inode(at)
        if not ino["dir"]:
            raise PfsError("that is not a folder")
        if ino["size"] > MAX_DIR_BYTES:
            raise PfsError("damaged: a folder's list is impossibly long")
        buf = bytearray()
        self.read(ino, buf.extend)
        out = []
        if buf[4:6] != b"\x00\x01" or buf[8:9] != b".":
            raise PfsError("damaged: a folder's list does not start the way every folder's does")
        for base in range(0, len(buf) - DENTRY_BLOCK + 1, DENTRY_BLOCK):
            pos = base
            while pos + 8 <= base + DENTRY_BLOCK:
                number, sub, name_len, alen = struct.unpack_from("<IBBH", buf, pos)
                record = alen & 0x0FFF
                if record < 8:
                    break
                if name_len and number and pos + 8 + name_len <= base + DENTRY_BLOCK:
                    name = _name(bytes(buf[pos + 8:pos + 8 + name_len]))
                    if name not in (".", ".."):
                        out.append((name, (sub, number), alen & IFMT))
                pos += record
        return out

    def listdir(self, at=None, on_progress=None, cancel=None):
        """A folder's contents: list of {name, at, dir, link, size, when}, folders first."""
        found = self.entries(at)
        out = []
        for n, (name, where, _kind) in enumerate(found, 1):
            if cancel is not None and cancel.is_set():
                raise PfsError("cancelled")
            ino = self.inode(where)
            out.append({"name": name, "at": where, "dir": ino["dir"], "link": ino["link"],
                        "size": ino["size"], "when": ino["when"]})
            if on_progress:
                on_progress(n, len(found))
        out.sort(key=lambda e: (not e["dir"], e["name"].lower()))
        return out

    def find(self, path):
        """The place of a file or folder given as 'A/B/C' from the top folder; None if not there."""
        at = None
        for part in [p for p in path.replace("\\", "/").split("/") if p]:
            match = [where for name, where, _k in self.entries(at) if name.lower() == part.lower()]
            if not match:
                return None
            at = match[0]
        return at or self.root


# --------------------------------------------------------------------------
# the disc inside a game partition
# --------------------------------------------------------------------------
ISO_SECTOR = 2048
HDL_PARTS_AT = 0xF5                   # in the game header: the pieces of the game, 12 bytes each
HDL_COUNT_AT = 0xF0


class GameDisc:
    """The files on the disc stored in a game partition (as installed by hdl_dump / HDLoader).

    The game header (ps2hdd.HDL_INFO into the main partition) lists the pieces of the disc:
    <I where it belongs in the disc, in 512 KB steps>, <I where it is on the drive, in
    256-sector steps>, <I its length, in 256-byte steps>. The disc itself is an ordinary
    ISO9660 disc image. Same interface as Pfs; a place ("at") here is (disc sector, bytes)."""

    def __init__(self, dev, part):
        self.dev, self.name = dev, part["id"]
        head = dev.read(part["start"] * SECTOR + ps2hdd.HDL_INFO, 1024)
        count = head[HDL_COUNT_AT]
        if struct.unpack_from("<I", head)[0] != ps2hdd.HDL_MAGIC or not 1 <= count <= 65:
            raise PfsError(f"'{self.name}' has no game in it that can be read")
        self.pieces = []                                # (position in the disc, length, position on the drive)
        for i in range(count):
            step, start, length = struct.unpack_from("<3I", head, HDL_PARTS_AT + 12 * i)
            piece = (step * 0x80000, length * 256, (start << 8) * SECTOR)
            if piece[2] + piece[1] > dev.size:
                raise PfsError(f"'{self.name}' is damaged: it points past the end of the drive")
            self.pieces.append(piece)
        self.pieces.sort()
        volume = self._get(16 * ISO_SECTOR, ISO_SECTOR)
        if volume[:6] != b"\x01CD001":
            raise PfsError(f"the disc in '{self.name}' has no list of files that can be read")
        self.root = struct.unpack_from("<I", volume, 158)[0], struct.unpack_from("<I", volume, 166)[0]

    def _get(self, offset, length):
        """Bytes of the disc, gathered from the pieces it is stored in."""
        out = bytearray()
        for start, size, pos in self.pieces:
            lo, hi = max(offset, start), min(offset + length, start + size)
            if lo < hi:
                n = hi - lo
                out += self.dev.read(pos + (lo - start), -(-n // SECTOR) * SECTOR)[:n]   # whole sectors
        if len(out) != length:
            raise PfsError("damaged: the game's list of files points past the end of the game")
        return bytes(out)

    def inode(self, at=None):
        at = at or self.root
        return {"at": at, "size": at[1], "dir": False, "link": False}

    def read(self, ino, on_data, cancel=None):
        sector, size = ino["at"]
        done = 0
        while done < size:
            if cancel is not None and cancel.is_set():
                raise PfsError("cancelled")
            n = min(CHUNK, size - done)
            on_data(self._get(sector * ISO_SECTOR + done, n))
            done += n

    def listdir(self, at=None, on_progress=None, cancel=None):
        sector, size = at or self.root
        if size > MAX_DIR_BYTES:
            raise PfsError("damaged: a folder's list is impossibly long")
        raw = self._get(sector * ISO_SECTOR, -(-size // ISO_SECTOR) * ISO_SECTOR)
        out, pos = [], 0
        while pos < size:
            length = raw[pos]
            if length == 0:                             # the rest of this sector is unused
                pos = (pos // ISO_SECTOR + 1) * ISO_SECTOR
                continue
            if length < 34 or pos + length > len(raw):
                break
            where, nbytes = struct.unpack_from("<I", raw, pos + 2)[0], struct.unpack_from("<I", raw, pos + 10)[0]
            year, month, day, hour, minute = raw[pos + 18:pos + 23]
            flags, name_len = raw[pos + 25], raw[pos + 32]
            name = raw[pos + 33:pos + 33 + name_len]
            pos += length
            if name in (b"\x00", b"\x01"):              # the folder itself and the one above
                continue
            name = name.decode("latin-1").split(";")[0].rstrip(".") or "_"
            if out and out[-1]["more"] and out[-1]["name"] == name:
                # a file over 4 GB is listed in several parts, one after the other on the disc
                out[-1]["size"] += nbytes
                out[-1]["at"] = (out[-1]["at"][0], out[-1]["size"])
                out[-1]["more"] = bool(flags & 0x80)
                continue
            out.append({"name": name, "at": (where, nbytes), "dir": bool(flags & 2), "link": False,
                        "size": nbytes, "more": bool(flags & 0x80),
                        "when": f"{1900 + year:04}-{month:02}-{day:02} {hour:02}:{minute:02}" if month else ""})
        out.sort(key=lambda e: (not e["dir"], e["name"].lower()))
        return out


# --------------------------------------------------------------------------
# the files in a partition's header (what Sony's hard drive menu shows for it)
# --------------------------------------------------------------------------
HEADER_AT = 0x1000                    # "PS2ICON3D", then (offset from here, size) for each file
HEADER_NAMES = ("system.cnf", "icon.sys", "list.ico", "del.ico", "boot.kelf", "boot.kirx")
HEADER_FOLDER = "(PS2 menu files)"


def header_files(dev, part):
    """The files kept in a partition's header, as folder entries. [] if it has none."""
    raw = dev.read(part["start"] * SECTOR + HEADER_AT, SECTOR)
    if raw[:9] != b"PS2ICON3D":
        return []
    out = []
    for i, name in enumerate(HEADER_NAMES):
        offset, size = struct.unpack_from("<II", raw, 16 + 8 * i)
        if size and HEADER_AT + offset + size <= SUPER_AT:
            out.append({"name": name, "at": ("header file", offset, size), "dir": False, "link": False,
                        "size": size, "when": ""})
    return out


class Volume:
    """Everything that can be looked at in one partition: its files (Pfs), or the disc of a
    game (GameDisc), plus a folder HEADER_FOLDER with the files in its header.
    entry: one item from partitions(). Same interface as Pfs.

    problem: after listdir() of the top folder, why the partition's own files could not
    be listed (the header folder is still shown), or ""."""

    def __init__(self, dev, entry):
        self.dev, self.entry, self.part = dev, entry, entry["part"]
        self.header = header_files(dev, self.part)
        self.fs, self.problem = None, ""
        try:
            if entry["kind"] == "files":
                self.fs = Pfs(dev, self.part)
            elif entry["kind"] == "game":
                self.fs = GameDisc(dev, self.part)
            else:
                self.problem = f"'{entry['name']}' has nothing in it that can be opened"
        except PfsError as e:
            self.problem = str(e)

    def listdir(self, at=None, on_progress=None, cancel=None):
        if at is None:
            rows = []
            if self.fs is not None:
                try:
                    rows = self.fs.listdir(None, on_progress, cancel)
                except PfsError as e:
                    if str(e) == "cancelled":
                        raise
                    self.problem = str(e)
            if not self.header and self.problem:
                raise PfsError(self.problem)
            if self.header:
                rows.insert(0, {"name": HEADER_FOLDER, "at": ("header",), "dir": True, "link": False,
                                "size": 0, "when": ""})
            return rows
        if at == ("header",):
            return list(self.header)
        return self.fs.listdir(at, on_progress, cancel)

    def inode(self, at=None):
        if at and at[0] == "header file":
            return {"header": at, "size": at[2], "dir": False, "link": False}
        if at == ("header",):
            return {"size": 0, "dir": True, "link": False}
        return self.fs.inode(at)

    def read(self, ino, on_data, cancel=None):
        if "header" not in ino:
            return self.fs.read(ino, on_data, cancel)
        _kind, offset, size = ino["header"]
        start = self.part["start"] * SECTOR + HEADER_AT + offset
        lo = start // SECTOR * SECTOR                   # whole sectors only (see Pfs.read)
        hi = -(-(start + size) // SECTOR) * SECTOR
        data = bytearray()
        while lo + len(data) < hi:
            if cancel is not None and cancel.is_set():
                raise PfsError("cancelled")
            data += self.dev.read(lo + len(data), min(CHUNK, hi - lo - len(data)))
        on_data(bytes(data[start - lo:start - lo + size]))


# --------------------------------------------------------------------------
# copying out to the PC
# --------------------------------------------------------------------------
_BAD_CHARS = '<>:"/\\|?*'
_BAD_NAMES = {"CON", "PRN", "AUX", "NUL"} | {f"COM{i}" for i in range(1, 10)} | {f"LPT{i}" for i in range(1, 10)}


def safe_name(name):
    """A PS2 file name made safe to use as a Windows file name."""
    name = "".join("_" if c in _BAD_CHARS or ord(c) < 32 else c for c in name).rstrip(" .")
    if not name or name in (".", "..") or name.split(".")[0].upper() in _BAD_NAMES:
        name = "_" + name
    return name


def unique(path):
    """path, or 'path (2)', 'path (3)'... - whichever does not exist yet."""
    if not os.path.exists(path):
        return path
    stem, ext = os.path.splitext(path)
    n = 2
    while os.path.exists(f"{stem} ({n}){ext}"):
        n += 1
    return f"{stem} ({n}){ext}"


def plan_copy(pfs, items, dest, on_found=None, cancel=None):
    """Work out what a copy will do. items: [(name, at, is_dir)]; at None is the whole partition.
    Returns (steps, total bytes, links left out); a step is (None, folder) or (entry, file)."""
    steps, total, links = [], 0, 0

    def folder(at, target, depth):
        nonlocal total, links
        if depth > MAX_DEPTH:
            raise PfsError("damaged: folders inside folders without end")
        steps.append((None, target))
        used = set()
        for e in pfs.listdir(at, cancel=cancel):
            name = safe_name(e["name"])
            while name.lower() in used:                 # two PS2 names that Windows cannot tell apart
                name = "_" + name
            used.add(name.lower())
            if e["dir"]:
                folder(e["at"], os.path.join(target, name), depth + 1)
            elif e["link"]:
                links += 1
            else:
                steps.append((e, os.path.join(target, name)))
                total += e["size"]
                if on_found:
                    on_found(len(steps), total)

    for name, at, is_dir in items:
        target = unique(os.path.join(dest, safe_name(name)))
        if is_dir:
            folder(at, target, 0)
        else:
            ino = pfs.inode(at)
            if ino["link"]:
                links += 1
                continue
            steps.append(({"name": name, "at": at, "size": ino["size"]}, target))
            total += ino["size"]
    return steps, total, links


def run_copy(pfs, steps, total, on_progress=None, cancel=None):
    """Do the copy planned by plan_copy. Returns (files copied, bytes copied).
    A file is written under a temporary name and only given its real name when complete."""
    files, done = 0, 0
    for entry, target in steps:
        if entry is None:
            os.makedirs(target, exist_ok=True)
            continue
        os.makedirs(os.path.dirname(target), exist_ok=True)
        part = target + ".part"
        try:
            with open(part, "wb") as f:
                def put(data):
                    nonlocal done
                    f.write(data)
                    done += len(data)
                    if on_progress:
                        on_progress(files, done, total, entry["name"])
                pfs.read(pfs.inode(entry["at"]), put, cancel)
            os.replace(part, target)
        except BaseException:
            try:
                os.remove(part)
            except OSError:
                pass
            raise
        files += 1
    return files, done


# --------------------------------------------------------------------------
# text files
# --------------------------------------------------------------------------
def as_text(data):
    """(text, encoding, newline) if data is plain text, else None. The text uses "\n" for
    line ends when newline says what they really are; from_text() gives back exactly
    the same bytes for an unchanged text."""
    if len(data) > TEXT_MAX or any(b < 32 and b not in (9, 10, 12, 13) for b in data):
        return None
    try:
        text, encoding = data.decode("utf-8"), "utf-8"
    except UnicodeDecodeError:
        text, encoding = data.decode("latin-1"), "latin-1"
    newline = None                                      # None: leave the line ends as they are
    if "\r" not in text:
        newline = "\n"
    elif text.count("\r\n") == text.count("\n") == text.count("\r"):
        newline, text = "\r\n", text.replace("\r\n", "\n")
    return text, encoding, newline


def from_text(text, encoding, newline):
    """The bytes to store for a text. Raises UnicodeEncodeError for a character the file cannot hold."""
    if newline == "\r\n":
        text = text.replace("\n", "\r\n")
    return text.encode(encoding)


# --------------------------------------------------------------------------
# files that are not text
# --------------------------------------------------------------------------
def readable(data, shortest=4, most=400):
    """The runs of ordinary letters and digits inside a file that is not text
    (names, titles, paths...), in the order they come."""
    found = re.findall(rb"[\x20-\x7e]{%d,}" % shortest, data)
    return [run.decode("ascii").strip() for run in found[:most] if run.strip()], len(found) > most


def raw_dump(data, limit=RAW_SHOWN):
    """The classic byte listing: position, 16 bytes in hex, the same 16 as characters."""
    lines = []
    for pos in range(0, min(len(data), limit), 16):
        row = data[pos:pos + 16]
        lines.append(f"{pos:08X}  {' '.join(f'{b:02X}' for b in row):<47}  "
                     + "".join(chr(b) if 32 <= b < 127 else "." for b in row))
    return "\n".join(lines)
