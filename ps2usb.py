r"""Games on a USB stick or USB drive, for a PS2 with no network and no hard drive.

What Open PS2 Loader reads from a USB drive (checked in OPL's source at
v1.2.0 Beta rev 2271: README.md, src/supportbase.c, src/bdmsupport.c,
src/system.c, include/supportbase.h, modules/iopcore/common/cdvd_config.h)

    The same folders as the network library, at the top of the drive:
    DVD\ and CD\ hold whole games (.iso or .zso), ART\ CFG\ CHT\ VMC\ the extras.
    File systems: FAT32, and exFAT since rev 1880. Partition table: MBR or GPT.
    A game may be in up to 64 pieces on the drive (since rev 1893); older
    builds needed every game in ONE piece. More than 64 gives OPL's
    "Error, the game is fragmented."

    FAT32 cannot hold a file of 4 GB or more, so such a game is stored in the
    "USBExtreme" (ul) way: the .iso cut into 1 GB parts in the top folder,
        ul.<CRC>.<GAME ID>.<NN>      CRC = 8 hex digits worked out from the title
                                     NN  = 00, 01, 02 ... (two hex digits)
    plus one 64-byte record for the game in the file ul.cfg:
        bytes  0-31  title (padded with zeros, no ending zero needed)
        bytes 32-34  "ul."
        bytes 35-46  game ID, e.g. SLUS_203.12 (padded with zeros)
        byte  47     number of parts
        byte  48     0x12 for a CD, 0x14 for a DVD
        bytes 49-52  zero
        byte  53     0x08
        bytes 54-63  zero
    OPL only looks at ul.cfg, never at the part files on their own, so parts
    without a record are invisible to it, and a record without parts is a
    game that fails to start. That is why ul.cfg is always written last when
    adding and first when removing.

Nothing here formats or partitions a drive.
"""
import ctypes
import os
import re
import string
import struct

FAT_MAX = 2**32 - 1                    # the biggest file FAT32 can hold
UL_PART = 1 << 30                      # OPL works out where layer 2 starts from 1 GB parts
UL_NAME_MAX = 32
UL_RECORD = 64
UL_CFG = "ul.cfg"
MEDIA_BYTE = {"CD": 0x12, "DVD": 0x14}
MAX_PIECES = 64                        # BDM_MAX_FRAGS in OPL
SPARE = 8 << 20                        # room left alone on the drive
BLOCK = 1 << 20
GAME_EXT = (".iso", ".zso")
OPL_FS = ("FAT32", "EXFAT")
PART = ".part"                         # OPL ignores files with this ending

DRIVE_REMOVABLE, DRIVE_FIXED = 2, 3
BUS_NAMES = {4: "FireWire", 7: "USB", 12: "SD card", 13: "SD card"}
_ID_NAME_RE = re.compile(r"^([A-Z]{4}_\d{3}\.\d{2})\.(.+)\.(iso|zso)$", re.I)
_ID_RE = re.compile(r"^[A-Z]{4}_\d{3}\.\d{2}$")


class UsbError(Exception):
    pass


# --------------------------------------------------------------------------
# drives
# --------------------------------------------------------------------------
def _kernel32():
    return ctypes.WinDLL("kernel32", use_last_error=True)


def _volume_info(top):
    """(label, file system) of the volume whose top folder is e.g. 'E:\\', or None."""
    k = _kernel32()
    label = ctypes.create_unicode_buffer(261)
    fs = ctypes.create_unicode_buffer(261)
    ok = k.GetVolumeInformationW(ctypes.c_wchar_p(top), label, 261, None, None, None, fs, 261)
    return (label.value, fs.value) if ok else None


def _space(folder):
    """(size, free) in bytes of the volume holding this folder."""
    k = _kernel32()
    free, total = ctypes.c_ulonglong(0), ctypes.c_ulonglong(0)
    if not k.GetDiskFreeSpaceExW(ctypes.c_wchar_p(folder), ctypes.byref(free), ctypes.byref(total), None):
        raise UsbError(f"'{folder}' cannot be read - is the drive still plugged in?")
    return total.value, free.value


def _bus(letter):
    """How a drive is connected (STORAGE_BUS_TYPE number), or None. Only asks; opens nothing for writing."""
    k = _kernel32()
    k.CreateFileW.restype = ctypes.c_void_p
    k.CreateFileW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
                              ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p]
    k.DeviceIoControl.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_uint32,
                                  ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32),
                                  ctypes.c_void_p]
    k.CloseHandle.argtypes = [ctypes.c_void_p]
    handle = k.CreateFileW(rf"\\.\{letter}:", 0, 3, None, 3, 0, None)     # no access asked for: questions only
    if handle in (None, ctypes.c_void_p(-1).value):
        return None
    try:
        query = struct.pack("<III", 0, 0, 0)                                # StorageDeviceProperty, standard query
        out = ctypes.create_string_buffer(1024)
        got = ctypes.c_uint32(0)
        if not k.DeviceIoControl(handle, 0x002D1400, query, len(query), out, 1024, ctypes.byref(got), None):
            return None
        return struct.unpack_from("<I", out.raw, 28)[0] if got.value >= 32 else None
    finally:
        k.CloseHandle(handle)


def list_drives():
    """USB sticks, card readers and USB hard drives plugged in right now:
    [{"letter", "label", "fs", "size", "free", "removable", "bus"}].
    The Windows drive and drives built into the PC are never listed."""
    k = _kernel32()
    windows = (os.environ.get("SystemDrive") or "C:")[:1].upper()
    old_mode = k.SetErrorMode(1)                         # no "there is no disk in the drive" boxes
    try:
        mask = k.GetLogicalDrives()
        found = []
        for i, letter in enumerate(string.ascii_uppercase):
            if not mask >> i & 1 or letter == windows:
                continue
            top = f"{letter}:\\"
            kind = k.GetDriveTypeW(ctypes.c_wchar_p(top))
            if kind not in (DRIVE_REMOVABLE, DRIVE_FIXED):
                continue
            bus = _bus(letter)
            if kind == DRIVE_FIXED and bus not in BUS_NAMES:
                continue                                 # a disk inside the PC
            info = _volume_info(top)
            if info is None:
                continue                                 # an empty card reader, or not formatted
            try:
                size, free = _space(top)
            except UsbError:
                continue
            found.append({"letter": letter, "label": info[0], "fs": info[1], "size": size, "free": free,
                          "removable": kind == DRIVE_REMOVABLE, "bus": BUS_NAMES.get(bus, "")})
        return found
    finally:
        k.SetErrorMode(old_mode)


def file_system(root):
    """The file system of the drive holding this folder, e.g. 'FAT32', 'exFAT', 'NTFS'; '' if unknown."""
    k = _kernel32()
    top = ctypes.create_unicode_buffer(261)
    if not k.GetVolumePathNameW(ctypes.c_wchar_p(os.path.abspath(root)), top, 261):
        return ""
    info = _volume_info(top.value)
    return info[1] if info else ""


def _fs(root, fs):
    return (fs or file_system(root) or "").upper()


def pieces(path):
    """How many separate pieces a file is stored in on its drive (1 is ideal), or None if
    the drive will not say. OPL can play a game that is in up to 64 pieces."""
    k = _kernel32()
    k.CreateFileW.restype = ctypes.c_void_p
    k.CreateFileW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
                              ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p]
    k.DeviceIoControl.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_uint32,
                                  ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32),
                                  ctypes.c_void_p]
    k.CloseHandle.argtypes = [ctypes.c_void_p]
    handle = k.CreateFileW(os.path.abspath(path), 0x80, 7, None, 3, 0, None)    # FILE_READ_ATTRIBUTES only
    if handle in (None, ctypes.c_void_p(-1).value):
        return None
    try:
        count, start, last_end = 0, 0, None
        out = ctypes.create_string_buffer(16 + 16 * 4096)
        got = ctypes.c_uint32(0)
        while True:
            ask = struct.pack("<q", start)
            ok = k.DeviceIoControl(handle, 0x00090073, ask, 8, out, len(out), ctypes.byref(got), None)
            error = ctypes.get_last_error()
            if not ok and error != 234:                  # 234 = more to come
                return 1 if error == 38 and count == 0 and os.path.getsize(path) == 0 else (count or None)
            extents, vcn = struct.unpack_from("<Iq", out.raw, 0)[0], struct.unpack_from("<q", out.raw, 8)[0]
            for n in range(extents):
                next_vcn, lcn = struct.unpack_from("<qq", out.raw, 16 + 16 * n)
                if lcn != -1 and lcn != last_end:        # -1 = a hole; touching runs count as one
                    count += 1
                if lcn != -1:
                    last_end = lcn + (next_vcn - vcn)
                vcn = next_vcn
            if ok:
                return count
            start = vcn
    except (OSError, struct.error):
        return None
    finally:
        k.CloseHandle(handle)


# --------------------------------------------------------------------------
# the ul (USBExtreme) format
# --------------------------------------------------------------------------
def _crc_table():
    table = [0] * 256
    for n in range(256):
        crc = n << 24
        for _ in range(8):
            # OPL's own code (USBA_crc32 in src/system.c), signed 32-bit sums and all:
            # "if (crc < 0) crc = crc << 1; else crc = (crc << 1) ^ 0x04C11DB7;"
            crc = (crc << 1) & 0xFFFFFFFF if crc & 0x80000000 else ((crc << 1) ^ 0x04C11DB7) & 0xFFFFFFFF
        table[255 - n] = crc
    return table


_CRC_TABLE = _crc_table()


def ul_crc(title):
    """The number OPL and USBUtil put in a ul part's file name, worked out from the game's title.
    A port of USBA_crc32: the title's bytes (32 at most) and then one zero byte go through the table."""
    data = title.encode("latin-1", "replace")[:UL_NAME_MAX]    # other tools' titles may not be plain ASCII
    data = data.split(b"\0")[0] + b"\0"
    crc = 0                                              # what OPL's sum is left at after building its table
    for byte in data:
        crc = _CRC_TABLE[byte ^ (crc >> 24)] ^ ((crc << 8) & 0xFFFFFF00)
    return crc


def ul_title(title):
    """A title the ul format can hold: plain ASCII, 32 characters at most."""
    plain = "".join(c if 32 <= ord(c) < 127 and c not in '\\/:*?"<>|' else " " for c in str(title))
    plain = " ".join(plain.split())[:UL_NAME_MAX].strip()
    return plain or "Game"


def ul_part_name(title, game_id, part):
    return f"ul.{ul_crc(title):08X}.{game_id}.{part:02x}"


def ul_parts(size):
    return max(1, -(-size // UL_PART))


def _ul_part_paths(root, title, game_id, parts):
    """Where a split game's parts are. A record whose ID is not a game ID (a damaged or
    made-up ul.cfg) gets no paths at all, so nothing outside the drive's top folder is touched."""
    if not _ID_RE.match(game_id or ""):
        return []
    return [os.path.join(root, ul_part_name(title, game_id, n)) for n in range(int(parts))]


def _read_ul_cfg(root):
    """The records of ul.cfg: [{"title", "id", "parts", "media", "raw"}] in file order."""
    path = os.path.join(root, UL_CFG)
    try:
        with open(path, "rb") as f:
            data = f.read()
    except FileNotFoundError:
        return []
    except OSError as e:
        raise UsbError(f"ul.cfg on the drive cannot be read ({e})") from e
    records = []
    for at in range(0, len(data) - UL_RECORD + 1, UL_RECORD):
        raw = data[at:at + UL_RECORD]
        records.append({"title": raw[:32].split(b"\0")[0].decode("latin-1"),
                        "id": raw[35:47].split(b"\0")[0].decode("latin-1"),
                        "parts": raw[47], "media": "CD" if raw[48] == 0x12 else "DVD", "raw": raw})
    return records


def _ul_record(title, game_id, parts, media):
    raw = bytearray(UL_RECORD)
    raw[0:len(title)] = title.encode("ascii")
    raw[32:35] = b"ul."
    raw[35:35 + len(game_id)] = game_id.encode("ascii")
    raw[47] = parts
    raw[48] = MEDIA_BYTE.get(media, 0x14)
    raw[53] = 0x08
    return bytes(raw)


def _ul_tail(root):
    """Odd bytes after the last whole record of ul.cfg (another tool's doing); kept as they are."""
    try:
        with open(os.path.join(root, UL_CFG), "rb") as f:
            data = f.read()
    except OSError:
        return b""
    return data[len(data) - len(data) % UL_RECORD:]


def _write_ul_cfg(root, raws, tail=b""):
    """Replace ul.cfg in one step (or delete it when no ul game is left)."""
    path = os.path.join(root, UL_CFG)
    if not raws:
        if os.path.exists(path):
            os.remove(path)
        return
    new = path + PART
    with open(new, "wb") as f:
        f.write(b"".join(raws) + tail)
        f.flush()
        os.fsync(f.fileno())
    os.replace(new, path)


def ul_join(root, game, dest, on_progress=None, cancel=None):
    """Put a ul game's parts back together as one .iso at dest (the reverse of what send does).
    `game` is one of inspect()'s dicts with "format": "ul". Returns the number of bytes written."""
    names = _ul_part_paths(root, game["title"], game["id"], game["parts"])
    total = sum(os.path.getsize(p) for p in names if os.path.isfile(p))
    if not names or not game.get("complete", all(os.path.isfile(p) for p in names)):
        raise UsbError(f"'{game['title']}' has parts missing on the drive")
    done = [0]
    try:
        with open(dest + PART, "wb") as out:
            for name in names:
                with open(name, "rb") as f:
                    _pump(f, out, os.path.getsize(name), done, total, on_progress, cancel)
        os.replace(dest + PART, dest)
    except _Stop:
        raise UsbError("cancelled") from None
    except OSError as e:
        raise UsbError(f"'{game['title']}' could not be put back together ({e})") from e
    finally:
        if os.path.exists(dest + PART):
            os.remove(dest + PART)
    return total


# --------------------------------------------------------------------------
# what is on the drive
# --------------------------------------------------------------------------
def inspect(root, fs=None):
    """The games already on the drive (or in any folder laid out like one):
    [{"id", "title", "size", "media", "format": "iso"|"zso"|"ul", ...}].
    Whole games also carry "path"; ul games carry "parts" and "complete" (False when a part
    file is missing, which OPL would list but fail to start). `fs` is not needed to look;
    it is accepted so every call here takes the same arguments."""
    if not os.path.isdir(root):
        raise UsbError(f"'{root}' cannot be opened - is the drive still plugged in?")
    games = []
    for media in ("DVD", "CD"):
        folder = os.path.join(root, media)
        try:
            names = sorted(os.listdir(folder), key=str.lower)
        except OSError:
            continue
        for name in names:
            full = os.path.join(folder, name)
            if not name.lower().endswith(GAME_EXT) or not os.path.isfile(full):
                continue
            m = _ID_NAME_RE.match(name)
            games.append({"id": m.group(1).upper() if m else "?",
                          "title": m.group(2) if m else os.path.splitext(name)[0],
                          "size": os.path.getsize(full), "media": media,
                          "format": name[-3:].lower(), "path": full})
    for rec in _read_ul_cfg(root):
        paths = _ul_part_paths(root, rec["title"], rec["id"], rec["parts"])
        size, complete = 0, len(paths) > 0
        for part in paths:
            try:
                size += os.path.getsize(part)
            except OSError:
                complete = False
        games.append({"id": rec["id"], "title": rec["title"], "size": size, "media": rec["media"],
                      "format": "ul", "parts": rec["parts"], "complete": complete})
    games.sort(key=lambda g: g["title"].lower())
    return games


def _extras(library, game_id):
    """The small files that go with a game: [(full path in the library, folder, name)]."""
    found = []
    if not library or not _ID_RE.match(game_id or ""):
        return found
    try:
        for name in sorted(os.listdir(os.path.join(library, "ART"))):
            if name.upper().startswith(game_id + "_") and name.lower().endswith((".jpg", ".png")):
                found.append((os.path.join(library, "ART", name), "ART", name))
    except OSError:
        pass
    for folder, ending in (("CFG", ".cfg"), ("CHT", ".cht")):
        path = os.path.join(library, folder, game_id + ending)
        if os.path.isfile(path):
            found.append((path, folder, game_id + ending))
    return found


def _extras_to_copy(root, library, game_id):
    todo = []
    for src, folder, name in _extras(library, game_id):
        dest = os.path.join(root, folder, name)
        try:
            if os.path.getsize(dest) == os.path.getsize(src) and \
                    int(os.path.getmtime(dest)) // 2 >= int(os.path.getmtime(src)) // 2:
                continue                                 # FAT keeps times to 2 seconds
        except OSError:
            pass
        todo.append((src, dest))
    return todo


def plan(root, games, fs=None, library=None):
    """Say how each game would be written, without writing anything.

    games: dicts with "path", "id", "title", "size", "media" (the library list).
    Returns {"fs", "ok", "problem", "free", "need", "fits", "games": [...]} where each
    entry of "games" is {"game", "id", "title", "size", "how", "why", "parts", "dest"}:
        how = "whole"  one file in DVD\\ or CD\\           (dest = its path)
              "ul"     cut into 1 GB parts + ul.cfg       (dest = the list of part paths)
              "there"  already on the drive, nothing to do
              "no"     cannot be written; "why" says why
    "need" is the bytes still to be written (extras included when `library` is given),
    "free" the room on the drive, "fits" whether everything planned fits.
    "ok" is False, with "problem" saying why, when OPL cannot read this kind of drive."""
    kind = _fs(root, fs)
    result = {"fs": kind, "ok": kind in OPL_FS, "problem": None, "free": 0, "need": 0, "fits": True,
              "games": []}
    if not os.path.isdir(root):
        raise UsbError(f"'{root}' cannot be opened - is the drive still plugged in?")
    if not result["ok"]:
        result["problem"] = (f"This drive is formatted as {kind or 'something unknown'}. Open PS2 Loader "
                             "only reads FAT32 and exFAT drives, so the PS2 would not see the games.")
    result["free"] = free = _space(root)[1]
    have = inspect(root)
    by_id = {g["id"]: g for g in have if g["id"] != "?"}
    by_name = {os.path.basename(g["path"]).lower(): g for g in have if "path" in g}
    left = free - SPARE
    planned = set()
    for game in games:
        size = int(game["size"])
        ext = os.path.splitext(game["path"])[1].lower()
        name = os.path.basename(game["path"])
        entry = {"game": game, "id": game["id"], "title": game["title"], "size": size, "how": "whole",
                 "why": "", "parts": 1, "dest": os.path.join(root, game["media"], name)}
        result["games"].append(entry)
        old = by_id.get(game["id"]) or by_name.get(name.lower())
        key = game["id"] if game["id"] != "?" else name.lower()
        if old or key in planned:
            entry["how"] = "there"
            if not old:
                entry["why"] = "listed twice"
            elif old["format"] == "ul" and not old.get("complete"):
                entry["why"] = "a damaged copy is on the drive (parts missing) - remove it first"
            elif old["size"] == size or old["format"] != ext[1:]:
                entry["why"] = "already on the drive" + (" (split, ul format)" if old["format"] == "ul" else "")
            else:
                entry["why"] = "a different copy is already on the drive - remove that one first to replace it"
            continue
        if ext not in GAME_EXT:
            entry["how"], entry["why"] = "no", "not an .iso or .zso game file"
            continue
        extra = sum(os.path.getsize(s) for s, _ in _extras_to_copy(root, library, game["id"]))
        if kind == "FAT32" and size > FAT_MAX:
            if ext != ".iso":
                entry["how"], entry["why"] = "no", ("a compressed game of 4 GB or more cannot go on a FAT32 "
                                                    "drive - use an exFAT drive or the .iso")
                continue
            if not _ID_RE.match(game["id"] or ""):
                entry["how"], entry["why"] = "no", "the game's ID is not known, which splitting needs"
                continue
            title = ul_title(game["title"])
            entry["how"], entry["parts"] = "ul", ul_parts(size)
            entry["ul_title"] = title
            entry["dest"] = [os.path.join(root, ul_part_name(title, game["id"], n))
                             for n in range(entry["parts"])]
            entry["why"] = f"4 GB or more, so split into {entry['parts']} parts for FAT32"
            extra += UL_RECORD
        if size + extra > left:
            entry["how"], entry["why"] = "no", "won't fit - not enough room left on the drive"
            entry["parts"], entry["dest"] = 1, os.path.join(root, game["media"], name)
            result["fits"] = False
            continue
        left -= size + extra
        result["need"] += size + extra
        planned.add(key)
    return result


# --------------------------------------------------------------------------
# writing
# --------------------------------------------------------------------------
class _Stop(Exception):
    pass


def _pump(src, out, count, done, total, on_progress, cancel):
    """Copy `count` bytes; done[0] is the running total behind the progress number."""
    while count > 0:
        if cancel is not None and cancel.is_set():
            raise _Stop()
        block = src.read(min(BLOCK, count))
        if not block:
            raise OSError("the game file ended early")
        out.write(block)
        count -= len(block)
        before = done[0] * 100 // total if total else 0
        done[0] += len(block)
        if on_progress and total and done[0] * 100 // total != before:
            on_progress(int(min(100, done[0] * 100 // total)))


def _sweep(root):
    """Delete half-written files a crash or a pulled-out drive left behind."""
    try:
        _remove_quietly(os.path.join(root, n) for n in os.listdir(root)
                        if n.lower().startswith("ul.") and n.endswith(PART))
        for media in ("CD", "DVD"):
            folder = os.path.join(root, media)
            if os.path.isdir(folder):
                _remove_quietly(os.path.join(folder, n) for n in os.listdir(folder)
                                if n.lower().endswith(tuple(e + PART for e in GAME_EXT)))
    except OSError:
        pass


def _copy_small(src, dest):
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    try:
        with open(src, "rb") as f, open(dest + PART, "wb") as out:
            while True:
                block = f.read(BLOCK)
                if not block:
                    break
                out.write(block)
        os.replace(dest + PART, dest)
    finally:
        if os.path.exists(dest + PART):
            os.remove(dest + PART)


def _remove_quietly(paths):
    for path in paths:
        try:
            os.remove(path)
        except OSError:
            pass


def _send_whole(entry, done, total, on_progress, cancel):
    dest = entry["dest"]
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    try:
        with open(entry["game"]["path"], "rb") as src, open(dest + PART, "wb") as out:
            _pump(src, out, entry["size"], done, total, on_progress, cancel)
            out.flush()
            os.fsync(out.fileno())
        if os.path.getsize(dest + PART) != entry["size"]:
            raise OSError("the copy came out the wrong size")
        os.replace(dest + PART, dest)
    finally:
        _remove_quietly([dest + PART])
    return [dest]


def _send_ul(root, entry, done, total, on_progress, cancel):
    game = entry["game"]
    finals = entry["dest"]
    made = []
    try:
        with open(game["path"], "rb") as src:
            left = entry["size"]
            for final in finals:
                made.append(final + PART)
                with open(final + PART, "wb") as out:
                    _pump(src, out, min(UL_PART, left), done, total, on_progress, cancel)
                    out.flush()
                    os.fsync(out.fileno())
                left -= min(UL_PART, left)
        for n, final in enumerate(finals):               # every part is complete: give them their names
            os.replace(final + PART, final)
            made[n] = final
        records = [r["raw"] for r in _read_ul_cfg(root)
                   if not (r["id"] == game["id"] and r["title"] == entry["ul_title"])]
        records.append(_ul_record(entry["ul_title"], game["id"], len(finals), game["media"]))
        _write_ul_cfg(root, records, _ul_tail(root))     # last of all: now OPL can see the game
    except BaseException:
        _remove_quietly(made)
        raise
    return finals


def send(root, games, library, on_progress=None, cancel=None, log=None, fs=None, extras=True):
    """Copy games onto the drive the way plan() says. Returns [(game id, result text)].

    Each game is written under a temporary name and only given its real name once it is
    complete; a split game's ul.cfg record is added after all its parts are in place. If
    the copy is cancelled or fails, the half-written game is deleted and the games not
    yet started are left alone. With `extras`, each game's cover art (ART\\<ID>_*.jpg/png),
    settings (CFG\\<ID>.cfg) and cheats (CHT\\<ID>.cht) are copied from `library` too.
    on_progress gets a whole number 0-100 for the whole job; log gets plain lines of text."""
    say = log or (lambda text: None)
    what = plan(root, games, fs=fs, library=library if extras else None)
    if not what["ok"]:
        raise UsbError(what["problem"])
    _sweep(root)
    todo = [e for e in what["games"] if e["how"] in ("whole", "ul")]
    total = sum(e["size"] for e in todo)
    done = [0]
    results = []
    stopped = False
    for entry in what["games"]:
        game, title = entry["game"], entry["title"]
        if entry["how"] == "there":
            results.append((entry["id"], entry["why"]))
        elif entry["how"] == "no":
            say(f"{title}: not copied - {entry['why']}")
            results.append((entry["id"], "not copied - " + entry["why"]))
        elif stopped or cancel is not None and cancel.is_set():
            stopped = True
            results.append((entry["id"], "cancelled"))
        else:
            start = done[0]
            try:
                say(f"{title}: copying" + (f" in {entry['parts']} parts" if entry["how"] == "ul" else ""))
                if entry["how"] == "ul":
                    written = _send_ul(root, entry, done, total, on_progress, cancel)
                else:
                    written = _send_whole(entry, done, total, on_progress, cancel)
            except _Stop:
                stopped = True
                say(f"{title}: cancelled - the part-copied game was removed from the drive")
                results.append((entry["id"], "cancelled"))
                continue
            except (OSError, UnicodeError) as e:
                done[0] = start + entry["size"]
                say(f"{title}: failed ({e}) - nothing of it was left on the drive")
                results.append((entry["id"], f"failed ({e})"))
                continue
            text = "copied" if entry["how"] == "whole" else f"copied in {entry['parts']} parts"
            counts = [pieces(p) for p in written]
            if None not in counts and sum(counts) > MAX_PIECES:
                text += (f" - but it is scattered over the drive in {sum(counts)} pieces and OPL "
                         f"can only play up to {MAX_PIECES}. Copy the drive's files to the PC, "
                         "empty the drive and send the games again.")
            results.append((entry["id"], text))
            say(f"{title}: {text}")
        if extras and not stopped and entry["how"] != "no":
            for src, dest in _extras_to_copy(root, library, game["id"]):
                try:
                    _copy_small(src, dest)
                except OSError as e:
                    say(f"{title}: {os.path.basename(src)} could not be copied ({e})")
    if on_progress and not stopped and done[0] != total:
        on_progress(100)
    return results


def remove(root, game):
    """Delete one game from the drive. `game` is one of inspect()'s dicts.
    For a split game the ul.cfg record goes first, then the parts."""
    try:
        if game.get("format") == "ul":
            records = _read_ul_cfg(root)
            keep = [r["raw"] for r in records if not (r["id"] == game["id"] and r["title"] == game["title"])]
            if len(keep) == len(records):
                raise UsbError(f"'{game['title']}' is not listed on the drive")
            paths = _ul_part_paths(root, game["title"], game["id"], game.get("parts", 0))   # before anything changes
            _write_ul_cfg(root, keep, _ul_tail(root))
            for path in paths:
                if os.path.exists(path):
                    os.remove(path)
        else:
            path = os.path.abspath(game["path"])
            if os.path.dirname(os.path.dirname(path)).lower() != os.path.abspath(root).lower() or \
                    os.path.basename(os.path.dirname(path)).upper() not in ("CD", "DVD"):
                raise UsbError("that game is not on this drive")
            os.remove(path)
    except (OSError, ValueError) as e:
        raise UsbError(f"'{game.get('title', '?')}' could not be removed ({e})") from e


def opl_note(fs):
    """What to do on the PS2 to see the games, in plain words."""
    kind = (fs or "").upper()
    if kind not in OPL_FS:
        return (f"Open PS2 Loader cannot read a drive formatted as {fs or 'this'}. "
                "The drive has to be FAT32 or exFAT before games on it will show up.")
    note = ("Plug the drive into the PS2 before starting Open PS2 Loader. In OPL open Settings, set "
            "'BDM Start Mode' to Auto, then choose 'Save Changes' from the menu. "
            "The games appear on the page called 'USB Games'.")
    if kind == "EXFAT":
        note += (" This drive is exFAT, which OPL reads from v1.2.0 Beta build 1880 on "
                 "(older OPL, such as 1.1.0, needs FAT32).")
    else:
        note += (" This drive is FAT32, so games of 4 GB or more are stored in 1 GB parts; "
                 "OPL shows them like any other game.")
    return note
