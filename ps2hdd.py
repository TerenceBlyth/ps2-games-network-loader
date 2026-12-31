"""Direct work on a PS2 hard drive: partition table (APA), game headers (HDL)
and files on OPL's settings partition (+OPL, a PFS filesystem).

hdl_dump (see ps2loader.py) installs, renames and extracts games. This module
adds what that tool cannot do:

  * delete a game           - unlink its partitions from the APA chain, the same
                              way hdl_dump's own (not compiled-in) delete does
  * put cover art on +OPL   - the official pfsshell tool edits a local working
                              copy of the partition; only the blocks it changed
                              are then written to the PS2, after saving the old
                              contents to an undo file

Everything talks to a "device" object with  read(offset, length),
write(offset, data), flush()  and  size  (see hdlbridge.NBDBackend/FileBackend).
"""

import ctypes
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import time

SECTOR = 512
HEADER = 1024                         # APA partition header: 2 sectors
APA_MAGIC = b"APA\0"
TYPE_MBR, TYPE_PFS, TYPE_HDL = 0x0001, 0x0100, 0x1337
FLAG_SUB = 0x0001
HDL_INFO = 0x101000                   # HDL game header inside a game's main partition
HDL_MAGIC = 0xDEADFEED
CHUNK = 64 * 1024
OPL_PARTITION = "+OPL"


class HddError(Exception):
    pass


# --------------------------------------------------------------------------
# APA partition table
# --------------------------------------------------------------------------
def apa_checksum(header):
    return sum(struct.unpack_from("<255I", header, 4)) & 0xFFFFFFFF


def read_chain(dev):
    """Walk the partition chain. Every header is checked; any oddity raises."""
    parts, lba, seen = [], 0, set()
    while True:
        if lba in seen or len(parts) > 4096:
            raise HddError("the PS2 drive's partition list loops back on itself")
        seen.add(lba)
        raw = bytearray(dev.read(lba * SECTOR, HEADER))
        if raw[4:8] != APA_MAGIC:
            raise HddError(f"no PS2 partition header at sector {lba} - is this drive PS2-formatted?")
        if struct.unpack_from("<I", raw)[0] != apa_checksum(raw):
            raise HddError(f"partition header at sector {lba} fails its checksum")
        nxt, prev = struct.unpack_from("<II", raw, 8)
        start, length = struct.unpack_from("<II", raw, 0x40)
        ptype, flags, nsub = struct.unpack_from("<HHI", raw, 0x48)
        if start != lba or nsub > 64:
            raise HddError(f"partition header at sector {lba} is inconsistent")
        parts.append({
            "start": start, "length": length, "type": ptype, "flags": flags,
            "id": bytes(raw[0x10:0x30]).split(b"\0")[0].decode("latin-1"),
            "next": nxt, "prev": prev, "main": struct.unpack_from("<I", raw, 0x58)[0],
            "subs": [struct.unpack_from("<II", raw, 0x200 + 8 * i) for i in range(nsub)],
            "raw": raw,
        })
        if nxt == 0:
            break
        lba = nxt
    for i, p in enumerate(parts):
        if p["prev"] != parts[i - 1]["start"]:          # i == 0 wraps to the last one
            raise HddError(f"partition '{p['id']}' has a broken back-link")
    if parts[0]["type"] != TYPE_MBR:
        raise HddError("the first partition is not __mbr")
    return parts


def hdl_game_info(dev, part):
    """Return (startup ID, title) of the game in an HDL main partition, or None."""
    info = dev.read(part["start"] * SECTOR + HDL_INFO, 1024)
    if struct.unpack_from("<I", info)[0] != HDL_MAGIC:
        return None
    title = info[0x08:0xA8].split(b"\0")[0].decode("latin-1")
    startup = info[0xAC:0xE8].split(b"\0")[0].decode("latin-1")
    return startup, title


def list_games(dev, chain=None):
    """Games found by reading the drive directly: list of dicts with the main partition."""
    games = []
    for p in chain or read_chain(dev):
        if p["type"] == TYPE_HDL and not p["flags"] & FLAG_SUB:
            info = hdl_game_info(dev, p)
            if info:
                size = (p["length"] + sum(length for _s, length in p["subs"])) * SECTOR
                games.append({"id": info[0], "title": info[1], "part": p, "space": size})
    return games


def _backup(backup_dir, kind, writes, note):
    """Save what is about to be overwritten, so it can be put back."""
    os.makedirs(backup_dir, exist_ok=True)
    path = os.path.join(backup_dir, time.strftime(f"ps2hdd-%Y%m%d-%H%M%S-{kind}.undo.json"))
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"kind": kind, "note": note, "when": time.strftime("%Y-%m-%d %H:%M:%S"),
                   "blocks": [{"offset": off, "old": old.hex(), "new": new.hex()}
                              for off, old, new in writes]}, f)
    return path


def restore_backup(dev, path):
    """Put back the blocks saved in an undo file. Refuses if the drive has changed since."""
    with open(path, "r", encoding="utf-8") as f:
        saved = json.load(f)
    blocks = [(b["offset"], bytes.fromhex(b["old"]), bytes.fromhex(b["new"])) for b in saved["blocks"]]
    for off, old, new in blocks:
        # every sector must hold what was written or what was there before: a change that
        # was cut off part-way leaves a mix of the two, and that can be put back safely
        now = bytearray()
        while len(now) < len(new):
            now += dev.read(off + len(now), min(CHUNK, len(new) - len(now)))
        if now != new and now != old and any(
                now[i:i + SECTOR] not in (new[i:i + SECTOR], old[i:i + SECTOR])
                for i in range(0, len(new), SECTOR)):
            raise HddError("the PS2 drive has changed since that undo file was made - not restoring")
    for off, old, _new in blocks:
        for pos in range(0, len(old), CHUNK):           # in the same small pieces as the change
            dev.write(off + pos, old[pos:pos + CHUNK])
    dev.flush()
    for off, old, _new in blocks:
        now = bytearray()
        while len(now) < len(old):
            now += dev.read(off + len(now), min(CHUNK, len(old) - len(now)))
        if now != old:
            raise HddError("restore did not read back correctly")
    return len(blocks), saved.get("note", "")


def _apply(dev, writes, what, undo, on_progress=None):
    """Write the new blocks and read them back. If that fails part-way, try to put the
    old contents back, then raise HddError saying whether the drive is as it was."""
    total = sum(len(new) for _o, _old, new in writes) or 1
    done, touched = 0, []
    try:
        for off, old, new in writes:
            touched.append((off, old))                  # before writing: it may stop half-way
            for pos in range(0, len(new), CHUNK):
                dev.write(off + pos, new[pos:pos + CHUNK])
                done += len(new[pos:pos + CHUNK])
                if on_progress:
                    on_progress(done * 100 / total)
        dev.flush()
        for off, _old, new in writes:
            got = bytearray()
            while len(got) < len(new):
                got += dev.read(off + len(got), min(CHUNK, len(new) - len(got)))
            if bytes(got) != new:
                raise HddError("the PS2 drive did not read back what was written")
    except Exception as e:
        try:
            for off, old in reversed(touched):
                for pos in range(0, len(old), CHUNK):
                    dev.write(off + pos, old[pos:pos + CHUNK])
            dev.flush()
            for off, old in touched:
                got = bytearray()
                while len(got) < len(old):
                    got += dev.read(off + len(got), min(CHUNK, len(old) - len(got)))
                if bytes(got) != old:
                    raise HddError("put-back did not read back")
            state = "The drive was put back as it was - nothing has changed."
            try:
                os.remove(undo)                         # there is nothing to undo
            except OSError:
                pass
        except Exception:
            state = ("The drive could NOT be put back and is part old, part new. Reconnect it and "
                     f"use Undo straight away, before anything else (undo file: {undo}).")
        raise HddError(f"{what} stopped part-way ({e}). {state}") from e
    return total


def delete_game(dev, game_id, title, backup_dir):
    """Remove one game from the drive. Returns (bytes freed, undo file path)."""
    chain = read_chain(dev)
    found = [g for g in list_games(dev, chain) if g["id"] == game_id and g["title"] == title]
    if len(found) != 1:
        raise HddError(f"expected exactly one '{title}' ({game_id}) on the drive, found {len(found)}")
    main = found[0]["part"]
    by_start = {p["start"]: p for p in chain}
    doomed = {main["start"]}
    for start, length in main["subs"]:
        sub = by_start.get(start)
        if (sub is None or sub["type"] != TYPE_HDL or not sub["flags"] & FLAG_SUB
                or sub["main"] != main["start"] or sub["length"] != length):
            raise HddError(f"'{title}' has a part at sector {start} that does not belong to it - not deleting")
        doomed.add(start)

    keep = sorted((p for p in chain if p["start"] not in doomed), key=lambda p: p["start"])
    writes = []
    for i, p in enumerate(keep):
        want_prev = keep[i - 1]["start"]
        want_next = keep[i + 1]["start"] if i + 1 < len(keep) else 0
        if (p["prev"], p["next"]) != (want_prev, want_next):
            new = bytearray(p["raw"])
            struct.pack_into("<II", new, 8, want_next, want_prev)
            struct.pack_into("<I", new, 0, apa_checksum(new))
            writes.append((p["start"] * SECTOR, bytes(p["raw"]), bytes(new)))
    if not writes:
        raise HddError("nothing to change - not deleting")
    undo = _backup(backup_dir, "delete", writes, f"deleted {game_id} {title}")
    _apply(dev, writes, f"deleting '{title}'", undo)

    after = read_chain(dev)
    if [p["start"] for p in after] != [p["start"] for p in keep]:
        raise HddError("the partition list did not read back as expected after the delete")
    return sum(by_start[s]["length"] for s in doomed) * SECTOR, undo


# --------------------------------------------------------------------------
# sparse working image (Windows)
# --------------------------------------------------------------------------
FSCTL_SET_SPARSE = 0x000900C4
FSCTL_QUERY_ALLOCATED_RANGES = 0x000940CF


def _ioctl(handle, code, in_buf, out_size=0):
    import msvcrt                                    # noqa: F401  (Windows only)
    from ctypes import wintypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.DeviceIoControl.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
                                    ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
                                    ctypes.c_void_p]
    k32.DeviceIoControl.restype = wintypes.BOOL
    out = ctypes.create_string_buffer(out_size) if out_size else None
    got = wintypes.DWORD(0)
    inp = ctypes.create_string_buffer(in_buf, len(in_buf)) if in_buf else None
    ok = k32.DeviceIoControl(handle, code, inp, len(in_buf) if in_buf else 0,
                             out, out_size, ctypes.byref(got), None)
    if not ok:
        raise HddError(f"Windows refused a disk-image request (error {ctypes.get_last_error()})")
    return out.raw[:got.value] if out else b""


def _os_handle(f):
    import msvcrt
    return msvcrt.get_osfhandle(f.fileno())


def allocated_ranges(path, size):
    """(offset, length) runs of a sparse file that really hold data."""
    runs = []
    with open(path, "rb") as f:
        pos = 0
        while pos < size:
            out_size = 16 * 1024
            try:
                raw = _ioctl(_os_handle(f), FSCTL_QUERY_ALLOCATED_RANGES,
                             struct.pack("<qq", pos, size - pos), out_size)
                more = False
            except HddError:
                if ctypes.get_last_error() != 234:              # ERROR_MORE_DATA
                    raise
                more = True
                raw = b""
            if more:                                            # ask again in smaller steps
                step = max(CHUNK, (size - pos) // 2)
                raw = _ioctl_more(f, pos, step)
                pos_end = pos + step
            else:
                pos_end = size
            for i in range(0, len(raw) - 15, 16):
                runs.append(struct.unpack_from("<qq", raw, i))
            pos = pos_end
    return runs


def _ioctl_more(f, pos, step):
    """Query a sub-range, halving it while the answer does not fit."""
    while True:
        try:
            return _ioctl(_os_handle(f), FSCTL_QUERY_ALLOCATED_RANGES, struct.pack("<qq", pos, step), 64 * 1024)
        except HddError:
            if ctypes.get_last_error() != 234 or step <= CHUNK:
                raise
            step //= 2


# --------------------------------------------------------------------------
# files on the +OPL partition, through pfsshell on a local working copy
# --------------------------------------------------------------------------
def find_tool(name):
    here = os.path.dirname(os.path.abspath(sys.executable if getattr(sys, "frozen", False) else __file__))
    for base in (getattr(sys, "_MEIPASS", None), here):
        if base:
            path = os.path.join(base, "tools", name)
            if os.path.exists(path):
                return path
    return None


class OplPartition:
    """A local working copy of the PS2's +OPL partition that pfsshell can edit.

    with OplPartition(dev, log) as opl:
        opl.listdir("ART")
        opl.put("ART", {"SLUS_123.45_COV.jpg": r"C:\\...\\file.jpg"})
        opl.commit(backup_dir)            # writes only the changed blocks to the PS2
    """
    IMAGE = "ps2hdd.img"

    def __init__(self, dev, log=None, on_progress=None, partition=OPL_PARTITION):
        self.dev, self.log, self.on_progress = dev, log or (lambda t: None), on_progress
        self.partition = partition
        self.tool = find_tool("pfsshell.exe")
        if not self.tool or not find_tool("libps2hdd.dll"):
            raise HddError("tools\\pfsshell.exe (and libps2hdd.dll) are missing next to the program")
        self.work = None
        self.regions = []                 # (offset, pristine bytes)

    def __enter__(self):
        chain = read_chain(self.dev)
        target = [p for p in chain if p["id"] == self.partition and p["type"] == TYPE_PFS
                  and not p["flags"] & FLAG_SUB]
        if len(target) != 1:
            raise HddError(f"the PS2 drive has no {self.partition} partition "
                           "(OPL makes it when it saves its settings to the hard drive)")
        main = target[0]
        wanted = []                       # (offset, length) to copy from the PS2
        for p in chain:
            if p is main:
                wanted.append((p["start"] * SECTOR, p["length"] * SECTOR))
            elif p["type"] == TYPE_MBR:
                wanted.append((0, min(p["length"] * SECTOR, 1 << 20)))
            elif p["main"] == main["start"] and p["flags"] & FLAG_SUB and p["type"] == TYPE_PFS:
                wanted.append((p["start"] * SECTOR, p["length"] * SECTOR))
            else:
                wanted.append((p["start"] * SECTOR, 4096))
        total = sum(length for _o, length in wanted)
        self.log(f"reading the PS2's {self.partition} settings area ({total / 2**20:.0f} MB)...")

        # a folder without spaces in its path: pfsshell splits its commands on spaces
        self.work = tempfile.mkdtemp(prefix="ps2opl_")
        for name in ("pfsshell.exe", "libps2hdd.dll"):
            shutil.copy2(find_tool(name), os.path.join(self.work, name))
        image = os.path.join(self.work, self.IMAGE)
        done = 0
        with open(image, "wb") as f:
            _ioctl(_os_handle(f), FSCTL_SET_SPARSE, b"")
            # not truncate(): the C runtime extends a file by writing zeros, which
            # would really use the whole drive's size on disk. Writing the last
            # byte of a sparse file leaves everything before it unallocated.
            f.seek(self.dev.size - 1)
            f.write(b"\0")
            for off, length in wanted:
                buf = bytearray()
                while len(buf) < length:
                    n = min(CHUNK, length - len(buf))
                    buf += self.dev.read(off + len(buf), n)
                    done += n
                    if self.on_progress:
                        self.on_progress(done * 100 / total)
                f.seek(off)
                f.write(buf)
                self.regions.append((off, bytes(buf)))
        return self

    def __exit__(self, *exc):
        if self.work:
            shutil.rmtree(self.work, ignore_errors=True)
            self.work = None

    # ---- pfsshell ----
    def _shell(self, commands):
        script = "\n".join([f"device {self.IMAGE}", f"mount {self.partition}"] + commands
                           + ["umount", "exit", ""])
        r = subprocess.run([os.path.join(self.work, "pfsshell.exe")], input=script, cwd=self.work,
                           env=dict(os.environ, __COMPAT_LAYER="RunAsInvoker"),
                           capture_output=True, text=True, timeout=300,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return r.stdout + r.stderr

    def listdir(self, folder=""):
        """Names (and sizes where shown) in a folder of the partition; None if it is missing."""
        out = self._shell(([f"cd {folder}"] if folder else []) + ["ls -l"])
        if folder and ("No such" in out or "not found" in out.lower() or "cd:" in out.lower()):
            return None
        entries = {}
        for line in out.splitlines():
            parts = line.split()
            # "-rw-rw-rw-      14456  2026-12-29 17:40  NAME"   (folders end in /)
            if len(parts) >= 5 and len(parts[0]) == 10 and parts[0][0] in "-d" and parts[1].isdigit():
                name = line.split(None, 4)[4].strip().rstrip("/")
                if name not in (".", "..", ""):
                    entries[name] = (parts[0][0] == "d", int(parts[1]))
        return entries

    def put(self, folder, files):
        """Copy local files into a folder of the partition (made if missing).
        files: {name on the PS2: local path}. Returns pfsshell's output."""
        existing = self.listdir(folder)
        commands = []
        if existing is None:
            parts = folder.split("/")
            for depth in range(1, len(parts) + 1):          # make each missing level in turn
                if self.listdir("/".join(parts[:depth])) is None:
                    go = [f"cd {'/'.join(parts[:depth - 1])}"] if depth > 1 else []
                    self._shell(go + [f"mkdir {parts[depth - 1]}"])
            existing = self.listdir(folder)
            if existing is None:
                raise HddError(f"could not make the folder {folder} on the working copy")
        if folder:                                      # "" is the top folder
            commands.append(f"cd {folder}")
        for name, src in files.items():
            if " " in name:
                raise HddError(f"file name with a space cannot be sent: {name}")
            shutil.copyfile(src, os.path.join(self.work, name))
            if name in existing:
                commands.append(f"rm {name}")
            commands.append(f"put {name}")
        out = self._shell(commands)
        after = self.listdir(folder) or {}
        for name, src in files.items():
            if name not in after or after[name][1] != os.path.getsize(src):
                raise HddError(f"'{name}' did not arrive in {folder} on the working copy:\n{out[-400:]}")
            os.remove(os.path.join(self.work, name))
        return out

    def get(self, folder, name):
        """Contents of one file in the partition, or None if it is not there."""
        target = os.path.join(self.work, name)
        if os.path.exists(target):
            os.remove(target)
        self._shell(([f"cd {folder}"] if folder else []) + [f"get {name}"])
        try:
            with open(target, "rb") as f:
                return f.read()
        except OSError:
            return None
        finally:
            if os.path.exists(target):
                os.remove(target)

    # ---- back to the PS2 ----
    def changes(self):
        """Blocks pfsshell changed: list of (offset, old bytes, new bytes)."""
        image = os.path.join(self.work, self.IMAGE)
        covered = [(off, off + len(data)) for off, data in self.regions]
        for off, length in allocated_ranges(image, self.dev.size):
            lo, hi = off, off + length
            # NTFS allocates sparse files in 64 KB units, so allow that much slack
            if not any(a - CHUNK <= lo and hi <= b + CHUNK for a, b in covered):
                with open(image, "rb") as f:
                    f.seek(lo)
                    left = length
                    while left > 0:
                        piece = f.read(min(left, 1 << 20))
                        if not piece:
                            break
                        if any(piece):
                            raise HddError("the PFS tool wrote outside the area that was copied "
                                           "from the PS2 - nothing was sent to the PS2")
                        left -= len(piece)
        out = []
        block = 4096
        with open(image, "rb") as f:
            for off, old in self.regions:
                f.seek(off)
                new = f.read(len(old))
                pos = 0
                while pos < len(old):
                    if old[pos:pos + block] != new[pos:pos + block]:
                        end = pos + block
                        while end < len(old) and old[end:end + block] != new[end:end + block]:
                            end += block
                        end = min(end, len(old))
                        out.append((off + pos, old[pos:end], new[pos:end]))
                        pos = end
                    else:
                        pos += block
        return out

    def commit(self, backup_dir, note):
        """Write the changed blocks to the PS2. Returns (bytes written, undo file or None)."""
        writes = self.changes()
        if not writes:
            return 0, None
        undo = _backup(backup_dir, "opl", writes, note)
        total = _apply(self.dev, writes, f"writing to {self.partition}", undo, self.on_progress)
        return total, undo
