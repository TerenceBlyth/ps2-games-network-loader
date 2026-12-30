"""PlayStation 1 games for the PS2's PS1 player (POPStarter), played over the network.

A PS1 disc image (.cue + .bin, or a lone .bin/.img) is converted to the .VCD
format POPStarter reads and filed in the POPS folder of the games folder. The
conversion follows the CUE2POPS tool: a 1 MB header holding the disc's track
list, then the disc's raw sectors.

POPStarter itself and the PS1 emulator file it needs are not part of this
program; pops_status() says which of them are in place.
"""
import os
import re
import shutil
import struct
import subprocess
import tempfile
import unicodedata
import zipfile
import zlib

SECTOR = 2352
HEADER = 0x100000
SYNC = b"\x00" + b"\xff" * 10 + b"\x00"
POPS_DIR = "POPS"
PAK = "POPS_IOX.PAK"
STARTER = "POPSTARTER.ELF"
MODULES = ("poweroff.irx", "ps2dev9.irx", "smsutils.irx", "ps2ip.irx", "ps2smap.irx", "smbman.irx")
CARD_DIR = "For the memory card"          # inside POPS: the POPSTARTER folder to copy to the card
PS1_ID_RE = re.compile(r"([A-Z]{4})[_-]?(\d{3})\.?(\d{2})")
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
NAME_MAX = 32


class Ps1Error(Exception):
    pass


def _bcd(n):
    return (n // 10) * 16 + n % 10


def _msf(frames):
    return _bcd(frames // 4500), _bcd(frames // 75 % 60), _bcd(frames % 75)


def _frames(text):
    m, s, f = (int(x) for x in text.split(":"))
    return (m * 60 + s) * 75 + f


def parse_cue(path):
    """Read a cue sheet. Returns {"files": [bin paths], "tracks": [{number, audio, index0, index1}],
    "pregaps": n, "postgaps": n}; track positions are in sectors from the start of the joined files."""
    folder = os.path.dirname(os.path.abspath(path))
    with open(path, "r", encoding="utf-8-sig", errors="replace") as f:
        lines = f.read().splitlines()
    files, tracks, base, pregaps, postgaps = [], [], 0, 0, 0
    first_mode = None
    for line in lines:
        words = line.strip()
        m = re.match(r'FILE\s+"?(.+?)"?\s+(\w+)\s*$', words, re.I)
        if m:
            if m.group(2).upper() != "BINARY":
                raise Ps1Error("this disc image keeps its music as separate sound files, which cannot be "
                               "converted - a .cue with .bin files is needed")
            name = os.path.join(folder, os.path.basename(m.group(1).replace("\\", "/")))
            if not os.path.exists(name):
                raise Ps1Error(f"the cue sheet names a file that is not there: {os.path.basename(name)}")
            if files:
                base += os.path.getsize(files[-1]) // SECTOR
            files.append(name)
            continue
        m = re.match(r"TRACK\s+(\d+)\s+(\S+)", words, re.I)
        if m:
            mode = m.group(2).upper()
            if first_mode is None:
                first_mode = mode
            tracks.append({"number": int(m.group(1)), "audio": mode == "AUDIO", "index0": None,
                           "index1": None})
            continue
        m = re.match(r"INDEX\s+(\d+)\s+(\d+:\d+:\d+)", words, re.I)
        if m and tracks:
            key = {0: "index0", 1: "index1"}.get(int(m.group(1)))
            if key:
                tracks[-1][key] = base + _frames(m.group(2))
            continue
        if re.match(r"PREGAP\s", words, re.I):
            pregaps += 1
        elif re.match(r"POSTGAP\s", words, re.I):
            postgaps += 1
    if not files or not tracks:
        raise Ps1Error("the cue sheet lists no disc image")
    if first_mode != "MODE2/2352":
        raise Ps1Error(f"this is not a PlayStation 1 disc image (its first track is {first_mode}, "
                       "a PS1 disc is MODE2/2352)")
    if any(t["index1"] is None for t in tracks) or len(tracks) > 99:
        raise Ps1Error("the cue sheet is incomplete")
    return {"files": files, "tracks": tracks, "pregaps": pregaps, "postgaps": postgaps}


def describe(path):
    """Layout of a disc image given as a .cue, or as a lone raw image (.bin/.img)."""
    if path.lower().endswith(".cue"):
        disc = parse_cue(path)
    else:
        disc = {"files": [path], "tracks": [{"number": 1, "audio": False, "index0": None, "index1": 0}],
                "pregaps": 0, "postgaps": 0}
    with open(disc["files"][0], "rb") as f:
        if f.read(12) != SYNC:
            raise Ps1Error("this is not a raw PlayStation 1 disc image (2352-byte sectors). "
                           "Use the .cue + .bin form of the game.")
    disc["size"] = sum(os.path.getsize(p) for p in disc["files"])
    if disc["size"] % SECTOR or disc["size"] > 900 * 1024 * 1024:
        raise Ps1Error("the disc image has an unexpected size for a CD")
    return disc


def build_header(disc):
    """The 1 MB VCD header for a disc layout from describe()."""
    head = bytearray(HEADER)
    tracks = disc["tracks"]
    last_type = 0x01 if tracks[-1]["audio"] else 0x41
    head[0], head[2], head[7], head[8] = 0x41, 0xA0, 0x01, 0x20
    head[10], head[12], head[17] = last_type, 0xA1, _bcd(tracks[-1]["number"])
    head[20], head[22] = last_type, 0xA2
    # a dump with one PREGAP line and no POSTGAP has the 2-second gap before the first
    # music track left out; it is put back (in the data and in the track positions)
    fix = disc["pregaps"] == 1 and disc["postgaps"] == 0
    for i, t in enumerate(tracks):
        at = 30 + i * 10
        head[at] = 0x01 if t["audio"] else 0x41
        head[at + 2] = _bcd(t["number"])
        first = t["index1"] if t["index0"] is None else t["index0"]
        shift = 150 + (150 if fix else 0)
        head[at + 3:at + 6] = bytes(_msf(first + (shift if i else 0)))
        head[at + 7:at + 10] = bytes(_msf(t["index1"] + (shift if i else 150)))
    sectors = disc["size"] // SECTOR + 150 * (disc["pregaps"] + disc["postgaps"])
    head[27:30] = bytes(_msf(sectors + 150))
    struct.pack_into("<II", head, 1032, sectors, sectors)
    head[1024:1028] = b"\x6b\x48\x6e\x20"
    gap_at = None
    if fix:
        audio = next((t for t in tracks if t["audio"]), None)
        if audio:
            gap_at = (audio["index1"] if audio["index0"] is None else audio["index0"]) * SECTOR
    return bytes(head), gap_at


def game_id(bin_path, offset=0):
    """The PS1 game's ID ('SLUS_005.94') read from a disc image (offset: where the disc
    starts in the file - 1 MB for a VCD), or ''."""
    def sector(f, n):
        f.seek(offset + n * SECTOR + 24)
        return f.read(2048)
    try:
        with open(bin_path, "rb") as f:
            pvd = sector(f, 16)
            if pvd[1:6] != b"CD001":
                return ""
            lba, size = struct.unpack_from("<I", pvd, 158)[0], struct.unpack_from("<I", pvd, 166)[0]
            data = b"".join(sector(f, lba + i) for i in range(min(-(-size // 2048), 8)))
            pos = 0
            while pos < len(data):
                length = data[pos]
                if length == 0:                              # records do not cross sectors
                    pos = (pos // 2048 + 1) * 2048
                    continue
                name = data[pos + 33:pos + 33 + data[pos + 32]].decode("ascii", "replace")
                if name.split(";")[0].upper() == "SYSTEM.CNF":
                    at, n = struct.unpack_from("<I", data, pos + 2)[0], struct.unpack_from("<I", data, pos + 10)[0]
                    text = sector(f, at)[:min(n, 2048)].decode("ascii", "replace")
                    m = re.search(r"BOOT\s*=\s*cdrom:\\*\s*([^;\s]+)", text, re.I)
                    if m:
                        found = PS1_ID_RE.search(m.group(1).upper())
                        if found:
                            return f"{found.group(1)}_{found.group(2)}.{found.group(3)}"
                    return ""
                pos += length
    except (OSError, struct.error, IndexError):
        pass
    return ""


def clean_title(filename):
    """A plain, short title from a file name; '(Disc 2)' is kept, '(USA)' and the like are not."""
    title = os.path.splitext(os.path.basename(filename))[0]
    disc = re.search(r"[\(\[]\s*(?:disc|cd)\s*(\d+)[^\)\]]*[\)\]]", title, re.I)
    title = re.sub(r"[\(\[][^\)\]]*[\)\]]", " ", title)
    title = unicodedata.normalize("NFKD", title.replace("_", " ")).encode("ascii", "ignore").decode()
    title = re.sub(r"[^A-Za-z0-9 '&!+,-]", "", title)
    title = re.sub(r"\s+", " ", title).strip(" .-")
    tail = f" Disc {disc.group(1)}" if disc else ""
    return (title[:NAME_MAX - len(tail)].rstrip(" .-") + tail) or "Unknown"


def convert(source, dest, on_progress=None, cancel=None):
    """Write the VCD for a disc image. Returns the disc layout (with 'id')."""
    disc = describe(source)
    head, gap_at = build_header(disc)
    part = dest + ".part"
    total, done = disc["size"], 0
    try:
        with open(part, "wb") as out:
            out.write(head)
            for path in disc["files"]:
                with open(path, "rb") as f:
                    while True:
                        if cancel is not None and cancel.is_set():
                            raise Ps1Error("cancelled")
                        want = 1 << 20
                        if gap_at is not None and done < gap_at:
                            want = min(want, gap_at - done)
                        if gap_at is not None and done == gap_at:
                            out.write(b"\0" * (150 * SECTOR))
                            gap_at = None
                        block = f.read(want)
                        if not block:
                            break
                        out.write(block)
                        done += len(block)
                        if on_progress:
                            on_progress(done * 100 / total)
        if os.path.exists(dest):
            os.remove(dest)
        os.replace(part, dest)
    finally:
        if os.path.exists(part):
            os.remove(part)
    disc["id"] = game_id(disc["files"][0])
    return disc


def vcd_info(path):
    """What a .VCD in the POPS folder holds: (game ID, track count), read back from the file."""
    with open(path, "rb") as f:
        head = f.read(2048)
        f.seek(HEADER)
        ok = f.read(12) == SYNC
    if not ok or head[2] != 0xA0 or head[12] != 0xA1:
        raise Ps1Error("not a PS1 game in VCD form")
    return game_id(path, HEADER), (head[17] >> 4) * 10 + (head[17] & 15)


# --------------------------------------------------------------------------
# library: the POPS folder and the launchers OPL lists under Apps
# --------------------------------------------------------------------------
def pops_folder(root):
    return os.path.join(root, POPS_DIR)


def list_games(root):
    """PS1 games in the POPS folder: list of dicts (title, path, size, launcher)."""
    folder = pops_folder(root)
    games = []
    if os.path.isdir(folder):
        for name in sorted(os.listdir(folder), key=str.lower):
            if name.upper().endswith(".VCD"):
                title = name[:-4]
                full = os.path.join(folder, name)
                cfg = os.path.join(_app_dir(root, title), "title.cfg")
                games.append({"title": title, "path": full, "size": os.path.getsize(full),
                              "name_ok": name_ok(title),
                              "launcher": name_ok(title) and os.path.isfile(cfg) and os.path.getsize(cfg) > 0
                              and os.path.exists(os.path.join(_app_dir(root, title), f"SB.{title}.ELF"))})
    return games


def name_ok(title):
    """True if a PS1 game's name can be given a launcher: plain English letters, digits and
    symbols only (the name is passed to the PS2 inside file names and a settings file)."""
    return bool(title) and all(32 <= ord(ch) < 127 for ch in title)


def _app_dir(root, title):
    plain = re.sub(r"[^A-Za-z0-9]", "", title)
    if len(plain) > 24:
        # a long name is cut short, so it is finished off with a few letters worked out from
        # the whole name: 'Disc 1' and 'Disc 2' of one game must not end up in one folder
        plain = plain[:17] + f"{zlib.crc32(title.encode('utf-8')) & 0xFFFFFFF:07x}"
    return os.path.join(root, "APPS", "PS1_" + plain)


def _write_file(path, data):
    """Write a small file whole: a failure never leaves a half-written or empty one behind."""
    tmp = path + ".tmp"
    try:
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def sync_launchers(root):
    """Make sure every PS1 game has its launcher in APPS (a copy of POPSTARTER.ELF named after
    the game, which is how POPStarter is told what to play), and remove launchers whose game
    has gone. Returns (made, removed). Does nothing while POPSTARTER.ELF is missing.
    A game whose name is not plain English text (see name_ok) gets no launcher."""
    starter = os.path.join(pops_folder(root), STARTER)
    made = removed = 0
    wanted = {}
    for g in list_games(root):
        if g["name_ok"]:
            wanted[os.path.normcase(_app_dir(root, g["title"]))] = g
    apps = os.path.join(root, "APPS")
    if os.path.isdir(apps):
        for name in os.listdir(apps):
            full = os.path.join(apps, name)
            if name.startswith("PS1_") and os.path.isdir(full) and os.path.normcase(full) not in wanted:
                shutil.rmtree(full, ignore_errors=True)
                removed += 1
    if not os.path.exists(starter):
        return made, removed
    for g in wanted.values():
        folder = _app_dir(root, g["title"])
        elf = os.path.join(folder, f"SB.{g['title']}.ELF")
        cfg = os.path.join(folder, "title.cfg")
        text = f"title=PS1 - {g['title']}\r\nboot=SB.{g['title']}.ELF\r\n".encode("ascii")
        if (os.path.exists(cfg) and os.path.exists(elf)
                and os.path.getsize(elf) == os.path.getsize(starter)):
            with open(cfg, "rb") as f:
                if f.read() == text:
                    continue
        os.makedirs(folder, exist_ok=True)
        for old in os.listdir(folder):                  # a launcher left from another game of the same folder
            if old.upper().endswith(".ELF") and old != os.path.basename(elf):
                os.remove(os.path.join(folder, old))
        shutil.copyfile(starter, elf)
        _write_file(cfg, text)
        made += 1
    return made, removed


def extract(archive, dest):
    """Unpack a .zip or .7z into dest. Returns dest."""
    if archive.lower().endswith(".zip"):
        with zipfile.ZipFile(archive) as z:
            for info in z.infolist():
                name = os.path.basename(info.filename)
                if name and not info.is_dir():
                    with z.open(info) as src, open(os.path.join(dest, name), "wb") as out:
                        shutil.copyfileobj(src, out, 1 << 20)
        return dest
    import ps2extras
    tool = ps2extras.find_tool("7zr.exe")
    if not tool:
        raise Ps1Error("tools\\7zr.exe is missing, so .7z files cannot be unpacked")
    r = subprocess.run([tool, "e", "-y", "-o" + dest, archive], capture_output=True, text=True,
                       creationflags=NO_WINDOW)
    if r.returncode:
        raise Ps1Error("could not unpack that file: " + (r.stdout + r.stderr).strip()[-300:])
    return dest


def source_for(path):
    """The file to convert for something the user picked: a .bin/.img that a .cue beside it
    names is converted through that .cue (so music tracks are kept)."""
    if not path.lower().endswith((".bin", ".img")):
        return path
    folder, name = os.path.dirname(os.path.abspath(path)), os.path.basename(path).lower()
    try:
        for entry in sorted(os.listdir(folder)):
            if entry.lower().endswith(".cue"):
                with open(os.path.join(folder, entry), "r", encoding="utf-8-sig", errors="replace") as f:
                    for line in f.read().splitlines():
                        m = re.match(r'FILE\s+"?(.+?)"?\s+(\w+)\s*$', line.strip(), re.I)
                        if m and os.path.basename(m.group(1).replace("\\", "/")).lower() == name:
                            return os.path.join(folder, entry)
    except OSError:
        pass
    return path


def add_game(root, source, title=None, on_progress=None, cancel=None):
    """Convert a PS1 disc image (.cue/.bin/.img, or a .zip/.7z holding one) into the POPS folder.
    Returns {"title", "path", "id", "tracks", "size"}."""
    scratch = None
    try:
        if source.lower().endswith((".zip", ".7z")):
            os.makedirs(pops_folder(root), exist_ok=True)
            scratch = tempfile.mkdtemp(prefix="unpack_", dir=pops_folder(root))
            extract(source, scratch)
            found = sorted(n for n in os.listdir(scratch) if n.lower().endswith(".cue")) or \
                sorted(n for n in os.listdir(scratch) if n.lower().endswith((".bin", ".img")))
            if not found:
                raise Ps1Error("there is no PS1 disc image (.cue/.bin) inside that file")
            title = title or clean_title(source)
            source = os.path.join(scratch, found[0])
        title = title or clean_title(source)
        folder = pops_folder(root)
        os.makedirs(folder, exist_ok=True)
        dest = os.path.join(folder, title + ".VCD")
        if os.path.exists(dest):
            raise Ps1Error(f"'{title}' is already in the PS1 games list")
        disc = convert(source, dest, on_progress, cancel)
        return {"title": title, "path": dest, "id": disc["id"], "tracks": len(disc["tracks"]),
                "size": os.path.getsize(dest)}
    finally:
        if scratch:
            shutil.rmtree(scratch, ignore_errors=True)


def remove_game(root, title):
    path = os.path.join(pops_folder(root), title + ".VCD")
    if os.path.exists(path):
        os.remove(path)
    shutil.rmtree(_app_dir(root, title), ignore_errors=True)


def write_card_files(root, pc_ip, port, share, user, password, ps2_ip):
    """Write the two settings files POPStarter reads from the memory card. Returns their folder."""
    folder = os.path.join(pops_folder(root), CARD_DIR, "POPSTARTER")
    os.makedirs(folder, exist_ok=True)
    gateway = ".".join(ps2_ip.split(".")[:3] + ["1"])
    try:
        smb = f"{pc_ip}:{port} {share}\r\n{user if password else ''}\r\n{password}\r\n".encode("ascii")
        ip = f"{ps2_ip} 255.255.255.0 {gateway}\r\n".encode("ascii")
    except UnicodeEncodeError:
        raise Ps1Error("POPStarter's settings file can only hold plain English letters, digits and "
                       "symbols. Change the game server's user name, password and share name to "
                       "plain ones (no accents or other special letters) and try again.") from None
    _write_file(os.path.join(folder, "SMBCONFIG.DAT"), smb)
    _write_file(os.path.join(folder, "IPCONFIG.DAT"), ip)
    return folder


def pops_status(root):
    """What is in place for PS1 play: {"pak", "starter", "modules": [missing names], "games"}."""
    folder = pops_folder(root)
    card = os.path.join(folder, CARD_DIR, "POPSTARTER")
    have = {n.lower() for n in os.listdir(card)} if os.path.isdir(card) else set()
    return {"pak": os.path.exists(os.path.join(folder, PAK)),
            "starter": os.path.exists(os.path.join(folder, STARTER)),
            "modules": [m for m in MODULES if m not in have],
            "games": len(list_games(root)), "card_folder": card}


def setup_text(root):
    s = pops_status(root)
    tick = lambda ok: "[ OK ]" if ok else "[MISSING]"
    lines = [
        "PS1 games are played by POPStarter, a separate free PS2 program. This program converts",
        "the games and writes the settings; three things have to be fetched by you, once:",
        "",
        f"{tick(s['starter'])}  POPSTARTER.ELF   -> put it in:  {pops_folder(root)}",
        f"{tick(s['pak'])}  POPS_IOX.PAK     -> put it in:  {pops_folder(root)}",
        f"{tick(not s['modules'])}  network modules  -> put them in:  {s['card_folder']}",
    ]
    if s["modules"]:
        lines.append("              still missing: " + ", ".join(s["modules"]))
    lines += [
        "",
        "POPStarter comes from its makers' download page (search: POPStarter). POPS_IOX.PAK is",
        "Sony's PS1 emulator; it is not included with POPStarter or with this program.",
        "",
        "Then copy the whole POPSTARTER folder (it now also holds SMBCONFIG.DAT and IPCONFIG.DAT,",
        "written by this program) onto the PS2 memory card, so the card has  mc0:/POPSTARTER/ .",
        "A USB stick and the PS2's file browser (uLaunchELF / wLaunchELF) do that.",
        "",
        "After that each PS1 game shows in OPL under  Apps  as  'PS1 - <name>'.",
        "",
        f"PS1 games converted so far: {s['games']}",
    ]
    return "\n".join(lines)
