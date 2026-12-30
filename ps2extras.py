"""Extras for the PS2 Games Network Loader:

  * unpacking downloaded archives (.gz .zip .7z .rar) into .iso files
  * compressed games (ZSO): reading them, and converting with the maxcso tool
  * OPL's per-game settings files (CFG\\<ID>.cfg)
  * extra artwork (backgrounds, screenshots, disc, logo, spine, back cover)
  * backing up a PS2 memory card over OPL's NBD server
"""

import gzip
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import zipfile
import zlib

ARCHIVE_EXT = (".gz", ".zip", ".7z", ".rar")
DONE_DIR = "Unpacked archives"            # where an archive goes once its game is out
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class ExtraError(Exception):
    pass


def find_tool(name):
    here = os.path.dirname(os.path.abspath(sys.executable if getattr(sys, "frozen", False) else __file__))
    for base in (getattr(sys, "_MEIPASS", None), here):
        if base:
            path = os.path.join(base, "tools", name)
            if os.path.exists(path):
                return path
    return None


def _cancelled(cancel):
    return cancel is not None and cancel.is_set()


# --------------------------------------------------------------------------
# unpacking archives
# --------------------------------------------------------------------------
def _seven_zip(path):
    """A 7-Zip program able to open this archive, or None."""
    full = os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"), "7-Zip", "7z.exe")
    if os.path.exists(full):
        return full                                   # an installed 7-Zip opens everything
    if path.lower().endswith(".7z"):
        return find_tool("7zr.exe")                   # the small bundled one opens .7z only
    return None


def _copy_stream(src, dest, total, pos_of, on_progress, cancel):
    part = dest + ".unpacking"
    try:
        with open(part, "wb") as out:
            while True:
                if _cancelled(cancel):
                    raise ExtraError("cancelled")
                chunk = src.read(4 << 20)
                if not chunk:
                    break
                out.write(chunk)
                if on_progress and total:
                    on_progress(min(100, pos_of() * 100 / total))
        os.replace(part, dest)
    finally:
        if os.path.exists(part):
            os.remove(part)


def _free_name(folder, name):
    base, ext = os.path.splitext(name)
    candidate, n = name, 1
    while os.path.exists(os.path.join(folder, candidate)):
        n += 1
        candidate = f"{base} ({n}){ext}"
    return os.path.join(folder, candidate)


_ZIP_METHOD = ("this zip is packed in a way this program cannot open - unpack it with Windows "
               "or 7-Zip, then put the .iso in the games folder")
_ZIP_PASSWORD = ("this zip is protected with a password - unpack it yourself, then put the .iso "
                 "in the games folder")


def _unpack_7zip(tool, path, folder, made, on_progress, cancel):
    """Pull the .iso file(s) out with 7-Zip; their paths are added to 'made'."""
    listing = subprocess.run([tool, "l", "-slt", "-ba", path], capture_output=True, text=True,
                             errors="replace", stdin=subprocess.DEVNULL, creationflags=NO_WINDOW).stdout
    inside = re.findall(r"^Path = (.+)$", listing, re.M)
    if not any(p.lower().endswith(".iso") for p in inside):
        raise ExtraError("no .iso inside (it holds: "
                         + ", ".join(os.path.basename(p) for p in inside[:6]) + ")")
    tmp = tempfile.mkdtemp(prefix="unpack_", dir=folder)
    try:
        proc = subprocess.Popen([tool, "e", "-y", "-bsp1", "-bso0", "-o" + tmp, path, "*.iso", "-r"],
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)
        pending = b""
        while True:
            chunk = proc.stdout.read(64)
            if not chunk:
                break
            if _cancelled(cancel):
                proc.kill()
                proc.wait()
                raise ExtraError("cancelled")
            pending = (pending + chunk)[-200:]
            found = re.findall(rb"(\d+)%", pending)
            if found and on_progress:
                on_progress(int(found[-1]))
        if proc.wait() != 0:
            raise ExtraError("7-Zip could not unpack it (damaged download?)")
        for f in sorted(os.listdir(tmp)):
            dest = _free_name(folder, f)
            os.replace(os.path.join(tmp, f), dest)
            made.append(dest)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def unpack_archive(path, on_progress=None, cancel=None):
    """Pull the .iso file(s) out of an archive into the same folder.
    Returns the list of .iso paths made. Raises ExtraError when there is nothing usable."""
    folder, name = os.path.split(path)
    low = name.lower()
    size = os.path.getsize(path)
    if shutil.disk_usage(folder).free < size + (512 << 20):
        raise ExtraError("not enough free disk space to unpack it")
    made = []
    try:
        if low.endswith(".gz"):
            stem = name[:-3]
            dest = _free_name(folder, stem if stem.lower().endswith(".iso") else stem + ".iso")
            with open(path, "rb") as raw, gzip.GzipFile(fileobj=raw) as src:
                _copy_stream(src, dest, size, raw.tell, on_progress, cancel)
            made.append(dest)
        elif low.endswith(".zip"):
            with zipfile.ZipFile(path) as z:
                members = [m for m in z.infolist() if m.filename.lower().endswith(".iso")]
                if not members:
                    inside = ", ".join(os.path.basename(m.filename) for m in z.infolist()[:6])
                    raise ExtraError(f"no .iso inside (it holds: {inside})")
                foreign = False
                for m in members:                       # can every game in it be opened here?
                    try:
                        z.open(m).close()
                    except NotImplementedError:         # e.g. Deflate64, which Windows uses for big files
                        foreign = True
                    except RuntimeError:
                        raise ExtraError(_ZIP_PASSWORD) from None
                tool = _seven_zip(path) if foreign else None
                if foreign and not tool:
                    raise ExtraError(_ZIP_METHOD)
                total = sum(m.file_size for m in members)
                done = [0]
                for m in ([] if foreign else members):
                    dest = _free_name(folder, os.path.basename(m.filename))
                    with z.open(m) as src:
                        start = done[0]
                        counter = {"n": 0}

                        class Counting:
                            def read(self, n, _src=src):
                                data = _src.read(n)
                                counter["n"] += len(data)
                                return data
                        _copy_stream(Counting(), dest, total, lambda: start + counter["n"],
                                     on_progress, cancel)
                        done[0] = start + counter["n"]
                    made.append(dest)
            if tool:                                    # (the zip is closed again by now)
                _unpack_7zip(tool, path, folder, made, on_progress, cancel)
        else:
            tool = _seven_zip(path)
            if not tool:
                raise ExtraError("needs 7-Zip installed on this PC to open it")
            _unpack_7zip(tool, path, folder, made, on_progress, cancel)
    except (OSError, EOFError, zipfile.BadZipFile, gzip.BadGzipFile, zlib.error) as e:
        for p in made:
            if os.path.exists(p):
                os.remove(p)
        raise ExtraError(f"could not unpack it ({e}) - is the download complete?") from e
    except (NotImplementedError, RuntimeError) as e:    # a zip of a kind Python's unpacker refuses
        for p in made:
            if os.path.exists(p):
                os.remove(p)
        raise ExtraError(_ZIP_METHOD) from e
    except ExtraError:
        for p in made:
            if os.path.exists(p):
                os.remove(p)
        raise
    return made


def retire_archive(path):
    """Move an unpacked archive out of the way (it is not deleted)."""
    done = os.path.join(os.path.dirname(path), DONE_DIR)
    os.makedirs(done, exist_ok=True)
    dest = _free_name(done, os.path.basename(path))
    os.replace(path, dest)
    return dest


# --------------------------------------------------------------------------
# ZSO (LZ4-compressed ISO) - reading
# --------------------------------------------------------------------------
def lz4_block(data, limit):
    """Decompress one raw LZ4 block, producing at most `limit` bytes."""
    try:
        return _lz4_block(data, limit)
    except IndexError:                                 # the data stops in the middle of an instruction
        raise ExtraError("damaged compressed data") from None


def _lz4_block(data, limit):
    out = bytearray()
    i, n = 0, len(data)
    while i < n and len(out) < limit:
        token = data[i]
        i += 1
        length = token >> 4
        if length == 15:
            while True:
                b = data[i]
                i += 1
                length += b
                if b != 255:
                    break
        out += data[i:i + length]
        i += length
        if i >= n or len(out) >= limit:
            break
        offset = data[i] | (data[i + 1] << 8)
        i += 2
        if offset == 0:
            raise ExtraError("damaged compressed data")
        length = token & 15
        if length == 15:
            while True:
                b = data[i]
                i += 1
                length += b
                if b != 255:
                    break
        length += 4
        start = len(out) - offset
        if start < 0:
            raise ExtraError("damaged compressed data")
        for k in range(length):                        # may overlap, so byte by byte
            out.append(out[start + k])
    return bytes(out[:limit])


class ZsoReader:
    """Read-only, seekable view of the game inside a .zso file."""

    def __init__(self, path):
        self.f = open(path, "rb")
        try:
            head = self.f.read(24)
        except OSError:
            self.f.close()
            raise
        if len(head) < 24 or head[:4] != b"ZISO":
            self.f.close()
            raise ExtraError("not a ZSO file (or it is cut short)")
        magic, _hsize, self.size, self.block, _ver, self.shift = struct.unpack("<4sIQIBB", head[:22])
        if magic != b"ZISO" or self.block == 0 or self.shift > 16:
            self.f.close()
            raise ExtraError("not a ZSO file")
        self.count = (self.size + self.block - 1) // self.block
        self.index_at = 24
        self.pos = 0

    def _block(self, n):
        self.f.seek(self.index_at + 4 * n)
        entry = self.f.read(8)
        if len(entry) < 8:
            raise ExtraError("the ZSO file is cut short or damaged")
        a, b = struct.unpack("<II", entry)
        start, end = (a & 0x7FFFFFFF) << self.shift, (b & 0x7FFFFFFF) << self.shift
        want = min(self.block, self.size - n * self.block)
        if end < start or end - start > 2 * self.block + (1 << self.shift) + 64:
            raise ExtraError("the ZSO file is cut short or damaged")
        self.f.seek(start)
        raw = self.f.read(end - start)
        return raw[:want] if a & 0x80000000 else lz4_block(raw, want)

    def seek(self, pos):
        self.pos = pos

    def read(self, length):
        out = bytearray()
        length = max(0, min(length, self.size - self.pos))
        while length:
            n, skip = divmod(self.pos, self.block)
            piece = self._block(n)[skip:skip + length]
            if not piece:
                break
            out += piece
            self.pos += len(piece)
            length -= len(piece)
        return bytes(out)

    def close(self):
        self.f.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def open_game(path):
    """Open an .iso or .zso so its contents can be read like a plain ISO."""
    return ZsoReader(path) if path.lower().endswith(".zso") else open(path, "rb")


def game_size(path):
    """Size of the game itself (for a .zso, the size it unpacks to)."""
    if path.lower().endswith(".zso"):
        with ZsoReader(path) as z:
            return z.size
    return os.path.getsize(path)


# --------------------------------------------------------------------------
# ZSO - converting with maxcso
# --------------------------------------------------------------------------
def _run_maxcso(args, on_progress, cancel):
    tool = find_tool("maxcso.exe")
    if not tool:
        raise ExtraError("tools\\maxcso.exe is missing next to the program")
    proc = subprocess.Popen([tool] + args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            creationflags=NO_WINDOW)
    pending, tail = b"", b""
    while True:
        chunk = proc.stdout.read(64)
        if not chunk:
            break
        if _cancelled(cancel):
            proc.kill()
            proc.wait()
            raise ExtraError("cancelled")
        tail = (tail + chunk)[-600:]
        pending = (pending + chunk)[-200:]
        found = re.findall(rb"(\d+)%", pending)
        if found and on_progress:
            on_progress(int(found[-1]))
    if proc.wait() != 0:
        raise ExtraError("the converter failed: " + tail.decode("latin-1", "replace").strip()[-300:])


def convert_game(path, to_zso, on_progress=None, cancel=None):
    """Convert a library game between .iso and .zso, in place. Returns the new path.
    The source file is removed only after the new one is complete."""
    base, ext = os.path.splitext(path)
    dest = base + (".zso" if to_zso else ".iso")
    if ext.lower() == (".zso" if to_zso else ".iso"):
        return path
    if os.path.exists(dest):
        raise ExtraError(f"{os.path.basename(dest)} already exists")
    need = os.path.getsize(path) if to_zso else game_size(path)
    if shutil.disk_usage(os.path.dirname(path)).free < need + (256 << 20):
        raise ExtraError("not enough free disk space")
    part = dest + ".part"
    try:
        if to_zso:
            # OPL reads ZSO in 2048-byte blocks only
            _run_maxcso(["--format=zso", "--block=2048", path, "-o", part], on_progress, cancel)
        else:
            _run_maxcso(["--decompress", path, "-o", part], on_progress, cancel)
        if not os.path.exists(part) or os.path.getsize(part) == 0:
            raise ExtraError("the converter made no output")
        if to_zso:
            with ZsoReader(part) as made:               # the new file must say it holds the whole game
                if made.size != need:
                    raise ExtraError("the compressed game does not have the size of the original "
                                     "- the original was kept")
        if not to_zso and os.path.getsize(part) != need:
            raise ExtraError("the unpacked game has the wrong size")
        os.replace(part, dest)
    finally:
        if os.path.exists(part):
            os.remove(part)
    os.remove(path)
    return dest


# --------------------------------------------------------------------------
# OPL per-game settings  (CFG\<ID>.cfg)
# --------------------------------------------------------------------------
COMPAT_MODES = (
    (1, "Mode 1 - Accurate reads", "try first when a game freezes or will not start"),
    (2, "Mode 2 - Synchronous mode", "for games that hang while loading"),
    (3, "Mode 3 - Unhook syscalls", "for games that crash right after the logo"),
    (4, "Mode 4 - Skip videos", "skips intro and cut-scene videos that freeze"),
    (5, "Mode 5 - Emulate DVD-DL", "for dual-layer games"),
    (6, "Mode 6 - Disable IGR", "turns off the reset-to-OPL button combination"),
)
ASPECTS = ("Leave to the console", "4:3", "Full screen", "16:9 widescreen")   # index 0 = no override


def cfg_path(root, game_id):
    return os.path.join(root, "CFG", f"{game_id}.cfg")


def read_game_cfg(root, game_id):
    """Return the settings file as an ordered list of [key, value] (empty if none)."""
    items = []
    try:
        with open(cfg_path(root, game_id), "r", encoding="latin-1") as f:
            for line in f.read().splitlines():
                if "=" in line:
                    key, value = line.split("=", 1)
                    items.append([key.strip(), value.strip()])
    except OSError:
        pass
    return items


def game_settings(root, game_id):
    """The settings this program edits: {'modes': set of 1-6, 'aspect': 0-3}."""
    cfg = dict(read_game_cfg(root, game_id))
    try:
        mask = int(cfg.get("$Compatibility", "0"))
    except ValueError:
        mask = 0
    aspect = 0
    if cfg.get("$OSDSettingsEnable") == "1":
        try:
            value = int(cfg.get("$OSDAspectRatio", "3"))
            aspect = value + 1 if 0 <= value <= 2 else 0
        except ValueError:
            pass
    return {"modes": {m for m, _n, _h in COMPAT_MODES if mask & (1 << (m - 1))}, "aspect": aspect}


def save_game_settings(root, game_id, modes, aspect):
    """Write compatibility modes and the picture-shape override, keeping every other line."""
    items = read_game_cfg(root, game_id)
    cfg = dict(items)

    def put(key, value):
        for item in items:
            if item[0] == key:
                item[1] = str(value)
                return
        items.append([key, str(value)])

    def drop(key):
        items[:] = [item for item in items if item[0] != key]

    if "CfgVersion" not in cfg:
        items.insert(0, ["CfgVersion", "1"])
    try:
        old = int(cfg.get("$Compatibility", "0"))
    except ValueError:
        old = 0
    mask = (old & ~0x3F) | sum(1 << (m - 1) for m in modes)
    if mask:
        put("$Compatibility", mask)
    else:
        drop("$Compatibility")
    if aspect:
        # OPL switches language, picture shape and video output together; 8 and 2 mean
        # "whatever the console is set to" for the two that are not being changed
        put("$CustomLanguageSource", 1)
        put("$OSDSettingsEnable", 1)
        put("$CustomLanguageValue", cfg.get("$CustomLanguageValue", "8"))
        put("$OSDAspectRatio", aspect - 1)
        put("$OSDVideoMode", cfg.get("$OSDVideoMode", "2"))
    else:
        for key in ("$OSDSettingsEnable", "$OSDAspectRatio"):
            drop(key)
        if dict(items).get("$CustomLanguageValue") == "8" and dict(items).get("$OSDVideoMode") == "2":
            for key in ("$CustomLanguageSource", "$CustomLanguageValue", "$OSDVideoMode"):
                drop(key)
    put("$ConfigSource", 1)                             # 1 = set by the user
    path = cfg_path(root, game_id)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="latin-1", newline="") as f:
        f.write("".join(f"{k}={v}\r\n" for k, v in items))
    return path


# --------------------------------------------------------------------------
# extra artwork
# --------------------------------------------------------------------------
# Public OPL artwork collection: one folder per game ID
ART_URL = "https://raw.githubusercontent.com/Luden02/psx-ps2-opl-art-database/main/PS2/{id}/{name}"
# name in the collection -> name OPL looks for
EXTRA_ART = (
    ("{id}_BG_00.png", "{id}_BG.png", "background"),
    ("{id}_SCR_00.png", "{id}_SCR.png", "screenshot"),
    ("{id}_SCR_01.png", "{id}_SCR2.png", "second screenshot"),
    ("{id}_ICO.png", "{id}_ICO.png", "disc"),
    ("{id}_LGO.png", "{id}_LGO.png", "logo"),
    ("{id}_LAB.png", "{id}_LAB.png", "spine"),
    ("{id}_COV2.png", "{id}_COV2.png", "back cover"),
)


def fetch_extra_art(root, game_id):
    """Download the extra pictures for one game into ART\\. Returns (added, already there)."""
    art = os.path.join(root, "ART")
    os.makedirs(art, exist_ok=True)
    added = have = 0
    for source, wanted, _what in EXTRA_ART:
        dest = os.path.join(art, wanted.format(id=game_id))
        if os.path.exists(dest) or os.path.exists(dest[:-4] + ".jpg"):
            have += 1
            continue
        url = ART_URL.format(id=game_id, name=source.format(id=game_id))
        req = urllib.request.Request(url, headers={"User-Agent": "PS2Loader"})
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                data = r.read()
        except urllib.error.HTTPError as e:
            if e.code == 404:
                continue
            raise
        if data[:8] != b"\x89PNG\r\n\x1a\n":
            continue
        with open(dest, "wb") as f:
            f.write(data)
        added += 1
    return added, have


# --------------------------------------------------------------------------
# memory card backup (read only)
# --------------------------------------------------------------------------
def backup_memcard(make_device, dest_dir, slot=0, on_progress=None, cancel=None):
    """Copy a whole PS2 memory card to a file. make_device(export name) must return an
    object with read(offset, length), size and close(). Returns (path, size)."""
    dev = make_device(f"mc{slot}")
    try:
        size = dev.size
        if not 1 << 20 <= size <= 1 << 30:
            raise ExtraError(f"the PS2 reports an unlikely memory card size ({size} bytes)")
        os.makedirs(dest_dir, exist_ok=True)
        path = os.path.join(dest_dir, time.strftime(f"memory-card-{slot + 1}-%Y%m%d-%H%M%S.bin"))
        part = path + ".part"
        try:
            with open(part, "wb") as f:
                pos, step = 0, 16 * 1024
                while pos < size:
                    if _cancelled(cancel):
                        raise ExtraError("cancelled")
                    n = min(step, size - pos)
                    f.write(dev.read(pos, n))
                    pos += n
                    if on_progress:
                        on_progress(pos * 100 / size)
            if os.path.getsize(part) != size:
                raise ExtraError("the copy is not the size of the card")
            with open(part, "rb") as f:
                if not any(f.read(1 << 20)):
                    raise ExtraError("the card read back as completely empty - not keeping that copy")
            os.replace(part, path)
        finally:
            if os.path.exists(part):
                os.remove(part)
        return path, size
    finally:
        dev.close()


# --------------------------------------------------------------------------
# cheats and virtual memory card: the per-game switches in CFG\<ID>.cfg
# --------------------------------------------------------------------------
def _write_cfg(root, game_id, items):
    if "CfgVersion" not in dict(items):
        items.insert(0, ["CfgVersion", "1"])
    items[:] = [i for i in items if i[0] != "$ConfigSource"] + [["$ConfigSource", "1"]]
    path = cfg_path(root, game_id)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="latin-1", newline="") as f:
        f.write("".join(f"{k}={v}\r\n" for k, v in items))
    return path


def _set_keys(root, game_id, values):
    """values: {key: text, or None to remove}. Other lines are kept."""
    items = read_game_cfg(root, game_id)
    for key, value in values.items():
        items[:] = [i for i in items if i[0] != key]
        if value is not None:
            items.append([key, str(value)])
    return _write_cfg(root, game_id, items)


def cheats_enabled(root, game_id):
    cfg = dict(read_game_cfg(root, game_id))
    return cfg.get("$CheatsSource") == "1" and cfg.get("$EnableCheat") == "1"


def set_cheats(root, game_id, on):
    """Per-game 'use the cheat file' switch (OPL: Cheat Settings > per game > on, auto-select)."""
    if on:
        return _set_keys(root, game_id, {"$CheatsSource": 1, "$EnableCheat": 1, "$CheatMode": None})
    return _set_keys(root, game_id, {"$CheatsSource": None, "$EnableCheat": None, "$CheatMode": None})


VMC_KB = 8 * 1024                         # same as a real 8 MB card
MC_MAGIC = b"Sony PS2 Memory Card Format "


def vmc_name(game_id):
    return f"{game_id}_0"                 # the name OPL itself suggests for slot 1


def vmc_path(root, name):
    return os.path.join(root, "VMC", name + ".bin")


def vmc_of(root, game_id):
    """Name of the virtual card this game uses in slot 1, or ''."""
    return dict(read_game_cfg(root, game_id)).get("$VMC_0", "")


def format_vmc(size_kb=VMC_KB, blocksize=16, when=None):
    """An empty, formatted PS2 memory card image, laid out exactly as OPL's own
    card maker does it (modules/vmc/genvmc: vmc_mcformat)."""
    cluster_size, pages_per_cluster = 1024, 2
    clusters_per_block = blocksize // pages_per_cluster
    clusters_per_card = size_kb * 1024 // cluster_size
    fat_per_cluster = cluster_size // 4
    image = bytearray(b"\xff" * (clusters_per_card * cluster_size))

    def put(cluster, data):
        image[cluster * cluster_size:cluster * cluster_size + len(data)] = data

    fat_length = ((clusters_per_card << 2) - 1) // cluster_size + 1
    ifc_length = ((fat_length << 2) - 1) // cluster_size + 1
    if ifc_length > 32:
        ifc_length, fat_length = 32, fat_per_cluster << 5
    ifc_list = [0xFFFFFFFF] * 32
    i = blocksize // 2
    for j in range(ifc_length):
        ifc_list[j] = i
        i += 1
    fat_index = i
    ifc = bytearray(ifc_length * cluster_size)
    for j in range(fat_length):
        struct.pack_into("<I", ifc, j * 4, i)
        i += 1
    for z in range(ifc_length):
        put(ifc_list[z], ifc[z * cluster_size:(z + 1) * cluster_size])
    alloc_offset = i
    blocks = clusters_per_card // clusters_per_block
    backup1, backup2 = blocks - 1, blocks - 2
    max_alloc = (clusters_per_card // 1000) * 1000 + 1          # the source's fixed-point /1000*1000+1
    limit = (blocks - 2) * clusters_per_block
    j, z, first = alloc_offset, 0, True
    while j < limit:
        fc = bytearray(cluster_size)
        count = min(limit - j, fat_per_cluster)
        for b in range(count):
            struct.pack_into("<I", fc, b * 4, 0x7FFFFFFF)       # free cluster
        if first:
            struct.pack_into("<I", fc, 0, 0xFFFFFFFF)           # the root folder's one cluster
            first = False
        z += count
        put(fat_index, fc)
        fat_index += 1
        j += fat_per_cluster
    alloc_end = limit - alloc_offset

    t = time.localtime(when)
    stamp = struct.pack("<BBBBBBH", 0, t.tm_sec, t.tm_min, t.tm_hour, t.tm_mday, t.tm_mon, t.tm_year)

    def entry(mode, name):
        e = bytearray(512)
        struct.pack_into("<HHI", e, 0, mode, 0, 2)              # mode, unused, 2 entries
        e[8:16] = stamp                                         # created
        struct.pack_into("<II", e, 16, 0, 0)                    # cluster, dir entry
        e[24:32] = stamp                                        # modified
        e[0x40:0x40 + len(name)] = name
        return e
    put(alloc_offset, entry(0x8427, b".") + entry(0xA426, b".."))

    sb = bytearray(b"\xff" * cluster_size)
    head = bytearray(384)
    head[0:28] = MC_MAGIC
    head[28:35] = b"1.2.0.0"
    struct.pack_into("<hHHH", head, 40, cluster_size // pages_per_cluster, pages_per_cluster, blocksize, 0)
    struct.pack_into("<IIIIII", head, 48, clusters_per_card, alloc_offset, alloc_end, 0, backup1, backup2)
    struct.pack_into("<32I", head, 80, *ifc_list)
    struct.pack_into("<32i", head, 208, *([-1] * 32))           # no bad blocks
    struct.pack_into("<BBH", head, 336, 2, 0x2B, 0)             # PS2 card, flags
    struct.pack_into("<IIIiIIIIIIi", head, 340, cluster_size, fat_per_cluster, clusters_per_block,
                     1, 0, 0, 0, max_alloc, 0, 0, -1)
    sb[0:384] = head
    put(0, sb)
    return bytes(image)


def check_card_image(data):
    """Sanity-check a memory card image (a virtual card or a backup). Returns a short
    description; raises ExtraError when it is not a formatted PS2 card."""
    if data[:28] != MC_MAGIC:
        raise ExtraError("this is not a PS2 memory card image (the card's signature is missing)")
    page, ppc, ppb = struct.unpack_from("<hHH", data, 40)
    clusters, alloc_offset, alloc_end, rootdir = struct.unpack_from("<IIII", data, 48)
    if page != 512 or ppc not in (1, 2) or ppb < 1 or clusters * page * ppc != len(data):
        raise ExtraError("the memory card image has an unexpected layout or size")
    cluster = page * ppc
    root_at = (alloc_offset + rootdir) * cluster
    if root_at + 1024 > len(data):
        raise ExtraError("the memory card image's folder list is out of range")
    mode, _u, count = struct.unpack_from("<HHI", data, root_at)
    if not mode & 0x8000 or not mode & 0x20 or data[root_at + 0x40:root_at + 0x42] != b".\0":
        raise ExtraError("the memory card image's main folder is damaged")
    return f"{len(data) // (1024 * 1024)} MB card, {max(count - 2, 0)} save folder(s)"


def set_vmc(root, game_id, on):
    """Give a game its own virtual memory card for slot 1 (made if missing), or stop
    using it (the card file is kept). Returns the card's path or None."""
    if not on:
        _set_keys(root, game_id, {"$VMC_0": None})
        return None
    name = vmc_of(root, game_id) or vmc_name(game_id)
    path = vmc_path(root, name)
    if not os.path.exists(path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        data = format_vmc()
        check_card_image(data)
        with open(path + ".part", "wb") as f:
            f.write(data)
        os.replace(path + ".part", path)
    _set_keys(root, game_id, {"$VMC_0": name})
    return path


# --------------------------------------------------------------------------
# memory card restore
# --------------------------------------------------------------------------
def _read_card(dev, on_progress, cancel, share=1.0, base=0.0):
    size, step, out = dev.size, 16 * 1024, bytearray()
    while len(out) < size:
        if _cancelled(cancel):
            raise ExtraError("cancelled - nothing was written to the card")
        out += dev.read(len(out), min(step, size - len(out)))
        if on_progress:
            on_progress(base + len(out) * 100 * share / size)
    return bytes(out)


def restore_memcard(make_device, image_path, dest_dir, slot=0, on_progress=None, cancel=None, log=None):
    """Write a memory card backup back to the card in the PS2.

    Order: check the backup file; read the whole card as it is now and keep that as
    a safety copy; write only the blocks that differ; read everything back and
    compare. Returns (blocks written, safety copy path)."""
    log = log or (lambda t: None)
    with open(image_path, "rb") as f:
        image = f.read()
    about = check_card_image(image)
    dev = make_device(f"mc{slot}")
    try:
        if dev.size != len(image):
            raise ExtraError(f"the backup is {len(image)} bytes but the card in the PS2 is {dev.size} "
                             "bytes - it is from a different size of card, so nothing was written")
        log(f"memory card: backup file is good ({about}). Reading the card as it is now...")
        current = _read_card(dev, on_progress, cancel, share=0.4)
        if not any(current):
            raise ExtraError("the card read back as completely empty - not trusting that, nothing was written")
        os.makedirs(dest_dir, exist_ok=True)
        stem = os.path.join(dest_dir, time.strftime(f"memory-card-{slot + 1}-before-restore-%Y%m%d-%H%M%S"))
        safety, n = stem + ".bin", 1
        while os.path.exists(safety):                   # never overwrite an earlier safety copy
            n += 1
            safety = f"{stem}-{n}.bin"
        with open(safety, "xb") as f:
            f.write(current)
        log(f"memory card: safety copy of the card as it was: {safety}")
        if current[:28] == MC_MAGIC and current[40:52] != image[40:52]:
            raise ExtraError("the backup is from a card with a different layout - nothing was written")
        # the card is flash: it is erased and rewritten a whole block at a time
        page, _ppc, ppb = struct.unpack_from("<hHH", image, 40)
        block = page * ppb
        todo = [off for off in range(0, len(image), block) if current[off:off + block] != image[off:off + block]]
        if not todo:
            return 0, safety
        log(f"memory card: writing {len(todo)} changed block(s) of {len(image) // block}...")
        for n, off in enumerate(todo, 1):
            # no cancel from here on: a half-restored card is worse than a finished one
            dev.write(off, image[off:off + block])
            if on_progress:
                on_progress(40 + n * 40 / len(todo))
        dev.flush()
        bad = []
        for n, off in enumerate(todo, 1):
            if dev.read(off, block) != image[off:off + block]:
                bad.append(off)
            if on_progress:
                on_progress(80 + n * 20 / len(todo))
        for off in bad:                                 # one more try for anything that did not stick
            dev.write(off, image[off:off + block])
        if bad:
            dev.flush()
            bad = [off for off in bad if dev.read(off, block) != image[off:off + block]]
        if bad:
            raise ExtraError(f"{len(bad)} block(s) of the card did not read back as written. The card is now "
                             f"part old, part new. Restore the safety copy to put it back as it was:\n{safety}")
        return len(todo), safety
    finally:
        dev.close()
