"""PS2 memory card images: look inside, take saves out, put saves in.

Works on the files this program makes - memory card backups (saves\\*.bin) and
virtual memory cards (VMC\\*.bin) - which are plain 512-byte pages. Cards from
the PCSX2 emulator (.ps2, pages with 16 check bytes) can be read as well.

A save is one folder in the card's main folder. Saves travel between cards
either directly (copy_save) or as a .psu file, the usual PS2 save format.
"""
import struct
import time
import unicodedata

MAGIC = b"Sony PS2 Memory Card Format "
ENTRY = 512
DF_FILE, DF_DIR, DF_EXISTS = 0x0010, 0x0020, 0x8000
END = 0xFFFFFFFF
ALLOCATED = 0x80000000
FREE = 0x7FFFFFFF


class CardError(Exception):
    pass


def _name(raw):
    return raw.split(b"\0", 1)[0].decode("ascii", "replace")


def _stamp(when=None):
    t = time.localtime(when)
    return struct.pack("<BBBBBBH", 0, t.tm_sec, t.tm_min, t.tm_hour, t.tm_mday, t.tm_mon, t.tm_year)


def stamp_text(raw):
    _z, sec, minute, hour, day, month, year = struct.unpack("<BBBBBBH", raw)
    if not (1 <= month <= 12 and 1 <= day <= 31):
        return ""
    return f"{year:04d}-{month:02d}-{day:02d} {hour:02d}:{minute:02d}"


class Entry:
    """One 512-byte folder entry."""

    def __init__(self, raw):
        self.raw = bytes(raw)
        self.mode, _u, self.length = struct.unpack_from("<HHI", raw, 0)
        self.created = bytes(raw[8:16])
        self.cluster, self.dir_entry = struct.unpack_from("<II", raw, 16)
        self.modified = bytes(raw[24:32])
        self.attr = struct.unpack_from("<I", raw, 32)[0]
        self.name = _name(raw[0x40:0x60])

    @property
    def exists(self):
        return bool(self.mode & DF_EXISTS)

    @property
    def is_dir(self):
        return bool(self.mode & DF_DIR)

    def pack(self, **changes):
        raw = bytearray(self.raw)
        for key, value in changes.items():
            setattr(self, key, value)
        struct.pack_into("<HHI", raw, 0, self.mode, 0, self.length)
        raw[8:16] = self.created
        struct.pack_into("<II", raw, 16, self.cluster, self.dir_entry)
        raw[24:32] = self.modified
        name = self.name.encode("ascii", "replace")[:31]
        raw[0x40:0x60] = name + b"\0" * (32 - len(name))
        self.raw = bytes(raw)
        return self.raw


def new_entry(mode, length, name, created=None, modified=None, attr=0):
    raw = bytearray(ENTRY)
    struct.pack_into("<HHI", raw, 0, mode, 0, length)
    raw[8:16] = created or _stamp()
    raw[24:32] = modified or created or _stamp()
    struct.pack_into("<I", raw, 32, attr)
    data = name.encode("ascii", "replace")[:31]
    raw[0x40:0x40 + len(data)] = data
    return Entry(raw)


def save_title(icon_sys):
    """The save's own display name from its icon.sys, or ''."""
    if len(icon_sys) < 0xC0 + 68 or icon_sys[:4] != b"PS2D":
        return ""
    raw = icon_sys[0xC0:0xC0 + 68].split(b"\0", 1)[0]
    try:
        text = raw.decode("shift_jis", "replace")
    except LookupError:
        return ""
    text = unicodedata.normalize("NFKC", text).replace("\ufffd", "")
    return " ".join(text.split())


def product_code(folder):
    """Game ID inside a save folder name: 'BESLES-53506FIFA07' -> 'SLES_535.06', or ''."""
    part = folder[2:12]
    if len(part) == 10 and part[:4].isalpha() and part[4] in "-_" and part[5:].isdigit():
        return f"{part[:4].upper()}_{part[5:8]}.{part[8:]}"
    return ""


class Card:
    def __init__(self, data):
        data = bytes(data)
        if data[:28] != MAGIC:
            raise CardError("this is not a PS2 memory card (the card's signature is missing)")
        self.ecc = False
        page, per_cluster = struct.unpack_from("<HH", data, 40) if len(data) >= 52 else (0, 0)
        pages = struct.unpack_from("<I", data, 48)[0] * per_cluster if page == 512 else 0
        if page == 512 and len(data) % 528 == 0 and (
                (pages and len(data) == pages * 528)                # the card's own count of its pages
                or len(data) % (512 * 16) != 0):
            # emulator card: every 512-byte page is followed by 16 check bytes
            data = b"".join(data[i:i + 512] for i in range(0, len(data), 528))
            self.ecc = True
        self.data = bytearray(data)
        page, ppc, self.pages_per_block = struct.unpack_from("<HHH", data, 40)
        self.clusters, self.alloc_offset, self.alloc_end, self.rootdir = struct.unpack_from("<IIII", data, 48)
        self.ifc_list = struct.unpack_from("<32I", data, 80)
        if page != 512 or ppc not in (1, 2) or self.clusters * page * ppc > len(data):
            raise CardError("the memory card has an unexpected layout or size")
        self.cluster_size = page * ppc
        self.per_cluster = self.cluster_size // ENTRY          # folder entries in a cluster
        self.fat_per_cluster = self.cluster_size // 4
        if not 0 < self.alloc_end <= self.clusters or self.alloc_offset >= self.clusters:
            raise CardError("the memory card's layout numbers are out of range")
        root = self._entries_raw(self.rootdir, 1)
        if not root or not root[0].is_dir or root[0].name != ".":
            raise CardError("the memory card's main folder is damaged")

    @classmethod
    def load(cls, path):
        with open(path, "rb") as f:
            return cls(f.read())

    # ---- clusters and the allocation table ----
    def _cluster(self, n):
        if not 0 <= n < self.clusters:
            raise CardError("the memory card points outside itself (damaged card)")
        at = n * self.cluster_size
        return at

    def _read(self, rel):
        at = self._cluster(self.alloc_offset + rel)
        return bytes(self.data[at:at + self.cluster_size])

    def _write(self, rel, data):
        at = self._cluster(self.alloc_offset + rel)
        data = bytes(data) + b"\xff" * (self.cluster_size - len(data))
        self.data[at:at + self.cluster_size] = data[:self.cluster_size]

    def _fat_at(self, rel):
        if not 0 <= rel < self.alloc_end:
            raise CardError("the memory card's file chain is damaged")
        block = rel // self.fat_per_cluster
        ifc = self.ifc_list[block // self.fat_per_cluster]
        if ifc == END:
            raise CardError("the memory card's allocation table is damaged")
        at = self._cluster(ifc) + (block % self.fat_per_cluster) * 4
        fat_cluster = struct.unpack_from("<I", self.data, at)[0]
        return self._cluster(fat_cluster) + (rel % self.fat_per_cluster) * 4

    def _fat(self, rel):
        return struct.unpack_from("<I", self.data, self._fat_at(rel))[0]

    def _set_fat(self, rel, value):
        struct.pack_into("<I", self.data, self._fat_at(rel), value)

    def _chain(self, first):
        out, seen = [], set()
        n = first
        while n != END:
            if n in seen or len(out) > self.clusters:
                raise CardError("the memory card's file chain loops (damaged card)")
            seen.add(n)
            out.append(n)
            value = self._fat(n)
            if value == END:
                break
            if not value & ALLOCATED:
                raise CardError("the memory card's file chain is broken (damaged card)")
            n = value & 0x7FFFFFFF
        return out

    def free_clusters(self):
        return [n for n in range(self.alloc_end) if not self._fat(n) & ALLOCATED]

    def free_bytes(self):
        return len(self.free_clusters()) * self.cluster_size

    def _allocate(self, count, free):
        """Take 'count' clusters from the free list and chain them. Returns the list."""
        if count > len(free):
            raise CardError("there is not enough free space on that memory card")
        taken = [free.pop(0) for _ in range(count)]
        for i, n in enumerate(taken):
            self._set_fat(n, (taken[i + 1] | ALLOCATED) if i + 1 < len(taken) else END)
        return taken

    def _release(self, first):
        if first == END:
            return
        for n in self._chain(first):
            self._set_fat(n, FREE)

    # ---- folders and files ----
    def _entries_raw(self, first, count):
        chain = self._chain(first)
        out = []
        for i in range(count):
            c, slot = divmod(i, self.per_cluster)
            if c >= len(chain):
                break
            out.append(Entry(self._read(chain[c])[slot * ENTRY:(slot + 1) * ENTRY]))
        return out

    def _put_entry(self, first, index, entry):
        chain = self._chain(first)
        c, slot = divmod(index, self.per_cluster)
        block = bytearray(self._read(chain[c]))
        block[slot * ENTRY:(slot + 1) * ENTRY] = entry.raw
        self._write(chain[c], block)

    def _root(self):
        count = self._entries_raw(self.rootdir, 1)[0].length
        return self._entries_raw(self.rootdir, count)

    def _file(self, entry):
        if entry.length == 0 or entry.cluster == END:
            return b""
        chain = self._chain(entry.cluster)
        data = b"".join(self._read(n) for n in chain)
        if len(data) < entry.length:
            raise CardError(f"the file '{entry.name}' is cut short on the card (damaged card)")
        return data[:entry.length]

    def _save_dir(self, name):
        for index, e in enumerate(self._root()):
            if index >= 2 and e.exists and e.is_dir and e.name == name:
                return index, e
        raise CardError(f"there is no save called '{name}' on this card")

    def _files(self, entry):
        """Existing file entries of a save folder (without '.' and '..')."""
        return [e for i, e in enumerate(self._entries_raw(entry.cluster, entry.length))
                if i >= 2 and e.exists and not e.is_dir]

    def saves(self):
        """The saves on the card: list of dicts (name, title, game_id, size, files, modified)."""
        out = []
        for index, e in enumerate(self._root()):
            if index < 2 or not e.exists or not e.is_dir:
                continue
            try:
                files = self._files(e)
                icon = next((f for f in files if f.name.lower() == "icon.sys"), None)
                title = save_title(self._file(icon)) if icon else ""
                size = sum(-(-f.length // self.cluster_size) for f in files) * self.cluster_size
            except CardError:
                files, title, size = [], "(damaged)", 0
            out.append({"name": e.name, "title": title, "game_id": product_code(e.name),
                        "size": size, "files": len(files), "modified": stamp_text(e.modified)})
        out.sort(key=lambda s: (s["title"] or s["name"]).lower())
        return out

    def read_save(self, name):
        """(folder entry, [(file entry, bytes), ...]) for one save."""
        _index, e = self._save_dir(name)
        return e, [(f, self._file(f)) for f in self._files(e)]

    def export_psu(self, name):
        folder, files = self.read_save(name)
        out = bytearray()
        out += new_entry(folder.mode, len(files) + 2, folder.name, folder.created, folder.modified,
                         folder.attr).raw
        out += new_entry(folder.mode, 0, ".", folder.created, folder.modified).raw
        out += new_entry(folder.mode, 0, "..", folder.created, folder.modified).raw
        for f, data in files:
            out += new_entry(f.mode, len(data), f.name, f.created, f.modified, f.attr).raw
            out += data + b"\xff" * (-len(data) % 1024)
        return bytes(out)

    def has_save(self, name):
        try:
            self._save_dir(name)
            return True
        except CardError:
            return False

    def delete_save(self, name):
        index, e = self._save_dir(name)
        entries = self._entries_raw(e.cluster, e.length)
        for i, f in enumerate(entries):
            if i >= 2 and f.exists:
                if not f.is_dir:
                    self._release(f.cluster)
                f.pack(mode=f.mode & ~DF_EXISTS)
                self._put_entry(e.cluster, i, f)
        self._release(e.cluster)
        e.pack(mode=e.mode & ~DF_EXISTS)
        self._put_entry(self.rootdir, index, e)

    def add_save(self, folder, files, replace=False):
        """Put a save on the card. folder: Entry of the save folder; files: [(Entry, bytes)]."""
        if not folder.name or folder.name in (".", "..") or len(folder.name) > 31:
            raise CardError("that save has an unusable folder name")
        if self.has_save(folder.name):
            if not replace:
                raise CardError(f"a save called '{folder.name}' is already on that card")
            self.delete_save(folder.name)
        root = self._root()
        slot = next((i for i, e in enumerate(root) if i >= 2 and not e.exists), None)
        grow_root = slot is None and len(root) % self.per_cluster == 0
        sizes = [-(-len(data) // self.cluster_size) for _f, data in files]
        dir_clusters = -(-(len(files) + 2) // self.per_cluster)
        free = self.free_clusters()
        if dir_clusters + sum(sizes) + (1 if grow_root else 0) > len(free):
            raise CardError(
                f"not enough free space on that memory card: the save needs "
                f"{(dir_clusters + sum(sizes)) * self.cluster_size // 1024} KB and "
                f"{len(free) * self.cluster_size // 1024} KB is free")
        now = _stamp()
        if slot is None:
            slot = len(root)
            if grow_root:
                last = self._chain(self.rootdir)[-1]
                extra = self._allocate(1, free)[0]
                self._set_fat(last, extra | ALLOCATED)
                self._write(extra, b"\0" * self.cluster_size)
            dot = root[0]
            dot.pack(length=len(root) + 1, modified=now)
            self._put_entry(self.rootdir, 0, dot)
        chain = self._allocate(dir_clusters, free)
        for n in chain:
            self._write(n, b"\0" * self.cluster_size)
        top = new_entry(folder.mode | DF_EXISTS | DF_DIR, len(files) + 2, folder.name, folder.created,
                        folder.modified, folder.attr)
        top.pack(cluster=chain[0], dir_entry=0)
        self._put_entry(self.rootdir, slot, top)
        dot = new_entry(folder.mode | DF_EXISTS | DF_DIR, 0, ".", folder.created, folder.modified)
        dot.pack(cluster=self.rootdir, dir_entry=slot)
        self._put_entry(chain[0], 0, dot)
        self._put_entry(chain[0], 1, new_entry(folder.mode | DF_EXISTS | DF_DIR, 0, "..",
                                               folder.created, folder.modified))
        for i, ((f, data), need) in enumerate(zip(files, sizes)):
            where = self._allocate(need, free) if need else []
            for j, n in enumerate(where):
                self._write(n, data[j * self.cluster_size:(j + 1) * self.cluster_size])
            e = new_entry((f.mode | DF_EXISTS | DF_FILE) & ~DF_DIR, len(data), f.name, f.created,
                          f.modified, f.attr)
            e.pack(cluster=where[0] if where else END, dir_entry=0)
            self._put_entry(chain[0], i + 2, e)

    def import_psu(self, data, replace=False):
        folder, files = parse_psu(data)
        self.add_save(folder, files, replace)
        return folder.name

    def image(self):
        """The card as bytes, in the layout it was loaded from."""
        if self.ecc:
            raise CardError("emulator cards (.ps2) can be read here but not changed")
        return bytes(self.data)

    def save(self, path):
        data = self.image()
        with open(path, "wb") as f:
            f.write(data)

    def summary(self):
        saves = self.saves()
        return (f"{len(self.data) // (1024 * 1024)} MB card, {len(saves)} save(s), "
                f"{self.free_bytes() // 1024} KB free")


def parse_psu(data):
    """A .psu save file -> (folder Entry, [(file Entry, bytes), ...])."""
    if len(data) < 3 * ENTRY:
        raise CardError("that file is too short to be a PS2 save (.psu)")
    folder = Entry(data[:ENTRY])
    if not folder.is_dir or not folder.name or not 2 <= folder.length <= 2000:
        raise CardError("that file is not a PS2 save in .psu format")
    pos, files = ENTRY, []
    for _ in range(folder.length):
        if pos + ENTRY > len(data):
            raise CardError("the .psu save file is cut short")
        e = Entry(data[pos:pos + ENTRY])
        pos += ENTRY
        if e.is_dir:
            continue                                       # the '.' and '..' entries
        if pos + e.length > len(data):
            raise CardError("the .psu save file is cut short")
        files.append((e, bytes(data[pos:pos + e.length])))
        pos += e.length + (-e.length % 1024)
    return folder, files


def copy_save(src, name, dest, replace=False):
    """Copy one save from Card src to Card dest (in memory; call dest.save() after)."""
    folder, files = src.read_save(name)
    dest.add_save(folder, files, replace)
