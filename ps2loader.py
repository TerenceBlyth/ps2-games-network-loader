"""PS2 Games Network Loader

Serves PS2 .iso games from this PC to Open PS2 Loader (OPL) on the console.

OPL is a network *client*: nothing is pushed to the PS2. Games sit in a folder
on the PC laid out the way OPL expects (CD\\, DVD\\, ART\\, CFG\\, VMC\\ ...) and
the PS2 reads them over the network while you play. This tool:

  * reads the game ID (e.g. SLUS_203.12) out of each ISO,
  * puts the ISO in CD\\ or DVD\\ named  <ID>.<Title>.iso  (works on every OPL),
  * runs its own small file server for OPL (see smb1server.py) - current
    Windows no longer accepts the old-style logins OPL makes, so Windows' own
    file sharing cannot be used,
  * adds the one firewall rule the PS2 needs,
  * shows the exact values to type into OPL's Network Settings screen.

The program must be running while you play.

It can also copy games onto the PS2's internal hard drive ("Send to PS2 HDD"):
start OPL's NBD server on the console, and the official hdl_dump tool
(tools\\hdl_dump.exe) installs the game through hdlbridge.py. ps2hdd.py adds
deleting games and putting cover art on the drive.

GUI:  python ps2loader.py
CLI:  python ps2loader.py list | add <iso...> | serve | check | setup | undo
                          | art | names [--apply]
                          | hdd | send <game-id...> [--check] | hdd-covers
                          | hdd-undo <undo file> | unpack | memcard
                          | verify [game-id...] | dupes | info <game-id>

PS1 games (ps2ps1.py), memory card saves (ps2mc.py), apps, themes, library
backup, play history and the printable list (ps2more.py) are in the window only.
"""

import base64
import ctypes
import hashlib
import json
import math
import os
import queue
import re
import secrets
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import urllib.error
import urllib.request
import zipfile

import hdlbridge
import ps2burn
import ps2cheats
import ps2compat
import ps2drive
import ps2drivecheck
import ps2emu
import ps2errors
import ps2extras
import ps2fill
import ps2hdd
import ps2info
import ps2look
import ps2mc
import ps2oplupd
import ps2paths
import ps2pfs
import ps2more
import ps2ps1
import ps2rip
import ps2saves
import ps2tools
import ps2usb
import smb1server

from ps2paths import APP_DIR
CONFIG_PATH = os.path.join(APP_DIR, "ps2loader.json")
OPL_DIRS = ("CD", "DVD", "ART", "CFG", "CHT", "VMC", "THM", "LNG", "APPS")
FIREWALL_RULE = "PS2Loader-Server-In"
OLD_FIREWALL_RULE = "PS2OPL-SMB-In"      # from the earlier Windows-share approach
SECTOR = 2048
CD_MAX_BYTES = 750 * 1024 * 1024      # anything bigger is DVD media
NAME_MAX = 32                         # OPL title limit in <ID>.<Title>.iso
VERSION = "1.0.7"

GAME_ID_RE = re.compile(r"[A-Z]{4}_\d{3}\.\d{2}")
OLD_FORMAT_RE = re.compile(r"^([A-Z]{4}_\d{3}\.\d{2})\.(.+)\.(?:iso|zso)$", re.I)
GAME_EXT = (".iso", ".zso")           # .zso = compressed ISO, which recent OPL can play

DEFAULTS = {
    "library": r"C:\PS2SMB",
    "ps2_ip": "10.0.0.180",
    "share": "PS2SMB",
    "user": "ps2",
    "password": "",
    "port": 446,                      # 445 belongs to Windows; 446 is one step away in OPL
    "mode": "auto",                   # auto | copy | link
}


# --------------------------------------------------------------------------
# config
# --------------------------------------------------------------------------
def load_config():
    cfg = dict(DEFAULTS)
    saved = {}
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            saved = json.load(f)
    except (OSError, ValueError):
        pass
    cfg.update(saved)
    if "password" not in saved:                       # first run only; blank is a valid choice
        # short, lower-case + digits: easy to enter with a PS2 pad
        alphabet = "abcdefghjkmnpqrstuvwxyz23456789"
        cfg["password"] = "".join(secrets.choice(alphabet) for _ in range(8))
    return cfg


_config_lock = threading.Lock()


def save_config(cfg):
    """Write the settings file. Safe to call from any thread: one writer at a time, and the
    file is replaced in one step, so it is never left half-written."""
    with _config_lock:
        for attempt in range(5):
            try:
                text = json.dumps(dict(cfg), indent=2)
                break
            except RuntimeError:                        # another thread changed a setting just then
                if attempt == 4:
                    raise
                time.sleep(0.02)
        tmp = CONFIG_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, CONFIG_PATH)


# --------------------------------------------------------------------------
# ISO inspection
# --------------------------------------------------------------------------
class IsoError(Exception):
    pass


BAD_FILE = (struct.error, IndexError, ValueError)     # what reading a damaged game file can raise


def _find_in_root(f, name):
    """Return (lba, size) of a file in the ISO9660 root directory."""
    f.seek(16 * SECTOR)
    pvd = f.read(SECTOR)
    if len(pvd) < SECTOR or pvd[1:6] != b"CD001":
        raise IsoError("not an ISO9660 image (is it a .bin/.cue or compressed?)")
    root = pvd[156:190]
    lba = int.from_bytes(root[2:6], "little")
    size = int.from_bytes(root[10:14], "little")
    f.seek(lba * SECTOR)
    data = f.read(min(size, 64 * SECTOR))
    pos = 0
    while pos < len(data):
        rec_len = data[pos]
        if rec_len == 0:                       # padding to next sector
            pos = (pos // SECTOR + 1) * SECTOR
            continue
        name_len = data[pos + 32]
        rec_name = data[pos + 33:pos + 33 + name_len].decode("ascii", "replace")
        if rec_name.split(";")[0].upper() == name.upper():
            return (int.from_bytes(data[pos + 2:pos + 6], "little"),
                    int.from_bytes(data[pos + 10:pos + 14], "little"))
        pos += rec_len
    raise IsoError(f"{name} not found - not a PlayStation disc image")


def read_game_id(path):
    """Read the boot ELF name (the game ID) from SYSTEM.CNF inside the ISO."""
    try:
        with ps2extras.open_game(path) as f:
            lba, size = _find_in_root(f, "SYSTEM.CNF")
            f.seek(lba * SECTOR)
            text = f.read(min(size, 4096)).decode("ascii", "replace")
    except BAD_FILE as e:                              # cut short or damaged
        raise IsoError(f"the file is damaged or cut short ({e})") from e
    m = re.search(r"BOOT2\s*=\s*cdrom0:\\*\s*([^;\s]+)", text, re.I)
    if not m:
        if re.search(r"^\s*BOOT\s*=", text, re.I | re.M):
            raise IsoError("this is a PS1 disc, not a PS2 game")
        raise IsoError("no BOOT2 line in SYSTEM.CNF")
    game_id = m.group(1).upper()
    if not GAME_ID_RE.fullmatch(game_id):
        raise IsoError(f"unusual boot file name '{game_id}'")
    return game_id


def clean_title(filename):
    """Turn a source file name into an OPL-safe title (ASCII, <= 32 chars)."""
    title = os.path.splitext(os.path.basename(filename))[0]
    title = re.sub(r"^[A-Z]{4}[_-]\d{3}\.?\d{2}[.\s_-]*", "", title, flags=re.I)
    title = re.sub(r"[\(\[][^\)\]]*[\)\]]", " ", title)       # (USA) [!] etc
    title = title.replace("_", " ")
    title = unicodedata.normalize("NFKD", title).encode("ascii", "ignore").decode()   # e-acute -> e
    title = re.sub(r'[\\/:*?"<>|]', "", title)
    title = re.sub(r"\s+", " ", title).strip(" .-")
    return (title[:NAME_MAX].rstrip(" .-")) or "Unknown"


# Public list of PS2 games (the PCSX2 emulator's game index): ID -> full title
NAMES_URL = "https://raw.githubusercontent.com/PCSX2/pcsx2/master/bin/resources/GameIndex.yaml"
NAMES_PATH = os.path.join(APP_DIR, "gamenames.json")
_names = {"db": None}
VENDOR_RE = re.compile(r"^(Disney[-/ ]Pixar(?:'s)?|Disney(?:'s)?|DreamWorks(?:'s)?|Nickelodeon|"
                       r"Tom Clancy's|Peter Jackson's|Sid Meier's|Marvel's|EA Sports) +", re.I)
TRAIL_WORDS = {"-", "&", "and", "of", "the", "for", "to", "in", "a", "an", "vs", "vs.", "with", "on", "at"}


def load_names(download=False):
    """Game ID -> full title. Kept in gamenames.json beside the program; fetched
    from the internet only when download=True and there is no saved copy."""
    if _names["db"] is None:
        try:
            with open(NAMES_PATH, "r", encoding="utf-8") as f:
                _names["db"] = json.load(f)
        except (OSError, ValueError):
            pass
    if _names["db"] is None and download:
        req = urllib.request.Request(NAMES_URL, headers={"User-Agent": "PS2Loader"})
        with urllib.request.urlopen(req, timeout=60) as r:
            text = r.read().decode("utf-8", "replace")
        names, current = {}, None
        for line in text.splitlines():
            m = re.match(r"^([A-Z]{4})-(\d{3})(\d{2}):", line)
            if m:
                current = f"{m.group(1)}_{m.group(2)}.{m.group(3)}"
                continue
            m = re.match(r"^  (name|name-en): (.*)$", line)
            if m and current:
                value = m.group(2).strip()
                if value[:1] in "\"'" and value[-1:] == value[:1]:
                    value = value[1:-1].replace('\\"', '"').replace("''", "'")
                if m.group(1) == "name-en" or current not in names:
                    names[current] = value
        if len(names) < 1000:
            raise IsoError("the game-name list could not be read")
        _names["db"] = names
        try:
            with open(NAMES_PATH, "w", encoding="utf-8") as f:
                json.dump(names, f)
        except OSError:
            pass
    return _names["db"] or {}


def ascii_name(name):
    """Plain characters that are safe in a Windows file name and on the PS2."""
    t = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    t = t.replace(": ", " - ").replace(":", " - ").replace("/", "-")
    t = re.sub(r'[\\*?"<>|]', "", t)
    return re.sub(r"\s+", " ", t).strip(" .-")


def tidy_title(name, limit=NAME_MAX):
    """Fit a full game title into OPL's limit without cutting a word in half."""
    t = ascii_name(name)
    t = VENDOR_RE.sub("", t).strip(" .-") or t                          # Disney's ..., Nickelodeon ...
    steps = (
        lambda t: re.sub(r"\s*[\(\[][^\)\]]*[\)\]]", "", t),           # (USA) [!]
        lambda t: re.sub(r"^The ", "", t),
        lambda t: re.sub(r"\s+-\s+The (Video ?game|Game|Movie Game)$", "", t, flags=re.I),
        lambda t: re.sub(r"\s+The (Video ?game|Movie Game)$", "", t, flags=re.I),
        lambda t: t.replace(" and ", " & "),
    )
    for step in steps:
        if len(t) <= limit:
            break
        t = step(t).strip(" .-") or t
    if len(t) > limit:
        words = t.split(" ")
        kept = []
        while words and len(" ".join(kept + [words[0]])) <= limit:
            kept.append(words.pop(0))
        while len(kept) > 1 and kept[-1].lower() in TRAIL_WORDS:
            kept.pop()
        t = " ".join(kept) or t[:limit]
    return t.rstrip(" .-,") or "Unknown"


def poor_title(title):
    """True for a title that was cut off at the limit, is ALL CAPITALS, or reads 'X, The'."""
    letters = [ch for ch in title if ch.isalpha()]
    shouting = len(letters) > 4 and sum(ch.isupper() for ch in letters) / len(letters) > 0.8
    return len(title) >= NAME_MAX - 1 or shouting or ", The" in title or title == "Unknown"


def best_title(game_id, current, names):
    """Keep a title that already reads well; replace a poor one with the proper name."""
    full = names.get(game_id)
    return tidy_title(full) if full and poor_title(current) else current


def plan_names(root, names):
    """Games whose title should be tidied: list of (game, new title)."""
    plan = []
    for g in list_library(root):
        new = best_title(g["id"], g["title"], names)
        dest = os.path.join(os.path.dirname(g["path"]), f"{g['id']}.{new}{g['path'][-4:]}")
        if new != g["title"] and (not os.path.exists(dest) or os.path.samefile(dest, g["path"])):
            plan.append((g, new))
    return plan


def apply_names(plan, log):
    count = 0
    for g, new in plan:
        dest = os.path.join(os.path.dirname(g["path"]), f"{g['id']}.{new}{g['path'][-4:]}")
        try:
            os.rename(g["path"], dest)
            count += 1
        except OSError as e:
            log(f"names: could not rename '{g['title']}' (is the PS2 playing it?): {e}")
    return count


def inspect_iso(path):
    size = os.path.getsize(path)
    game_id = read_game_id(path)
    try:
        real_size = ps2extras.game_size(path)
    except BAD_FILE as e:
        raise IsoError(f"the file is damaged or cut short ({e})") from e
    return {
        "path": path,
        "size": size,
        "id": game_id,
        "media": "CD" if real_size <= CD_MAX_BYTES else "DVD",
        # the file's own name, unless it reads badly and the proper name is known
        "title": best_title(game_id, clean_title(path), load_names()),
    }


# --------------------------------------------------------------------------
# library
# --------------------------------------------------------------------------
def ensure_library(root):
    for d in OPL_DIRS:
        os.makedirs(os.path.join(root, d), exist_ok=True)


def list_library(root):
    games = []
    for media in ("CD", "DVD"):
        folder = os.path.join(root, media)
        if not os.path.isdir(folder):
            continue
        for name in sorted(os.listdir(folder), key=str.lower):
            if not name.lower().endswith(GAME_EXT):
                continue
            full = os.path.join(folder, name)
            m = OLD_FORMAT_RE.match(name)
            if m:
                gid, title = m.group(1).upper(), m.group(2)
            else:
                title = os.path.splitext(name)[0]
                try:
                    gid = read_game_id(full)
                except (IsoError, OSError, ps2extras.ExtraError) + BAD_FILE:
                    gid = "?"
            games.append({"id": gid, "title": title, "media": media,
                          "size": os.path.getsize(full), "path": full,
                          "zso": name.lower().endswith(".zso")})
    games.sort(key=lambda g: g["title"].lower())
    return games


def import_loose(root, stable=None, rejects=None):
    """File away ISOs dropped straight into the games folder as
    <media>\\<ID>.<Title>.iso.  Returns log messages.

    For the automatic folder watch pass two dicts that live between calls:
    stable  - an ISO is only taken once its size and date stop changing, so a
              file that is still being copied in is left alone;
    rejects - files already reported as not usable are not examined again."""
    messages = []
    if not os.path.isdir(root):
        return messages
    taken = {g["id"] for g in list_library(root)}
    for name in sorted(os.listdir(root), key=str.lower):
        src = os.path.join(root, name)
        low = name.lower()
        if not os.path.isfile(src):
            continue
        if low.endswith((".crdownload", ".part", ".partial", ".tmp")):
            messages.append(f"'{name}' is still downloading - click Refresh again when it has finished")
            continue
        if not low.endswith(GAME_EXT):
            continue                                  # archives are handled by find_archives()
        try:
            st = os.stat(src)
        except OSError:
            continue
        stamp = (st.st_size, st.st_mtime)
        if rejects is not None and rejects.get(name) == stamp:
            continue
        if stable is not None and stable.get(name) != stamp:
            stable[name] = stamp                      # look again next time round
            continue
        try:
            info = inspect_iso(src)
        except PermissionError:
            messages.append(f"'{name}' is in use (still copying?) - click Refresh again shortly")
            continue
        except (IsoError, OSError, ps2extras.ExtraError) + BAD_FILE as e:
            messages.append(f"'{name}' was not added: {e}")
            if rejects is not None:
                rejects[name] = stamp
            continue
        if info["id"] in taken:
            messages.append(f"'{name}' was not added: {info['id']} is already in the list")
            if rejects is not None:
                rejects[name] = stamp
            continue
        dest = os.path.join(root, info["media"], f"{info['id']}.{info['title']}{low[-4:]}")
        try:
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            os.rename(src, dest)
        except OSError as e:
            messages.append(f"'{name}' could not be moved into {info['media']}: {e}")
            continue
        taken.add(info["id"])
        messages.append(f"added {info['id']} {info['title']} ({info['media']}, {fmt_size(info['size'])})")
    return messages


def find_archives(root, stable, rejects):
    """Downloaded archives sitting in the games folder that are complete (their size
    and date have stopped changing) and have not already been tried."""
    found = []
    try:
        names = sorted(os.listdir(root), key=str.lower)
    except OSError:
        return found
    for name in names:
        path = os.path.join(root, name)
        if not name.lower().endswith(ps2extras.ARCHIVE_EXT) or not os.path.isfile(path):
            continue
        st = os.stat(path)
        stamp = (st.st_size, st.st_mtime)
        if rejects.get(name) == stamp:
            continue
        if stable.get(name) != stamp:
            stable[name] = stamp
            continue
        found.append(path)
    return found


def unpack_archives(paths, log, rejects, on_progress=None, cancel=None):
    """Unpack archives one after another. Returns the number of games pulled out."""
    count = 0
    for n, path in enumerate(paths, 1):
        name = os.path.basename(path)
        st = os.stat(path)
        if cancel is not None and cancel.is_set():
            rejects[name] = (st.st_size, st.st_mtime)   # not retried until Refresh is clicked
            continue
        log(f"unpacking [{n}/{len(paths)}] {name} ({fmt_size(st.st_size)})...")
        try:
            made = ps2extras.unpack_archive(path, on_progress, cancel)
        except ps2extras.ExtraError as e:
            rejects[name] = (st.st_size, st.st_mtime)
            log(f"    '{name}' was not unpacked: {e}")
            continue
        moved = ps2extras.retire_archive(path)
        count += len(made)
        log(f"    got {', '.join(os.path.basename(m) for m in made)}; the archive was moved to "
            f"'{os.path.basename(os.path.dirname(moved))}' (safe to delete)")
    return count


# Public PS2 cover collection, one JPEG per game ID (e.g. SLUS-20312.jpg)
COVER_URL = "https://raw.githubusercontent.com/xlenore/ps2-covers/main/covers/default/{key}.jpg"
COVER_SIZE = (140, 200)               # what OPL expects for <ID>_COV


def fetch_cover(root, game_id):
    """Download one cover into ART\\<ID>_COV.jpg. Returns 'have', 'added' or 'missing'."""
    art = os.path.join(root, "ART")
    os.makedirs(art, exist_ok=True)
    dest = os.path.join(art, f"{game_id}_COV.jpg")
    if os.path.exists(dest) or os.path.exists(dest[:-4] + ".png"):
        return "have"
    key = game_id.replace("_", "-").replace(".", "")
    req = urllib.request.Request(COVER_URL.format(key=key), headers={"User-Agent": "PS2Loader"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            data = r.read()
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return "missing"
        raise
    if data[:2] != b"\xff\xd8":
        return "missing"
    try:                                   # shrink to OPL's size when Pillow is available
        import io
        from PIL import Image
        img = Image.open(io.BytesIO(data)).convert("RGB").resize(COVER_SIZE, Image.LANCZOS)
        out = io.BytesIO()
        img.save(out, "JPEG", quality=90, optimize=True, progressive=False)
        data = out.getvalue()
    except ImportError:
        pass
    with open(dest, "wb") as f:
        f.write(data)
    return "added"


def get_artwork(root, games, log, on_progress=None, cancel=None, extras=False):
    """Covers for the given games; with extras also backgrounds, screenshots, disc,
    logo, spine and back cover."""
    counts = {"have": 0, "added": 0, "missing": 0}
    extra_added = 0
    for i, g in enumerate(games, 1):
        if cancel is not None and cancel.is_set():
            break
        if on_progress:
            on_progress(i * 100 / len(games))
        if not GAME_ID_RE.fullmatch(g["id"]):
            continue
        try:
            result = fetch_cover(root, g["id"])
        except (OSError, urllib.error.URLError) as e:
            log(f"cover art: stopped, could not download ({e})")
            break
        counts[result] += 1
        if result == "missing":
            log(f"cover art: none found for {g['id']} {g['title']}")
        if extras:
            try:
                extra_added += ps2extras.fetch_extra_art(root, g["id"])[0]
            except (OSError, urllib.error.URLError) as e:
                log(f"artwork: stopped, could not download ({e})")
                break
    log(f"cover art: {counts['added']} downloaded, {counts['have']} already there, "
        f"{counts['missing']} not found. In OPL turn on Settings > Display > Enable Cover Art.")
    if extras:
        log(f"artwork: {extra_added} extra picture(s) downloaded (backgrounds, screenshots, discs, "
            "logos). OPL themes that show them will pick them up.")
    return counts


def same_volume(a, b):
    return (os.path.splitdrive(os.path.abspath(a))[0].lower()
            == os.path.splitdrive(os.path.abspath(b))[0].lower())


def add_game(root, src, mode="auto", title=None, progress=None, cancel=None):
    """Put one ISO into the library. Returns (status, message)."""
    if not src.lower().endswith(GAME_EXT):
        raise IsoError("only .iso and .zso files can be added (rename the file to .iso if it is a plain disc image)")
    info = inspect_iso(src)
    if title:
        info["title"] = clean_title(title + ".iso")
    ensure_library(root)
    for g in list_library(root):
        if g["id"] == info["id"]:
            if os.path.samefile(g["path"], src):
                return "skipped", f"{info['id']} already in library (same file)"
            return "skipped", f"{info['id']} already in library as '{g['title']}'"
    dest = os.path.join(root, info["media"], f"{info['id']}.{info['title']}{src[-4:].lower()}")

    if mode in ("auto", "link") and same_volume(src, dest):
        try:
            os.link(src, dest)       # NTFS hard link: instant, no extra space
            return "linked", f"{info['id']} {info['title']} ({info['media']}, hard link)"
        except OSError as e:
            if mode == "link":
                raise IsoError(f"hard link failed: {e}")
    elif mode == "link":
        raise IsoError("hard links need the ISO and the library on the same drive")

    free = shutil.disk_usage(os.path.dirname(dest)).free
    if free < info["size"] + (64 << 20):
        raise IsoError(f"not enough free space ({fmt_size(free)} free)")
    part = dest + ".part"
    done = 0
    try:
        with open(src, "rb") as fi, open(part, "wb") as fo:
            while True:
                if cancel is not None and cancel.is_set():
                    raise IsoError("cancelled")
                chunk = fi.read(8 << 20)
                if not chunk:
                    break
                fo.write(chunk)
                done += len(chunk)
                if progress:
                    progress(done, info["size"])
        if os.path.getsize(part) != info["size"]:
            raise IsoError("copy size mismatch")
        os.replace(part, dest)
    finally:
        if os.path.exists(part):
            os.remove(part)
    return "copied", f"{info['id']} {info['title']} ({info['media']}, {fmt_size(info['size'])})"


def fmt_size(n):
    return f"{n / (1 << 30):.2f} GB" if n >= 1 << 30 else f"{n / (1 << 20):.0f} MB"


# --------------------------------------------------------------------------
# network / Windows share
# --------------------------------------------------------------------------
def local_ip_for(ps2_ip):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((ps2_ip, 9))
        return s.getsockname()[0]
    except OSError:
        return "?"
    finally:
        s.close()


def is_admin():
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except (AttributeError, OSError):
        return False


def _q(s):
    return "'" + str(s).replace("'", "''") + "'"


def _powershell(script, elevate=False):
    """Run a PowerShell script, elevating through UAC if asked. Returns text."""
    # not mkdtemp(): its owner-only permissions stop this (non-elevated) process
    # reading files the elevated script writes there
    tmp = os.path.join(tempfile.gettempdir(), "ps2loader_" + secrets.token_hex(6))
    os.makedirs(tmp)
    ps1 = os.path.join(tmp, "run.ps1")
    log = os.path.join(tmp, "out.txt")
    flag = os.path.join(tmp, "done.flag")
    try:
        with open(ps1, "w", encoding="utf-8-sig") as f:
            f.write("& {\n" + script + "\n} *>&1 | Out-File -Encoding utf8 " + _q(log) + "\n"
                    "Set-Content " + _q(flag) + " 'done'\n")
        base = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass"]
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        if elevate and not is_admin():
            # -EncodedCommand keeps the quoting intact when the path has spaces
            outer = ("$ProgressPreference = 'SilentlyContinue'; "
                     "Start-Process powershell -Verb RunAs -Wait -WindowStyle Hidden -ArgumentList "
                     "'-NoProfile','-ExecutionPolicy','Bypass','-File'," + _q('"' + ps1 + '"'))
            cmd = base + ["-EncodedCommand",
                          base64.b64encode(outer.encode("utf-16-le")).decode("ascii")]
        else:
            cmd = base + ["-File", ps1]
        r = subprocess.run(cmd, capture_output=True, text=True, creationflags=flags)
        # an elevated child is not always waited for; give it time to finish
        deadline = time.monotonic() + 60
        while (not os.path.exists(flag) and r.returncode == 0
               and time.monotonic() < deadline):
            time.sleep(0.25)
        try:
            with open(log, "r", encoding="utf-8-sig") as f:
                out = f.read().strip()
        except OSError:
            out = ""
        if not out:
            if "canceled by the user" in r.stderr:
                out = "Cancelled: the administrator prompt was declined."
            else:
                noise = ("#< CLIXML", "<Objs ")
                lines = [ln for ln in (r.stdout + r.stderr).splitlines()
                         if ln.strip() and not ln.startswith(noise)]
                out = "\n".join(lines) or "(no result reported - click Check to see the current state)"
        return out
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


LEGACY_CLEANUP = """
  # leftovers of the earlier attempt to use Windows' own file sharing
  if (Get-SmbShare -Name $share -ErrorAction SilentlyContinue) {
    Remove-SmbShare -Name $share -Force; "removed unused Windows share '$share'" }
  if (Get-LocalUser -Name $user -ErrorAction SilentlyContinue) {
    Remove-LocalUser -Name $user; "removed unused Windows account '$user'" }
  if (Get-NetFirewallRule -Name $oldRule -ErrorAction SilentlyContinue) {
    Remove-NetFirewallRule -Name $oldRule; "removed unused firewall rule for TCP 445" }
  if (-not (Get-SmbServerConfiguration).RequireSecuritySignature) {
    Set-SmbServerConfiguration -RequireSecuritySignature $true -Force
    "Windows file sharing requires SMB signing again (the default)" }
"""


def _vars(cfg):
    return (f"$user = {_q(cfg['user'])}; $share = {_q(cfg['share'])}; "
            f"$rule = {_q(FIREWALL_RULE)}; $oldRule = {_q(OLD_FIREWALL_RULE)}\n")


def setup_script(cfg):
    return f"""
$ErrorActionPreference = 'Stop'
try {{
  {_vars(cfg)}
  Remove-NetFirewallRule -Name $rule -ErrorAction SilentlyContinue
  New-NetFirewallRule -Name $rule -DisplayName 'PS2 Games Network Loader (TCP {cfg['port']})' `
    -Direction Inbound -Protocol TCP -LocalPort {int(cfg['port'])} -RemoteAddress {_q(cfg['ps2_ip'])} `
    -Action Allow | Out-Null
  "firewall: TCP {cfg['port']} allowed from {cfg['ps2_ip']} only"
{LEGACY_CLEANUP}
  "DONE"
}} catch {{ "FAILED: $($_.Exception.Message)" }}
"""


def undo_script(cfg):
    return f"""
$ErrorActionPreference = 'Stop'
try {{
  {_vars(cfg)}
  if (Get-NetFirewallRule -Name $rule -ErrorAction SilentlyContinue) {{
    Remove-NetFirewallRule -Name $rule; "firewall rule removed" }} else {{ "no firewall rule to remove" }}
{LEGACY_CLEANUP}
  "DONE (the games folder itself was left alone)"
}} catch {{ "FAILED: $($_.Exception.Message)" }}
"""


def server_reachable(cfg):
    """True if something answers on the game-server port of this PC."""
    try:
        with socket.create_connection((local_ip_for(cfg["ps2_ip"]), int(cfg["port"])), timeout=2):
            return True
    except OSError:
        return False


def check_text(cfg):
    mark = lambda ok, text: ("[ OK ] " if ok else "[ -- ] ") + text
    lines = [mark(server_reachable(cfg),
                  f"game server is running on port {cfg['port']} (keep this program open)")]
    lines.append(_powershell(f"""
$ok = {{ param($c, $t) if ($c) {{ "[ OK ] $t" }} else {{ "[ -- ] $t" }} }}
& $ok (Test-Connection {_q(cfg['ps2_ip'])} -Count 1 -Quiet) "PS2 {cfg['ps2_ip']} answers ping"
& $ok (Test-Path {_q(cfg['library'])}) "games folder {cfg['library']} exists"
$r = Get-NetFirewallRule -Name {_q(FIREWALL_RULE)} -ErrorAction SilentlyContinue
$p = if ($r) {{ ($r | Get-NetFirewallPortFilter).LocalPort }} else {{ '' }}
& $ok ($r -and $r.Enabled -eq 'True' -and $p -eq '{int(cfg['port'])}') "firewall lets the PS2 reach TCP {cfg['port']}"
"""))
    return "\n".join(lines)


def opl_settings_text(cfg):
    return (
        "OPL > Network Settings (PC section)\n"
        f"  Address type : IP\n"
        f"  Address      : {local_ip_for(cfg['ps2_ip'])}\n"
        f"  Port         : {cfg['port']}        <-- not 445\n"
        f"  Share        : {cfg['share']}\n"
        f"  User         : {cfg['user']}\n"
        f"  Password     : {cfg['password'] or '(none set - any login is accepted)'}\n"
        "OK, then Save Changes, then open the ETH Games list.\n"
        "Keep this program open while playing."
    )


def make_server(cfg, on_event, verbose=False):
    ensure_library(cfg["library"])
    return smb1server.SMB1Server(cfg["library"], share=cfg["share"], port=int(cfg["port"]),
                                 on_event=on_event, verbose=verbose,
                                 user=cfg["user"], password=cfg["password"])


# --------------------------------------------------------------------------
# PS2 internal hard drive (via OPL's NBD server + hdl_dump)
# --------------------------------------------------------------------------
NET_SPEEDS = (1.5, 1.4)        # measured MB/s to and from a PS2 over NBD (write in 512 KB pieces, read)
DRIVE_SPEEDS = (15.0, 25.0)    # typical for the drive on a USB adapter
HDD_MB_PER_SEC, HDD_READ_MB_PER_SEC = NET_SPEEDS
SKIPS_PATH = os.path.join(APP_DIR, "hddskips.json")   # blank filler left out of games sent to the PS2


def drive_mode(cfg):
    """True when the PS2 drive is plugged into this PC instead of reached over the network."""
    return cfg.get("hdd_drive") is not None and not cfg.get("hdd_test_image")


def learned_speeds(cfg):
    """(write, read) MB/s over the network: what this PS2 really managed in past sends, else the defaults."""
    try:
        w, r = (float(x) for x in cfg.get("net_speeds") or ())
        if 0.05 <= w <= 20 and 0.05 <= r <= 20:
            return w, r
    except (TypeError, ValueError):
        pass
    return NET_SPEEDS


def set_hdd_mode(cfg):
    """Use the time estimates that fit how the PS2 drive is connected."""
    global HDD_MB_PER_SEC, HDD_READ_MB_PER_SEC
    HDD_MB_PER_SEC, HDD_READ_MB_PER_SEC = DRIVE_SPEEDS if drive_mode(cfg) else learned_speeds(cfg)


def learn_speed(cfg, which, nbytes, secs, log=None):
    """A game has just been sent ("write") or read back ("read") over the network: remember how
    fast it really went, so the next estimate is closer. Recent sends count most."""
    if drive_mode(cfg) or cfg.get("hdd_test_image") or nbytes < (50 << 20) or secs < 30:
        return                                          # too small to be a fair measure
    measured = min(max(nbytes / 2**20 / secs, 0.05), 20.0)
    w, r = learned_speeds(cfg)
    first = not cfg.get("net_speeds")
    if which == "write":
        w = measured if first else w * 0.6 + measured * 0.4
    else:
        r = r * 0.6 + measured * 0.4
    cfg["net_speeds"] = [round(w, 3), round(r, 3)]
    try:
        save_config(cfg)
    except (OSError, RuntimeError):                     # the figure is still used for this run
        pass
    set_hdd_mode(cfg)
    if log:
        log(f"    (that ran at {measured:.2f} MB/s; time estimates now use "
            f"{w:.2f} MB/s for sending and {r:.2f} MB/s for checking)")


def hdd_where(cfg):
    if drive_mode(cfg):
        return f"The PS2 drive must be plugged into this PC (it is disk {cfg['hdd_drive']})."
    return "The PS2 must be on the 'NBD Server running' screen."


def hdd_after(cfg):
    if drive_mode(cfg):
        return ("When you have finished: close this program, unplug the drive with Windows' "
                "'Safely Remove' icon, and put it back in the PS2.")
    return "On the PS2: stop the NBD server."


def load_skips():
    try:
        with open(SKIPS_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def skip_mark(path, skips):
    """A fingerprint of a game file that does not depend on what its filler holds:
    the first 1 MB of data outside `skips`. Tells one copy of a game from another."""
    h, left, pos = hashlib.sha1(), 1 << 20, 0
    with open(path, "rb") as f:
        for a, b in [tuple(r) for r in skips] + [(os.path.getsize(path),) * 2]:
            if pos < a and left:
                f.seek(pos)
                data = f.read(min(a - pos, left))
                h.update(data)
                left -= len(data)
            pos = max(pos, b)
    return h.hexdigest()


def note_skips(game_id, size, skips, path=None):
    """Remember which parts of a game were left out, so a copy fetched back can be made whole.
    path: the file that was sent; its fingerprint is kept so the record is only ever
    applied to that same copy of the game."""
    saved = load_skips()
    if skips:
        saved[game_id] = {"size": size, "skips": [list(r) for r in skips]}
        if path:
            saved[game_id]["mark"] = skip_mark(path, skips)
    else:
        saved.pop(game_id, None)
    temp = SKIPS_PATH + ".part"
    with open(temp, "w", encoding="utf-8") as f:
        json.dump(saved, f)
    os.replace(temp, SKIPS_PATH)                       # never leaves a half-written list


def blank_skips(path, game_id):
    """Put zeros back where filler was left out. Returns the bytes cleaned (0 when there is
    no record for this game, or the record is for a different copy of it)."""
    saved = load_skips().get(game_id)
    if not saved or saved.get("size") != os.path.getsize(path):
        return 0
    if saved.get("mark") and saved["mark"] != skip_mark(path, saved["skips"]):
        return 0
    done = 0
    with open(path, "r+b") as f:
        for a, b in saved["skips"]:
            f.seek(a)
            while a < b:
                n = min(b - a, 4 << 20)
                f.write(bytes(n))
                a += n
                done += n
    return done
BACKUP_DIR = os.path.join(APP_DIR, "undo")       # old contents of anything changed on the PS2 drive
PROGRESS_RE = re.compile(r"(\d+)%,\s*(.*?remaining)?,?\s*([\d.]+) MB/sec")
BARE_PERCENT_RE = re.compile(r"^\d+%$")
HDD_ERRORS = (IsoError, ps2cheats.CheatError, ps2emu.EmuError, ps2rip.RipError, ps2drive.DriveError, ps2fill.FillError, ps2hdd.HddError, ps2extras.ExtraError, ps2info.InfoError,
              ps2mc.CardError, ps2more.MoreError, ps2ps1.Ps1Error, hdlbridge.BackendError,
              ps2burn.BurnError, ps2usb.UsbError, ps2drivecheck.CheckError, ps2oplupd.OplError, ps2compat.CompatError,
              ps2pfs.PfsError, OSError)


TOC_LINE_RE = re.compile(r"^(DVD|CD)\s+(\d+)KB\s+.*?([A-Z]{4}_\d{3}\.\d{2})\s+(.+?)\s*$")
TOC_TOTAL_RE = re.compile(r"total\s+(\d+)MB,\s*used\s+(\d+)MB,\s*available\s+(\d+)MB")


def parse_hdl_toc(text):
    """Turn hdl_dump's hdl_toc output into (games, totals in MB or None)."""
    games, totals = [], None
    for line in text.splitlines():
        m = TOC_LINE_RE.match(line.strip())
        if m:
            games.append({"media": m.group(1), "size": int(m.group(2)) * 1024,
                          "id": m.group(3), "title": m.group(4)})
            continue
        m = TOC_TOTAL_RE.search(line)
        if m:
            totals = {"total": int(m.group(1)), "used": int(m.group(2)), "free": int(m.group(3))}
    return games, totals


def nbd_ready(cfg):
    """Can the PS2's hard drive be reached right now? (Over the network: is OPL's NBD server up.)"""
    if drive_mode(cfg) or cfg.get("hdd_test_image"):
        return True
    return hdlbridge.nbd_port_open(cfg["ps2_ip"], 10809, 2.0)


HDDLIST_PATH = os.path.join(APP_DIR, "hddlist.json")   # what was on the PS2 drive when last read


def hdd_target(cfg):
    """Which PS2 drive the settings point at (so a remembered list is not shown for another one)."""
    return cfg.get("hdd_test_image") or ("plugged-in drive" if drive_mode(cfg) else str(cfg["ps2_ip"]))


def load_hddlist(cfg):
    """The remembered list for this PS2 drive: {when, games, totals} or None."""
    try:
        with open(HDDLIST_PATH, "r", encoding="utf-8") as f:
            saved = json.load(f)
        if saved["target"] != hdd_target(cfg):
            return None
        games = [{"title": str(g["title"]), "id": str(g["id"]), "media": str(g["media"]),
                  "size": int(g["size"])} for g in saved["games"]]
        return {"when": float(saved["when"]), "games": games, "totals": saved.get("totals") or None}
    except (OSError, ValueError, KeyError, TypeError):
        return None


def save_hddlist(cfg, games, totals):
    data = {"target": hdd_target(cfg), "when": time.time(), "totals": totals,
            "games": [{k: g[k] for k in ("title", "id", "media", "size")} for g in games]}
    tmp = HDDLIST_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f)
    os.replace(tmp, HDDLIST_PATH)


PENDING_PATH = os.path.join(APP_DIR, "sending.json")   # games not properly written to a PS2 drive


def _pending_records():
    try:
        with open(PENDING_PATH, "r", encoding="utf-8") as f:
            saved = json.load(f)
    except (OSError, ValueError):
        return []
    return [r for r in saved if isinstance(r, dict)] if isinstance(saved, list) else []


def _write_pending(records):
    """Never raises: this is bookkeeping and must not stop a send."""
    try:
        if not records:
            if os.path.exists(PENDING_PATH):
                os.remove(PENDING_PATH)
            return
        tmp = PENDING_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(records, f)
            f.flush()
            os.fsync(f.fileno())                        # must survive a power cut
        os.replace(tmp, PENDING_PATH)
    except OSError:
        pass


def load_pending(cfg):
    """Games whose send to this PS2 drive never finished (program closed, power cut, failed
    copy or failed check): {game id: {id, title (as on the PS2 drive), name, when, why}}."""
    target, out = hdd_target(cfg), {}
    for r in _pending_records():
        try:
            if r["target"] == target and GAME_ID_RE.fullmatch(r["id"]):
                out[r["id"]] = {"id": r["id"], "title": str(r["title"]),
                                "name": str(r.get("name") or r["title"]), "when": float(r["when"]),
                                "why": str(r.get("why") or "interrupted")}
        except (KeyError, TypeError, ValueError):
            pass
    return out


def _without(cfg, game_id):
    target = hdd_target(cfg)
    return [r for r in _pending_records() if not (r.get("target") == target and r.get("id") == game_id)]


def save_pending(cfg, game, name, why="interrupted"):
    _write_pending(_without(cfg, game["id"]) + [
        {"target": hdd_target(cfg), "id": game["id"], "title": game["title"], "name": name,
         "when": time.time(), "why": why}])


def clear_pending(cfg, game_id):
    _write_pending(_without(cfg, game_id))


def save_text_to_opl(cfg, folder, name, old, new, log, on_progress=None):
    """Replace one small file on the PS2's +OPL partition with new contents.

    folder: "A/B" below the top of +OPL ("" for the top). old: the file as it was when it
    was opened - if the PS2's copy is no longer that, nothing is changed. The old file is
    kept on this PC, and the change can be put back with the undo file.
    Returns (path of the kept old file, undo file)."""
    partition = cfg.get("hdd_test_opl", ps2hdd.OPL_PARTITION)
    where = f"{partition}/{folder + '/' if folder else ''}{name}"
    session = HddSession(cfg)
    try:
        with ps2hdd.OplPartition(session.dev, log, on_progress, partition) as opl:
            there = opl.get(folder, name)
            if there is None:
                raise IsoError(f"{where} is no longer on the PS2 - nothing was changed")
            if there != old:
                raise IsoError(f"{where} has changed on the PS2 since you opened it - nothing was changed. "
                               "Close the file, open it again and make your changes to the new one.")
            keep_dir = os.path.join(BACKUP_DIR, "edited-files")
            os.makedirs(keep_dir, exist_ok=True)
            kept = ps2pfs.unique(os.path.join(keep_dir, time.strftime("%Y%m%d-%H%M%S-") + ps2pfs.safe_name(name)))
            with open(kept, "wb") as f:
                f.write(old)
            tmp_dir = tempfile.mkdtemp(prefix="ps2edit_")
            try:
                tmp = os.path.join(tmp_dir, name)
                with open(tmp, "wb") as f:
                    f.write(new)
                opl.put(folder, {name: tmp})
            finally:
                shutil.rmtree(tmp_dir, ignore_errors=True)
            if opl.get(folder, name) != new:
                raise IsoError(f"the changed {name} did not read back correctly from the working copy - "
                               "nothing was sent to the PS2")
            log(f"PS2 hard drive: writing the changed {where}...")
            total, undo = opl.commit(BACKUP_DIR, f"edited {where}")
        session.bridge.cache.clear()
        # the proof: read the file from the PS2 itself with the explorer's own reader
        part = [p for p in ps2hdd.read_chain(session.dev) if p["id"] == partition
                and p["type"] == ps2hdd.TYPE_PFS and not p["flags"] & ps2hdd.FLAG_SUB][0]
        pfs = ps2pfs.Pfs(session.dev, part)
        at = pfs.find(f"{folder}/{name}")
        got = bytearray()
        if at is not None:
            pfs.read(pfs.inode(at), got.extend)
        if at is None or bytes(got) != new:
            raise IsoError(f"{where} was written but does not read back from the PS2 as it should. "
                           f"Use 'Undo last change...' now to put the PS2 back (undo file: {undo}).")
        log(f"PS2 hard drive: {where} changed and read back correctly ({total // 1024} KB written). "
            f"The file as it was: {kept}. Undo file: {undo}")
        return kept, undo
    finally:
        session.close()


def hdd_listing_text(games, totals):
    """Aligned plain-text table for the command line."""
    lines = [f"{'Title':<34} {'Game ID':<12} {'Size':>9}", "-" * 57]
    for g in sorted(games, key=lambda g: g["title"].lower()):
        lines.append(f"{g['title'][:34]:<34} {g['id']:<12} {fmt_size(g['size']):>9}")
    lines.append("-" * 57)
    summary = f"{len(games)} game(s)"
    if totals:
        summary += f", {totals['used'] / 1024:.1f} GB used, {totals['free'] / 1024:.1f} GB free"
    lines.append(summary)
    return "\n".join(lines)


def hdd_space_needed(size):
    """Room a game takes on the PS2 drive: it is handed out in 128 MB steps."""
    step = 128 << 20
    return math.ceil((size + (32 << 20)) / step) * step


ADMIN_TIP = ("Windows wants administrator rights for this. Close the program, then right-click "
             "PS2Loader.exe and choose 'Run as administrator'.")


def admin_hint(text):
    """Add what to do when Windows refused something for lack of administrator rights."""
    if "WinError 740" in text or "requires elevation" in text:
        return text + "\n\n" + ADMIN_TIP
    return text


def find_hdl_dump():
    return ps2hdd.find_tool("hdl_dump.exe")


def run_hdl(args, on_progress=None, cancel=None):
    """Run hdl_dump; returns (exit code, output text). Progress lines end in \\r.
    cancel: an Event that, once set, stops the tool (only pass it for read-only work)."""
    # RunAsInvoker: Windows wrongly takes hdl_dump.exe for an installer and would demand
    # administrator rights to start it (error 740). It needs none - it only talks to this program.
    try:
        proc = subprocess.Popen([find_hdl_dump()] + args, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, cwd=tempfile.gettempdir(),
                                env=dict(os.environ, __COMPAT_LAYER="RunAsInvoker"),
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except OSError as e:
        raise IsoError(admin_hint(f"the helper tool hdl_dump.exe could not be started ({e})")) from e
    kept, pending = [], b""
    while True:
        chunk = proc.stdout.read(256)
        if not chunk:
            break
        if cancel is not None and cancel.is_set():
            proc.kill()
            proc.wait()
            return -1, "cancelled"
        pending += chunk
        *lines, pending = re.split(rb"[\r\n]", pending)
        for raw in lines:
            line = raw.decode("latin-1").strip()
            m = PROGRESS_RE.search(line)
            if m:
                if on_progress:
                    on_progress(int(m.group(1)), (m.group(2) or "").strip(), float(m.group(3)))
            elif line and not BARE_PERCENT_RE.match(line):
                kept.append(line)
    tail = pending.decode("latin-1").strip()
    if tail and not PROGRESS_RE.search(tail) and not BARE_PERCENT_RE.match(tail):
        kept.append(tail)
    return proc.wait(), "\n".join(kept)


class HddSession:
    """An open connection to the PS2's drive, with the bridge hdl_dump talks to."""

    def __init__(self, cfg, read_only=False):
        if not find_hdl_dump():
            raise IsoError("tools\\hdl_dump.exe is missing next to the program")
        image = cfg.get("hdd_test_image")              # testing only: a local disk image
        set_hdd_mode(cfg)
        self.direct = drive_mode(cfg)
        try:
            if image:
                self.dev = hdlbridge.FileBackend(image, read_only)
            elif self.direct:
                self.dev = ps2drive.DriveBackend(cfg["hdd_drive"], read_only)
            else:
                self.dev = hdlbridge.connect(cfg["ps2_ip"])
        except ps2drive.DriveError as e:
            raise IsoError(str(e)) from e
        except (OSError, hdlbridge.BackendError) as e:
            raise IsoError(
                f"cannot reach the PS2's hard drive at {cfg['ps2_ip']} ({e}).\n"
                "On the PS2: OPL menu > Start NBD Server, and wait for 'NBD Server running'.\n"
                "If the PS2 already says it is running, stop it and start it again: its server accepts "
                "only five connections each time it is started.") from e
        try:
            self.bridge = hdlbridge.Bridge(self.dev, read_only)
        except OSError as e:
            self.dev.close()
            raise IsoError(f"the bridge port is busy - is another transfer running? ({e})") from e
        self.thread = threading.Thread(target=self.bridge.serve, daemon=True)
        self.thread.start()

    def games(self):
        """Return (game IDs on the drive, hdl_dump's listing text)."""
        rc, text = run_hdl(["hdl_toc", "127.0.0.1"])
        if rc != 0:
            if self.bridge.error:                      # e.g. the connection dropped
                text = f"the connection to the drive failed ({self.bridge.error})"
            raise IsoError("could not read the PS2 drive's game list:\n" + text[-400:])
        return set(GAME_ID_RE.findall(text)), text

    def listing(self):
        """Return (list of games on the drive, totals in MB or None)."""
        return parse_hdl_toc(self.games()[1])

    def install(self, game, on_progress=None, skips=None):
        """Returns (exit code, text, bytes of filler left out)."""
        cmd = "inject_cd" if game["media"] == "CD" else "inject_dvd"
        if skips:
            self.bridge.skip_filler(game["path"], skips)
        try:
            # hdl_path: the same file under a name hdl_dump can open (see path_for_hdl); the
            # bridge keeps reading game["path"], so the filler tracking is not affected
            rc, text = run_hdl([cmd, "127.0.0.1", game["title"], game.get("hdl_path") or game["path"],
                                game["id"], "*u4"], on_progress)
        finally:
            left_out, in_step = self.bridge.end_skip()
        if rc != 0 and self.bridge.error:
            text += f"\n(the connection to the drive reported: {self.bridge.error})"
        if skips and rc == 0 and not in_step and left_out:
            # cannot happen while the stream matches the ISO; if it ever does, do not trust the copy
            return 1, "the data sent did not line up with the game file while leaving out filler", left_out
        return rc, text, left_out

    def rename(self, old, new):
        rc, text = run_hdl(["modify", "127.0.0.1", old, new])
        if rc != 0:
            raise IsoError(f"could not rename '{old}':\n" + text[-400:])

    def delete(self, game_id, title):
        """Remove a game. Only call while no hdl_dump command is running.
        Returns (bytes freed, undo file)."""
        freed, undo = ps2hdd.delete_game(self.dev, game_id, title, BACKUP_DIR)
        self.bridge.cache.clear()
        return freed, undo

    def verify(self, hdd_title, iso_path, on_progress=None, cancel=None, skips=()):
        """Read a game back from the PS2 and compare it with the ISO on the PC.
        skips: parts of the ISO that are only filler and may differ. Returns (True/False, message)."""
        size = os.path.getsize(iso_path)
        folder = path_for_hdl(tempfile.gettempdir()) or tempfile.gettempdir()
        if shutil.disk_usage(folder).free < size + (256 << 20):
            raise IsoError(f"not enough room in {folder} for the temporary copy ({fmt_size(size)} needed)")
        tmp = os.path.join(folder, f"ps2check_{secrets.token_hex(4)}.iso")
        try:
            rc, text = run_hdl(["extract", "127.0.0.1", hdd_title, tmp], on_progress, cancel)
            if rc == -1:
                return False, "check cancelled"
            if rc != 0:
                raise IsoError(f"could not read '{hdd_title}' back from the PS2:\n" + text[-400:])
            got = os.path.getsize(tmp)
            if got < size:
                return False, f"the PS2 copy is shorter than the ISO ({got:,} of {size:,} bytes)"
            with open(iso_path, "rb") as a, open(tmp, "rb") as b:
                pos = 0
                while pos < size:
                    x, y = a.read(4 << 20), b.read(4 << 20)
                    if x != y[:len(x)]:
                        step = ps2fill.STEP
                        for at in range(0, len(x), step):
                            xs, ys = x[at:at + step], y[at:at + step]
                            if xs != ys and not ps2fill.inside(skips, pos + at, pos + at + len(xs)):
                                bad = next(i for i in range(len(xs)) if xs[i:i + 1] != ys[i:i + 1])
                                return False, f"the PS2 copy differs from the ISO at byte {pos + at + bad:,}"
                    pos += len(x)
                if any(b.read(4 << 20)):                # padding after the game must be empty
                    return False, "the PS2 copy has unexpected data after the end of the game"
            left = ps2fill.skipped_bytes(skips)
            if left:
                return True, (f"identical to the ISO ({fmt_size(size - left)} compared; "
                              f"{fmt_size(left)} of blank filler not counted)")
            return True, f"identical to the ISO ({fmt_size(size)} compared)"
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)

    def close(self):
        self.bridge.stop = True
        self.thread.join(5)
        self.dev.close()


def hdd_estimate(games, verify=False):
    secs = sum(g["size"] for g in games) / (HDD_MB_PER_SEC * 1024 * 1024)
    if verify:
        secs += sum(g["size"] for g in games) / (HDD_READ_MB_PER_SEC * 1024 * 1024)
    return fmt_duration(secs)


def fmt_duration(secs):
    if secs >= 5400:
        return f"{secs / 3600:.1f} hours"
    return f"{max(1, round(secs / 60))} min"


HDL_TITLE_MAX = 64                    # hdl_dump keeps this much of a title


def path_for_hdl(path):
    """The path to hand to hdl_dump, which can only open names made of the PC's own
    (ANSI) characters. Falls back to the file's short 8.3 name; None when there is no way."""
    def plain(p):
        try:
            return p.encode("mbcs", "strict").decode("mbcs") == p
        except (UnicodeError, LookupError):
            return False
    if plain(path):
        return path
    try:
        get_short = ctypes.windll.kernel32.GetShortPathNameW
        get_short.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint32]
        get_short.restype = ctypes.c_uint32
        buf = ctypes.create_unicode_buffer(1024)
        n = get_short(os.path.abspath(path), buf, len(buf))
    except (AttributeError, OSError):
        return None
    short = buf.value if 0 < n < len(buf) else ""
    return short if short and plain(short) and os.path.exists(short) else None


def filler_of(game, log=None, cancel=None):
    """The blank filler in a game's ISO (empty list when there is none or it cannot be read;
    None when `cancel` was set while looking)."""
    try:
        return ps2fill.skip_map(game["path"], cancel=cancel)
    except (ps2fill.FillError, OSError, struct.error) as e:
        if cancel is not None and cancel.is_set():
            return None
        if log:
            log(f"{game['title']}: could not look for blank filler ({e}); sending all of it")
        return []


def send_size(game):
    """Bytes a game takes once on the PS2 drive (a compressed game is unpacked first)."""
    if game.get("zso"):
        try:
            return ps2extras.game_size(game["path"])
        except (OSError, ps2extras.ExtraError) + BAD_FILE:
            pass
    return game["size"]


def unpack_for_send(cfg, game, on_pct=None, cancel=None):
    """Unpack a compressed (.zso) game to a temporary .iso so it can be sent. Returns its path."""
    folder = os.path.join(cfg["library"], "_sending")
    os.makedirs(folder, exist_ok=True)
    need = send_size(game)
    if shutil.disk_usage(folder).free < need + (256 << 20):
        raise ps2extras.ExtraError(f"not enough free space on the PC to unpack it ({fmt_size(need)} needed)")
    temp = os.path.join(folder, game["id"] + ".iso")
    if os.path.exists(temp):
        os.remove(temp)
    try:
        ps2extras._run_maxcso(["--decompress", game["path"], "-o", temp], on_pct, cancel)
        if not os.path.exists(temp) or os.path.getsize(temp) != need:
            raise ps2extras.ExtraError("the unpacked game has the wrong size")
    except BaseException:
        if os.path.exists(temp):
            os.remove(temp)
        raise
    return temp


def clear_unpacked(cfg):
    folder = os.path.join(cfg["library"], "_sending")
    try:
        for name in os.listdir(folder):
            os.remove(os.path.join(folder, name))
        os.rmdir(folder)
    except OSError:
        pass


REMOVED = "Removed from queue"
class EitherEvent:
    """Looks like one Event; is set when any of the given ones is (None entries are ignored)."""

    def __init__(self, *events):
        self.events = [e for e in events if e is not None]

    def is_set(self):
        return any(e.is_set() for e in self.events)


ART_STATUS = "Sending cover"             # queue status while a game's artwork follows it


def send_to_hdd(cfg, games, log, on_progress=None, cancel=None, on_status=None, verify=False,
                stop_after=None, art=False, more=None):
    """Install library games onto the PS2 HDD. Returns the number installed.

    more: {"lock": Lock, "open": bool} when games may be appended to 'games' while this runs.
          Append only with the lock held and while "open" is true; such games are then
          always dealt with (sent, or given a status saying why not).
          more["skip_check"]: an Event; set it to stop the check that is running (the game is
          already sent) and carry on. more["no_check"]: true = do not check the games still to come.
          more["drop"]: indexes taken out of the queue again (add with the lock held, and only
          indexes that are not in more["started"]); those games are not sent.

    on_progress(index, phase, percent, MB/s)   phase is "send" or "check"
    on_status(index, text)                     one line per game for a queue display
    """
    status = on_status or (lambda i, text: None)
    progress = on_progress or (lambda i, phase, pct, speed: None)
    more = more or {"lock": threading.Lock(), "open": False}
    drop, started = more.setdefault("drop", set()), more.setdefault("started", set())
    taken = 0                                           # games[:taken] have been looked at
    try:
        session = HddSession(cfg)
    except BaseException:
        with more["lock"]:
            more["open"] = False
        raise
    done = 0
    try:
        try:
            first = bytes(session.dev.read(0, 1024))
        except HDD_ERRORS:
            first = b""
        if first[510:512] == b"\x55\xaa" or first[0xE0:0xE7] == b"APAJ-A2":
            raise IsoError(
                "this PS2 drive also has a PC-format part on it (as made by PSBBN and similar tools). "
                "Sending a game this way could overwrite that part, so nothing was sent. "
                "Use 'Check the PS2 drive' on the PS2 hard drive tab to see what to do instead.")
        on_drive, totals = session.listing()
        have = {g["id"] for g in on_drive}
        log(f"PS2 hard drive reached: {len(have)} game(s) on it"
            + (f", {totals['free'] / 1024:.1f} GB free." if totals else "."))
        todo, redo = [], {}
        pending = load_pending(cfg)                     # sends that never finished
        for gone in [p for p in pending if p not in have]:
            clear_pending(cfg, gone)                    # nothing of it reached the drive
            del pending[gone]
        with more["lock"]:
            taken = len(games)
        for i, g in enumerate(games[:taken]):
            if not GAME_ID_RE.fullmatch(g["id"]):
                status(i, "Skipped - no game ID")
                log(f"{g['title']}: skipped, no game ID")
            elif g["id"] in pending:
                redo[i] = next((d["title"] for d in on_drive if d["id"] == g["id"]),
                               pending[g["id"]]["title"])
                todo.append(i)
                status(i, "Waiting")
                log(f"{g['title']}: the copy on the PS2 is incomplete; it will be removed and sent again")
            elif g["id"] in have:
                status(i, "Already on the PS2")
                log(f"{g['title']}: already on the PS2 hard drive, skipped")
            else:
                todo.append(i)
                status(i, "Waiting")

        # a broken copy is removed first, so its space comes back
        need = sum(hdd_space_needed(send_size(games[i])) for i in todo if i not in redo)
        if totals and need > totals["free"] << 20:
            for i in todo:
                status(i, "Not sent - no room")
            raise IsoError(
                f"not enough room on the PS2 hard drive: these {len(todo)} game(s) need "
                f"{need / 2**30:.1f} GB and only {totals['free'] / 1024:.1f} GB is free. "
                "Nothing was sent - select fewer games or delete some from the PS2 first.")

        def add_late(upto, begun):
            """Games added to the queue while the send runs: games[taken:upto]."""
            nonlocal taken
            on_drive, totals = session.listing()
            have = {g["id"] for g in on_drive}
            pending = load_pending(cfg)
            queued = {games[j]["id"] for j in todo if j not in drop}
            free = (totals["free"] << 20) if totals else None
            if free is not None:                        # room the games still waiting will use
                free -= sum(hdd_space_needed(send_size(games[j])) for j in todo[begun:]
                            if j not in redo and j not in drop)
            for i in range(taken, upto):
                g = games[i]
                if i in drop:
                    status(i, REMOVED)
                elif not GAME_ID_RE.fullmatch(g["id"]):
                    status(i, "Skipped - no game ID")
                    log(f"{g['title']}: skipped, no game ID")
                elif g["id"] in queued:
                    status(i, "Already in the queue")
                elif g["id"] in pending and g["id"] in have:
                    redo[i] = next(d["title"] for d in on_drive if d["id"] == g["id"])
                    todo.append(i)
                    queued.add(g["id"])
                    status(i, "Waiting")
                    log(f"{g['title']}: added to the queue; the incomplete copy on the PS2 is removed first")
                elif g["id"] in have:
                    status(i, "Already on the PS2")
                    log(f"{g['title']}: already on the PS2 hard drive, skipped")
                elif free is not None and hdd_space_needed(send_size(g)) > free:
                    status(i, "Not sent - no room")
                    log(f"{g['title']}: not added - there is not enough room left on the PS2 hard drive "
                        "for it after the games already waiting.")
                else:
                    if free is not None:
                        free -= hdd_space_needed(send_size(g))
                    todo.append(i)
                    queued.add(g["id"])
                    status(i, "Waiting")
                    log(f"{g['title']}: added to the queue")
            taken = upto

        n = 0
        while True:
            with more["lock"]:
                upto = len(games)
                stopping = (cancel is not None and cancel.is_set()) or \
                    (stop_after is not None and stop_after.is_set())
                if (upto == taken or stopping) and n >= len(todo):
                    more["open"] = False                # nothing more is accepted from here on
                    break
            if upto > taken and not stopping:
                add_late(upto, n)
                continue
            i = todo[n]
            n += 1
            g = games[i]
            with more["lock"]:
                gone = i in drop
                if not gone:
                    started.add(i)                      # from here on it cannot be taken out
            if gone:
                status(i, REMOVED)
                log(f"{g['title']}: taken out of the queue, not sent")
                continue
            label = f"[{n}/{len(todo)}] {g['title']}"
            if (cancel is not None and cancel.is_set()) or (stop_after is not None and stop_after.is_set()):
                log("Stopped before the next game, as requested.")
                for j in todo[n - 1:]:
                    status(j, "Cancelled")
                break
            if i in redo:
                status(i, "Removing broken copy")
                try:
                    freed, _undo = session.delete(g["id"], redo[i])
                except HDD_ERRORS as e:
                    status(i, "FAILED - could not remove broken copy")
                    for j in todo[n:]:
                        status(j, "Not sent")
                    log(f"{label}: the incomplete copy could not be removed ({e}).\n"
                        "Use 'Check the PS2 drive' on the PS2 hard drive tab. Stopping here.")
                    break
                clear_pending(cfg, g["id"])
                log(f"{label}: the incomplete copy was removed ({fmt_size(freed)} freed)")
            clear_unpacked(cfg)
            if g.get("zso"):
                status(i, "Unpacking")
                log(f"{label}: it is compressed - unpacking a temporary copy first...")
                try:
                    temp = unpack_for_send(cfg, g, lambda pct, i=i: status(i, f"Unpacking {pct}%"), cancel)
                except (ps2extras.ExtraError, OSError) as e:
                    if str(e) == "cancelled":
                        log("Stopped, as requested.")
                        for j in todo[n - 1:]:
                            status(j, "Cancelled")
                        break
                    status(i, "FAILED - could not unpack")
                    log(f"{label}: could not unpack it ({e}); skipped")
                    continue
                g = dict(g, path=temp, size=os.path.getsize(temp), zso=False)
            if not g["title"].isascii():                # the PS2 shows plain letters only
                g = dict(g, title=ascii_name(g["title"]) or g["id"])
            if len(g["title"]) > HDL_TITLE_MAX:         # the PS2 drive keeps 64 characters
                g = dict(g, title=g["title"][:HDL_TITLE_MAX].strip())
                log(f"{label}: the name is too long for the PS2 drive; it goes on as '{g['title']}'")
            hdl_path = path_for_hdl(g["path"])
            if hdl_path is None:
                status(i, "Not sent - odd file name")
                log(f"{label}: not sent - the file or folder name has characters the sending tool cannot "
                    "use. Rename it with plain letters and send it again. Carrying on with the rest.")
                continue
            g = dict(g, hdl_path=hdl_path)
            skips = []
            if cfg.get("skip_filler", True) and not session.direct:
                status(i, "Looking for filler")
                skips = filler_of(g, log, cancel)
                if skips is None:                       # cancelled while looking
                    log("Stopped, as requested.")
                    for j in todo[n - 1:]:
                        status(j, "Cancelled")
                    break
            left_out = ps2fill.skipped_bytes(skips)
            secs = (g["size"] - left_out) / (HDD_MB_PER_SEC * 1024 * 1024)
            log(f"{label}: sending {fmt_size(g['size'])}"
                + (f" ({fmt_size(left_out)} of it is blank filler and is left out)" if left_out else "")
                + f", about {fmt_duration(secs)}...")
            save_pending(cfg, g, games[i]["title"])     # until it is all there, this copy is broken
            status(i, "Sending")
            start = time.time()
            rc, text, left_out = session.install(
                g, lambda pct, left, speed, i=i: progress(i, "send", pct, speed), skips)
            if rc == 0:
                clear_pending(cfg, g["id"])
                note_skips(g["id"], g["size"], skips if left_out else [], g["path"])
            if rc != 0:
                status(i, "FAILED")
                for j in todo[n:]:
                    status(j, "Not sent")
                log(f"{label}: FAILED\n" + text[-400:])
                log("Stopping here. Nothing else was sent. When you send this game again, "
                    "anything left of it on the PS2 is removed first.")
                break
            done += 1
            log(f"{label}: installed in {round((time.time() - start) / 60)} min")
            learn_speed(cfg, "write", g["size"] - left_out, time.time() - start, log)
            skip_check = more.get("skip_check")
            if verify and more.get("no_check"):
                result = "Done - not checked"
                log(f"{label}: installed; not checked, as you asked. Use 'Check against PC copy' on the "
                    "PS2 hard drive tab if you want to check it later.")
            elif verify:
                status(i, "Checking")
                check_began = time.time()
                if skip_check is not None:
                    skip_check.clear()
                try:
                    ok, msg = session.verify(g["title"], g["path"],
                                             lambda pct, left, speed, i=i: progress(i, "check", pct, speed),
                                             EitherEvent(cancel, skip_check), skips if left_out else ())
                except (IsoError, OSError) as e:        # the check itself could not be done
                    ok, msg = None, str(e)
                skipped = (skip_check is not None and skip_check.is_set()
                           and not (cancel is not None and cancel.is_set()))
                if skip_check is not None:
                    skip_check.clear()
                if skipped and not ok:
                    ok, msg = True, None                # the game is on the PS2; only the compare was left out
                if ok is None:
                    result = "Done - could not check"
                    log(f"{label}: installed, but the check could not be run ({msg}). "
                        "Use 'Check against PC copy' on the PS2 hard drive tab later.")
                elif ok and msg is None:
                    result = "Done - check skipped"
                    log(f"{label}: installed; you skipped the check. Use 'Check against PC copy' on the "
                        "PS2 hard drive tab if you want to check it later.")
                elif ok:
                    result = "Done - checked OK"
                    log(f"{label}: check passed - {msg}")
                    learn_speed(cfg, "read", g["size"], time.time() - check_began, log)
                elif msg == "check cancelled":
                    result = "Done - not checked"
                    log(f"{label}: installed; the check was cancelled")
                else:
                    save_pending(cfg, g, games[i]["title"], "bad")
                    status(i, "COPY IS BAD")
                    for j in todo[n:]:
                        status(j, "Not sent")
                    log(f"{label}: CHECK FAILED - {msg}.\n"
                        "Send it again: the bad copy is removed first. Stopping here.")
                    break
            else:
                result = "Done"
            if art and not (cancel is not None and cancel.is_set()):
                # the game is on the PS2: now its cover, settings and cheats (and any that
                # an earlier game is still missing), over the same connection
                status(i, ART_STATUS)
                log(f"{label}: sending its cover, settings and cheats...")
                try:
                    send_covers_to_hdd(cfg, log, session=session)
                    result += ", cover sent"
                except HDD_ERRORS as e:
                    art = False                         # do not try again after every game
                    result += ", NO cover"
                    log(f"{label}: the game is fine, but its cover and settings were not sent ({e}).\n"
                        "No more covers are sent in this run. When it has finished, use "
                        "'Check covers...' on the PS2 hard drive tab.")
            status(i, result)
        on_drive, totals = session.listing()
        log(f"PS2 hard drive now holds {len(on_drive)} game(s). "
            + hdd_after(cfg) + " The games are in OPL's HDD Games list.")
    finally:
        with more["lock"]:
            more["open"] = False
        for i in range(taken, len(games)):              # added too late to be looked at
            status(i, "Not sent")
        session.close()
        clear_unpacked(cfg)
    return done


def copy_from_hdd(cfg, games, log, on_progress=None, cancel=None, on_status=None):
    """Copy games from the PS2's hard drive into the games folder on this PC.
    games: entries from the PS2 list (id, title, media, size). Returns the number copied."""
    status = on_status or (lambda i, text: None)
    progress = on_progress or (lambda i, phase, pct, speed: None)
    root = cfg["library"]
    ensure_library(root)
    have = {g["id"] for g in list_library(root)}
    session = HddSession(cfg, read_only=True)
    done = 0
    try:
        for i, g in enumerate(games):
            status(i, "Already on this PC" if g["id"] in have else "Waiting")
        for i, g in enumerate(games):
            if g["id"] in have:
                log(f"{g['title']}: already in the games folder on this PC, skipped")
                continue
            if cancel is not None and cancel.is_set():
                status(i, "Cancelled")
                continue
            title = clean_title(g["title"] + ".iso")
            dest = os.path.join(root, g["media"], f"{g['id']}.{title}.iso")
            if os.path.exists(dest):
                status(i, "Already on this PC")
                continue
            if shutil.disk_usage(root).free < g["size"] + (256 << 20):
                status(i, "Not copied - PC disk full")
                log(f"{g['title']}: not enough free space on this PC ({fmt_size(g['size'])} needed)")
                continue
            secs = g["size"] / (HDD_READ_MB_PER_SEC * 1024 * 1024)
            log(f"{g['title']}: copying {fmt_size(g['size'])} from the PS2, about {fmt_duration(secs)}...")
            status(i, "Copying")
            # hdl_dump can only write under a folder name made of the PC's own characters
            part = os.path.join(path_for_hdl(os.path.dirname(dest)) or os.path.dirname(dest),
                                os.path.basename(dest) + ".part")
            try:
                if os.path.exists(part):                # left by an earlier run; hdl_dump will not overwrite
                    os.remove(part)
                rc, text = run_hdl(["extract", "127.0.0.1", g["title"], part],
                                   lambda pct, left, speed, i=i: progress(i, "copy", pct, speed), cancel)
                if rc == -1:
                    status(i, "Cancelled")
                    log(f"{g['title']}: copy cancelled; the partial file was removed")
                    continue
                if rc != 0:
                    status(i, "FAILED")
                    log(f"{g['title']}: FAILED\n" + text[-400:])
                    continue
                try:
                    found = read_game_id(part)
                except (IsoError, OSError) as e:
                    status(i, "FAILED - not readable")
                    log(f"{g['title']}: what came back is not a readable PS2 game ({e}); not kept")
                    continue
                if found != g["id"]:
                    log(f"{g['title']}: note - the game inside says {found}, the PS2 list says {g['id']}")
                # filler that was left out when it was sent
                if not blank_skips(part, g["id"]) and g["id"] in load_skips():
                    log(f"{g['title']}: note - the record of this game's blank filler is for a different "
                        "copy of it, so the blank areas were left as they came off the PS2. It plays the "
                        "same, but a copy check may say 'Not matching'.")
                os.replace(part, dest)
                have.add(g["id"])
                done += 1
                status(i, "Done")
                log(f"{g['title']}: copied to {os.path.relpath(dest, root)}")
            finally:
                if os.path.exists(part):
                    os.remove(part)
    finally:
        session.close()
    return done


def latest_undo():
    """The newest change to the PS2 drive that can still be put back: (path, description)."""
    try:
        files = sorted(f for f in os.listdir(BACKUP_DIR) if f.endswith(".undo.json"))
    except OSError:
        return None
    if not files:
        return None
    path = os.path.join(BACKUP_DIR, files[-1])
    try:
        with open(path, "r", encoding="utf-8") as f:
            saved = json.load(f)
        return path, f"{saved.get('note', 'a change')}  (made {saved.get('when', '?')})"
    except (OSError, ValueError):
        return None


def undo_last(cfg):
    """Put back the newest saved change. Returns its description."""
    found = latest_undo()
    if not found:
        raise IsoError("there is no saved change to undo")
    path, what = found
    session = HddSession(cfg)
    try:
        ps2hdd.restore_backup(session.dev, path)
        session.bridge.cache.clear()
    finally:
        session.close()
    os.replace(path, path[:-len(".undo.json")] + ".undone.json")
    return what


def backup_memory_card(cfg, slot=0, on_progress=None, cancel=None):
    """Copy the PS2's memory card to the 'saves' folder beside the program."""
    return ps2extras.backup_memcard(_card_device(cfg, slot), SAVES_DIR, slot, on_progress, cancel)


SAVES_DIR = os.path.join(APP_DIR, "saves")


def _card_device(cfg, slot):
    def device(export):
        image = cfg.get("mc_test_image")               # testing only: a local card image
        try:
            if image:
                return hdlbridge.FileBackend(image, False)
            return hdlbridge.connect(cfg["ps2_ip"], export=export)
        except (OSError, hdlbridge.BackendError) as e:
            raise IsoError(
                f"cannot reach memory card {slot + 1} on the PS2 at {cfg['ps2_ip']} ({e}).\n"
                "On the PS2: OPL menu > Start NBD Server, and wait for 'NBD Server running'.") from e
    return device


def restore_memory_card(cfg, image_path, slot=0, on_progress=None, cancel=None, log=None):
    """Write a backup from the 'saves' folder back to the PS2's memory card.
    Returns (blocks written, path of the safety copy made first)."""
    return ps2extras.restore_memcard(_card_device(cfg, slot), image_path, SAVES_DIR, slot,
                                     on_progress, cancel, log)


# settings this program edits; for these the PC's file wins, every other line on the PS2 is kept
CFG_MANAGED = ("$Compatibility", "$CustomLanguageSource", "$OSDSettingsEnable", "$CustomLanguageValue",
               "$OSDAspectRatio", "$OSDVideoMode", "$CheatsSource", "$EnableCheat", "$CheatMode",
               "$ConfigSource")
OPL_AREA_LIMIT = 100 * 1024 * 1024        # keep OPL's 128 MB settings area from filling up


def merge_game_cfg(pc_text, ps2_text):
    """Settings file to put on the PS2 drive: the PS2's own lines, with the settings this
    program edits taken from the PC. Virtual memory cards stay a network-play thing."""
    def items(text):
        out = []
        for line in (text or "").splitlines():
            if "=" in line:
                key, value = line.split("=", 1)
                out.append([key.strip(), value.strip()])
        return out
    pc = [i for i in items(pc_text) if not i[0].startswith("$VMC")]
    merged = [i for i in items(ps2_text) if i[0] not in CFG_MANAGED]
    known = {i[0] for i in merged}
    for key, value in pc:
        if key in CFG_MANAGED or key not in known:
            merged.append([key, value])
    if "CfgVersion" not in {i[0] for i in merged}:
        merged.insert(0, ["CfgVersion", "1"])
    return "".join(f"{k}={v}\r\n" for k, v in merged)


def send_covers_to_hdd(cfg, log, on_progress=None, session=None):
    """Put cover art, extra artwork, game settings and cheat files for the games on the
    PS2 hard drive into its +OPL settings area. Returns the number of files written.
    session: an HddSession that is already open (it is left open); else one is opened."""
    own = session is None
    session = session or HddSession(cfg)
    scratch = tempfile.mkdtemp(prefix="ps2cfg_")
    try:
        games, _totals = session.listing()
        root = cfg["library"]
        art = os.path.join(root, "ART")
        covers, extras, missing = {}, {}, []
        for g in sorted(games, key=lambda g: g["title"].lower()):
            try:
                fetch_cover(root, g["id"])
            except (OSError, urllib.error.URLError) as e:
                log(f"cover art: could not download for {g['title']} ({e})")
            name = f"{g['id']}_COV.jpg"
            if os.path.exists(os.path.join(art, name)):
                covers[name] = os.path.join(art, name)
            else:
                missing.append(g["title"])
            for _source, wanted, _what in ps2extras.EXTRA_ART:
                name = wanted.format(id=g["id"])
                if os.path.exists(os.path.join(art, name)):
                    extras[name] = os.path.join(art, name)
        if missing:
            log("cover art: none found for " + ", ".join(missing))
        cheats = {}
        for g in games:
            path = ps2info.cheat_path(root, g["id"])
            if os.path.exists(path):
                cheats[os.path.basename(path)] = path
        with ps2hdd.OplPartition(session.dev, log, on_progress,
                                 cfg.get("hdd_test_opl", ps2hdd.OPL_PARTITION)) as opl:
            on_ps2 = {folder: opl.listdir(folder) or {} for folder in ("ART", "CFG", "CHT")}
            used = sum(size for folder in on_ps2.values() for _d, size in folder.values())

            def new_only(folder, files):
                return {n: p for n, p in files.items()
                        if n not in on_ps2[folder] or on_ps2[folder][n][1] != os.path.getsize(p)}
            todo = {"ART": new_only("ART", covers), "CHT": new_only("CHT", cheats), "CFG": {}}
            for g in games:                             # settings: merge with what the PS2 has
                pc_file = ps2extras.cfg_path(root, g["id"])
                if not os.path.exists(pc_file):
                    continue
                name = os.path.basename(pc_file)
                with open(pc_file, "r", encoding="latin-1", newline="") as f:
                    pc_text = f.read()
                there = opl.get("CFG", name) if name in on_ps2["CFG"] else None
                merged = merge_game_cfg(pc_text, there.decode("latin-1") if there else "")
                if there is None or merged.encode("latin-1") != there:
                    path = os.path.join(scratch, name)
                    with open(path, "w", encoding="latin-1", newline="") as f:
                        f.write(merged)
                    todo["CFG"][name] = path
            size_of = lambda files: sum(os.path.getsize(p) for p in files.values())
            more_art = new_only("ART", extras)
            room = OPL_AREA_LIMIT - used - sum(size_of(f) for f in todo.values())
            if more_art and size_of(more_art) > room:
                log(f"artwork: the extra pictures ({size_of(more_art) // 2**20} MB) would not fit in the "
                    "PS2's small settings area, so only covers are being sent.")
            else:
                todo["ART"].update(more_art)
            if room < 0:
                raise IsoError("the PS2's settings area (+OPL) is nearly full - nothing was sent")
            count = sum(len(f) for f in todo.values())
            if not count:
                log("PS2 hard drive: covers, settings and cheats are already up to date - nothing to send.")
                return 0
            for folder in ("ART", "CFG", "CHT"):
                if todo[folder]:
                    opl.put(folder, todo[folder])
            what = (f"{len(todo['ART'])} picture(s), {len(todo['CFG'])} settings file(s), "
                    f"{len(todo['CHT'])} cheat file(s)")
            log(f"PS2 hard drive: writing {what}...")
            total, undo = opl.commit(BACKUP_DIR, f"{what} into {opl.partition}")
        session.bridge.cache.clear()
        log(f"PS2 hard drive: {what} written and read back correctly ({total // 1024} KB changed). "
            f"Undo file: {undo}")
        if own:
            log(hdd_after(cfg) + " Covers show in HDD Games when "
                "Settings > Display > Enable Cover Art is on.")
        return count
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
        if own:
            session.close()


def covers_on_ps2(cfg):
    """Which games on the PS2 hard drive have a cover picture in +OPL/ART. Read-only.
    Returns (games with a cover, games without)."""
    session = HddSession(cfg, read_only=True)
    try:
        games, _totals = session.listing()
        name = cfg.get("hdd_test_opl", ps2hdd.OPL_PARTITION)
        there = set()
        for p in ps2pfs.partitions(session.dev):
            if p["name"] == name and p["kind"] == "files":
                fs = ps2pfs.Pfs(session.dev, p["part"])
                at = fs.find("ART")
                if at is not None:
                    there = {n.upper() for n, _where, _kind in fs.entries(at)}
        have, without = [], []
        for g in sorted(games, key=lambda g: g["title"].lower()):
            found = any(f"{g['id']}_COV{ext}".upper() in there for ext in (".jpg", ".png"))
            (have if found else without).append(g)
        return have, without
    finally:
        session.close()


# --------------------------------------------------------------------------
# game copies: good or not, duplicates, widescreen patches
# --------------------------------------------------------------------------
COPY_WORDS = {"good": "Good", "differs": "Not matching", "unlisted": "Not in list", "compressed": "-",
              "cd": "CD - n/a"}


def check_copies(games, log, on_progress=None, cancel=None, on_each=None):
    """Compare game files with the list of known-good discs. Returns counts by result."""
    db = ps2info.load_discs(download=True)
    total = sum(g["size"] for g in games) or 1
    done, counts = 0, {}
    for n, g in enumerate(games, 1):
        log(f"copy check [{n}/{len(games)}] {g['title']}...")
        result = ps2info.check_copy(
            g["id"], g["path"],
            (lambda pct, _d=done, _s=g["size"]: on_progress((_d + _s * pct / 100) * 100 / total))
            if on_progress else None, cancel, db)
        if result is None:
            log("copy check: cancelled.")
            break
        done += g["size"]
        counts[result["result"]] = counts.get(result["result"], 0) + 1
        log(f"    {g['title']}: {result['text']}" + (f"  ({result['name']})" if result["name"] else ""))
        if on_each:
            on_each()
    log(f"copy check: {counts.get('good', 0)} good, {counts.get('differs', 0)} not matching, "
        f"{counts.get('unlisted', 0)} not in the list.")
    if counts.get("differs"):
        log("'Not matching' means the file is not the same as the known-good copy of that disc: it may be "
            "damaged, cut short, patched or translated. If such a game misbehaves, download it again.")
    return counts


def get_widescreen(root, games, log, on_progress=None, cancel=None):
    """Download widescreen patches and switch each one on. Returns the number switched on."""
    on = 0
    none = []
    for i, g in enumerate(games, 1):
        if cancel is not None and cancel.is_set():
            break
        if on_progress:
            on_progress(i * 100 / len(games))
        try:
            result = ps2info.fetch_widescreen(root, g["id"])
        except (OSError, urllib.error.URLError) as e:
            log(f"widescreen: stopped, could not download ({e})")
            break
        if result == "missing":
            none.append(g["title"])
            continue
        ps2extras.set_cheats(root, g["id"], True)
        on += 1
        log(f"widescreen: {g['title']} - {ps2info.cheat_summary(root, g['id'])}, switched on")
    if none:
        log(f"widescreen: no patch exists for {len(none)} game(s): " + ", ".join(none[:12])
            + (" ..." if len(none) > 12 else ""))
    log(f"widescreen: {on} game(s) patched. Set the TV to 16:9 / wide. To turn one off again: "
        "Game tools > Game settings.")
    return on


# --------------------------------------------------------------------------
# apps and themes on the PS2 hard drive; what a library backup covers
# --------------------------------------------------------------------------
PLAYS_PATH = os.path.join(APP_DIR, "playhistory.json")


def kb_text(n):
    return f"{n / 2**20:.1f} MB" if n >= 2**20 else f"{max(n // 1024, 1)} KB"


def _opl_used(opl, folder="", depth=0):
    """Bytes of files in the PS2's settings area (folders up to three deep)."""
    total = 0
    for name, (is_dir, size) in (opl.listdir(folder) or {}).items():
        if not is_dir:
            total += size
        elif depth < 3 and " " not in name:
            total += _opl_used(opl, f"{folder}/{name}" if folder else name, depth + 1)
    return total


def _tree_for_ps2(local, remote):
    """{folder on the PS2: {name: local path}} for a local folder, or None when a name in it
    has a space (the PS2 drive tool cannot take those)."""
    out = {}
    for here, dirs, files in os.walk(local):
        rel = os.path.relpath(here, local)
        target = remote if rel == "." else remote + "/" + rel.replace(os.sep, "/")
        if any(" " in n for n in dirs + files) or " " in target:
            return None
        if files:
            out[target] = {n: os.path.join(here, n) for n in files}
    return out


def send_extras_to_hdd(cfg, log, on_progress=None):
    """Put the homebrew apps and OPL themes from the games folder into the PS2 hard drive's
    +OPL settings area (APPS and THM). Returns the number of files written."""
    root = cfg["library"]
    wanted, skipped = {}, []
    for app in ps2more.list_apps(root):
        if app["ps1"]:
            continue                                     # PS1 launchers only work for network play
        tree = _tree_for_ps2(os.path.join(root, "APPS", app["folder"]), "APPS/" + app["folder"])
        if tree is None:
            skipped.append(app["title"])
        else:
            wanted.update(tree)
    for theme in ps2more.installed_themes(root):
        tree = _tree_for_ps2(ps2more.theme_dir(root, theme["name"]), "THM/thm_" + theme["name"])
        if tree is None:
            skipped.append("theme " + theme["name"])
        else:
            wanted.update(tree)
    if skipped:
        log("PS2 hard drive: left out (a file name in it has a space): " + ", ".join(skipped))
    if not wanted:
        raise IsoError("there are no apps or themes in the games folder to send")
    session = HddSession(cfg)
    try:
        with ps2hdd.OplPartition(session.dev, log, on_progress,
                                 cfg.get("hdd_test_opl", ps2hdd.OPL_PARTITION)) as opl:
            todo = {}
            for folder, files in wanted.items():
                there = opl.listdir(folder) or {}
                new = {n: p for n, p in files.items()
                       if n not in there or there[n][1] != os.path.getsize(p)}
                if new:
                    todo[folder] = new
            count = sum(len(f) for f in todo.values())
            if not count:
                log("PS2 hard drive: apps and themes are already up to date - nothing to send.")
                return 0
            size = sum(os.path.getsize(p) for f in todo.values() for p in f.values())
            used = _opl_used(opl)
            if used + size > OPL_AREA_LIMIT:
                raise IsoError(
                    f"that would not fit: the PS2's settings area (+OPL) holds {used // 2**20} MB already "
                    f"and these files are {kb_text(size)}. Remove a theme or app from the list and try again.")
            for folder, files in todo.items():
                opl.put(folder, files)
            what = f"{count} app/theme file(s), {kb_text(size)}"
            log(f"PS2 hard drive: writing {what} (about {fmt_duration(size / (HDD_MB_PER_SEC * 2**20) + 20)})...")
            total, undo = opl.commit(BACKUP_DIR, f"{what} into {opl.partition}")
        session.bridge.cache.clear()
        log(f"PS2 hard drive: {what} written and read back correctly ({total // 1024} KB changed). "
            f"Undo file: {undo}")
        log(hdd_after(cfg) + " Apps show in OPL's Apps list; themes under "
            "Settings > Display > Theme.")
        return count
    finally:
        session.close()


NOTES_PATH = os.path.join(APP_DIR, "gamenotes.json")   # the user's own notes, by game ID


def load_notes():
    try:
        with open(NOTES_PATH, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_note(game_id, text):
    notes = load_notes()
    text = text.strip()
    if text:
        notes[game_id] = text
    else:
        notes.pop(game_id, None)
    tmp = NOTES_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(notes, f, indent=1)
    os.replace(tmp, NOTES_PATH)


def backup_sources(cfg):
    """What 'back up everything' copies: (folder or file, name inside the backup)."""
    data = "Program data"
    out = [(cfg["library"], "Games folder"), (SAVES_DIR, os.path.join(data, "saves")),
           (BACKUP_DIR, os.path.join(data, "undo"))]
    for name in ("ps2loader.json", "playhistory.json", "copychecks.json", os.path.basename(SKIPS_PATH),
                 os.path.basename(NOTES_PATH)):
        out.append((os.path.join(APP_DIR, name), os.path.join(data, name)))
    return out


# --------------------------------------------------------------------------
# live status of the console (from the game server's connections)
# --------------------------------------------------------------------------
def fmt_ago(secs):
    return f"{int(secs)} s" if secs < 90 else f"{round(secs / 60)} min"


def ps2_status(sessions, now=None):
    """Summarise server connections: (text, level) with level
    'playing', 'menu', 'silent' or 'off'."""
    now = now or time.time()
    if not sessions:
        return "PS2: not connected to the game server", "off"
    playing = [s for s in sessions if s["iso"]]
    if playing:
        s = max(playing, key=lambda s: s["read"] or s["last"])
        name = os.path.basename(s["iso"])
        m = OLD_FORMAT_RE.match(name)
        name = m.group(2) if m else os.path.splitext(name)[0]
        idle = now - (s["read"] or s["last"])
        when = "reading now" if idle < 5 else f"last read {fmt_ago(idle)} ago"
        return f"PS2 {s['peer']}: playing {name}  ({when})", "playing"
    s = max(sessions, key=lambda s: s["last"])
    idle = now - s["last"]
    if idle > 120:
        return f"PS2 {s['peer']}: connected, but silent for {fmt_ago(idle)} (switched off?)", "silent"
    return f"PS2 {s['peer']}: connected - in the OPL menu", "menu"


LIGHT_ORDER = ("server", "ps2", "link", "hdd")
# the jobs that use the PS2's hard drive while they run
HDD_JOBS = {"Send to PS2 HDD", "Copy to this PC", "Undo last change", "Memory card backup",
            "Memory card restore", "Rename on PS2", "Delete from PS2", "Check game", "Check the PS2 drive", "PS2 drive explorer",
            "Save file to PS2", "Check covers", "Artwork and settings to PS2"}


SLOTS_HELP = ("OPL's NBD server accepts only five connections each time it is started. This program uses "
              "one each time it is opened (a memory card backup or restore uses two more). When five are "
              "used, stop and start the NBD server on the PS2 before opening this program again. "
              "The count is a best guess: it starts again when the PS2's server is seen to be off.")


def status_lights(server_on, level, ps2_text, refused, ps2_on, nbd, drive, sending):
    """The four status lights: ({key: (colour, text, what to do)}, one plain sentence).
    colour is 'good' (green), 'warn' (amber), 'bad' (red) or 'muted' (grey)."""
    lights = {}
    lights["server"] = (
        ("good", "Game server: on", "The PC is offering your games. Nothing to do.") if server_on else
        ("bad", "Game server: STOPPED",
         "The PS2 cannot see your games until it runs. Check the games folder exists, then click "
         "'Restart server'. If another copy of this program is open, close it."))
    if level in ("playing", "menu") or nbd:
        ps2_on = True
    lights["ps2"] = (
        ("muted", "PS2: checking...", "") if ps2_on is None else
        ("good", "PS2: switched on", "The PS2 answers on the network. Nothing to do.") if ps2_on else
        ("muted", "PS2: off or not found",
         "Switch the PS2 on and check its network cable. If it is on, the address in the 'PS2 IP' box may be "
         "wrong - click 'Find' beside it."))
    name = ps2_text.split(": playing ", 1)[-1].split("  (")[0]
    if refused and level in ("off", "silent"):
        lights["link"] = ("bad", "Games link: login REFUSED",
                          "The PS2 used the wrong user name or password. On the PS2: OPL > Network Settings, "
                          "type the User and Password shown in this program, then OK and Save Changes.")
    elif level == "playing":
        lights["link"] = ("good", "Playing: " + name, "The PS2 is reading this game from the PC. Leave this "
                          "program open until you have finished playing.")
    elif level == "menu":
        lights["link"] = ("good", "Games link: connected", "The PS2 is in the OPL menu and can see your games.")
    elif level == "silent":
        lights["link"] = ("warn", "Games link: gone quiet",
                          "The PS2 connected earlier but has said nothing for a while. It was probably switched "
                          "off. This clears by itself.")
    else:
        lights["link"] = ("muted", "Games link: not connected",
                          "On the PS2: start OPL and open the ETH Games list. If OPL shows an error number, "
                          "click 'OPL shows an error number...' below.")
    lights["hdd"] = (
        ("good", "PS2 hard drive: plugged into this PC", "The drive is connected to this PC and ready.") if drive else
        ("good", "PS2 hard drive: in use", "A job is using the PS2 hard drive now.") if sending else
        ("warn" if hdlbridge.slots_used() >= hdlbridge.SLOTS else "good",
         f"PS2 hard drive: ready ({hdlbridge.slots_used()} of {hdlbridge.SLOTS} connections used)"
         if hdlbridge.slots_used() else "PS2 hard drive: ready to send",
         "The PS2's NBD server is running. You can send games.\n\n" + SLOTS_HELP) if nbd else
        ("muted", "PS2 hard drive: not started",
         "Only needed to send games to the PS2's own hard drive, not to play over the network. "
         "On the PS2: OPL menu > Start NBD Server, and wait for 'NBD Server running'."))
    if not server_on:
        sentence = "Game server is stopped - the PS2 cannot see your games"
    elif lights["link"][0] == "bad":
        sentence = "The PS2 tried to log in - WRONG user name or password (see the log below)"
    elif level == "playing":
        sentence = "PS2 connected - playing " + name
    elif level == "menu":
        sentence = "PS2 connected - in the OPL menu"
    elif ps2_on:
        sentence = "PS2 is on - not connected to the games yet"
    elif ps2_on is None:
        sentence = "Ready - looking for the PS2..."
    else:
        sentence = "Ready - waiting for the PS2 (it is off)"
    return lights, sentence


def keep_awake():
    """Tell Windows the PC is in use, so it does not go to sleep (call every few seconds)."""
    try:
        ctypes.windll.kernel32.SetThreadExecutionState(0x00000001)     # ES_SYSTEM_REQUIRED
    except (AttributeError, OSError):
        pass


def enable_file_drop(root, on_files):
    """Let files be dragged from Explorer onto the window. Returns a function that
    removes the hook again (call it before the window is destroyed)."""
    from ctypes import wintypes
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    lresult = ctypes.c_ssize_t
    wndproc = ctypes.WINFUNCTYPE(lresult, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
    user32.CallWindowProcW.argtypes = [ctypes.c_void_p, wintypes.HWND, wintypes.UINT,
                                       wintypes.WPARAM, wintypes.LPARAM]
    user32.CallWindowProcW.restype = lresult
    user32.SetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_void_p]
    user32.SetWindowLongPtrW.restype = ctypes.c_void_p
    shell32.DragQueryFileW.argtypes = [ctypes.c_void_p, wintypes.UINT, wintypes.LPWSTR, wintypes.UINT]
    shell32.DragQueryFileW.restype = wintypes.UINT
    shell32.DragFinish.argtypes = [ctypes.c_void_p]
    shell32.DragAcceptFiles.argtypes = [wintypes.HWND, wintypes.BOOL]
    wm_dropfiles, gwlp_wndproc = 0x0233, -4
    hooks = []                                       # (hwnd, old proc, callback kept alive)

    def hook(hwnd):
        old = [None]

        def proc(h, msg, wp, lp):
            if msg == wm_dropfiles:
                try:
                    paths = []
                    for i in range(shell32.DragQueryFileW(wp, 0xFFFFFFFF, None, 0)):
                        n = shell32.DragQueryFileW(wp, i, None, 0)
                        buf = ctypes.create_unicode_buffer(n + 1)
                        shell32.DragQueryFileW(wp, i, buf, n + 1)
                        paths.append(buf.value)
                    shell32.DragFinish(wp)
                    root.after(1, lambda: on_files(paths))
                except Exception:                    # never let an error escape into Windows
                    pass
                return 0
            return user32.CallWindowProcW(old[0], h, msg, wp, lp)

        cb = wndproc(proc)
        old[0] = user32.SetWindowLongPtrW(hwnd, gwlp_wndproc, ctypes.cast(cb, ctypes.c_void_p))
        shell32.DragAcceptFiles(hwnd, True)
        hooks.append((hwnd, old[0], cb))

    root.update_idletasks()
    for hwnd in {int(root.wm_frame(), 16), root.winfo_id()}:
        hook(hwnd)

    def unhook():
        for hwnd, old, _cb in hooks:
            user32.SetWindowLongPtrW(hwnd, gwlp_wndproc, old)
    root._file_drop_hooks = hooks                    # keep the callbacks referenced
    return unhook


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------
def cli(argv):
    cfg = load_config()
    save_config(cfg)
    cmd = argv[0]
    if cmd == "list":
        for msg in import_loose(cfg["library"]):
            print(msg)
        for g in list_library(cfg["library"]):
            print(f"{g['title'][:34]:<34} {g['id']:<12} {g['media']:<4} {fmt_size(g['size']):>9}")
    elif cmd == "add":
        for src in argv[1:]:
            try:
                def prog(done, total, _s=src):
                    print(f"\r  {os.path.basename(_s)[:40]:<40} {done * 100 // total:3d}%", end="")
                status, msg = add_game(cfg["library"], src, cfg["mode"], progress=prog)
                print(f"\r{status}: {msg}" + " " * 20)
            except (IsoError, OSError) as e:
                print(f"\rFAILED {src}: {e}")
    elif cmd == "serve":
        stamp = lambda t: print(time.strftime("%H:%M:%S"), t, flush=True)
        print(opl_settings_text(cfg), "\n", flush=True)
        make_server(cfg, stamp, verbose="-v" in argv).serve_forever()
    elif cmd == "art":
        get_artwork(cfg["library"], list_library(cfg["library"]), print)
    elif cmd == "names":
        plan = plan_names(cfg["library"], load_names(download=True))
        for g, new in plan:
            print(f"{g['title']:<34} -> {new}")
        if "--apply" in argv:
            print(f"renamed {apply_names(plan, print)} game(s)")
        else:
            print(f"{len(plan)} name(s) would change; add --apply to rename")
    elif cmd == "hdd":
        session = HddSession(cfg, read_only=True)
        try:
            print(hdd_listing_text(*session.listing()))
        finally:
            session.close()
    elif cmd == "send":
        wanted = [a.upper() for a in argv[1:] if not a.startswith("--")]
        games = [g for g in list_library(cfg["library"]) if g["id"] in wanted]
        if not games:
            print("no library game with those IDs (see: list)")
            return 1
        prog = lambda i, phase, pct, speed: print(
            f"\r  {phase} {pct:3d}%  {speed:.2f} MB/s   ", end="", flush=True)
        try:
            send_to_hdd(cfg, games, lambda t: print("\r" + t + " " * 20, flush=True), prog,
                        verify="--check" in argv)
        except HDD_ERRORS as e:
            print(f"\n{e}")
            return 1
    elif cmd == "unpack":
        # run twice a moment apart so only files that have stopped changing are taken
        stable, rejects = {}, {}
        find_archives(cfg["library"], stable, rejects)
        time.sleep(2)
        unpack_archives(find_archives(cfg["library"], stable, rejects), print, rejects)
        for msg in import_loose(cfg["library"]):
            print(msg)
    elif cmd == "memcard":
        try:
            print("saved %s (%d bytes)" % backup_memory_card(cfg))
        except HDD_ERRORS as e:
            print(e)
            return 1
    elif cmd == "hdd-covers":
        try:
            send_covers_to_hdd(cfg, print)
        except HDD_ERRORS as e:
            print(e)
            return 1
    elif cmd == "hdd-undo" and len(argv) == 2:
        session = HddSession(cfg)
        try:
            count, note = ps2hdd.restore_backup(session.dev, argv[1])
            print(f"put back {count} block(s): undid '{note}'")
        except HDD_ERRORS as e:
            print(e)
            return 1
        finally:
            session.close()
    elif cmd == "verify":
        games = [g for g in list_library(cfg["library"])
                 if GAME_ID_RE.fullmatch(g["id"]) and (len(argv) == 1 or g["id"] in argv[1:])]
        check_copies(games, print)
    elif cmd == "dupes":
        ps2info.load_discs(download=True)
        for group in ps2info.find_duplicates(list_library(cfg["library"])):
            print("same game:")
            for g in group:
                print(f"   {g['title'][:34]:<34} {g['id']:<12} {fmt_size(g['size']):>9}   "
                      f"{ps2info.language_text(ps2info.languages_of(g['id']))}")
    elif cmd == "info" and len(argv) == 2:
        ps2info.load_discs(download=True)
        print(ps2info.info_text(argv[1], load_names().get(argv[1], ""), ps2info.fetch_info(argv[1])))
    elif cmd == "check":
        print(check_text(cfg))
        print()
        print(opl_settings_text(cfg))
    elif cmd == "setup":
        print(_powershell(setup_script(cfg), elevate=True))
        print(check_text(cfg))
    elif cmd == "undo":
        print(_powershell(undo_script(cfg), elevate=True))
    else:
        print(__doc__)
        return 2
    return 0


# --------------------------------------------------------------------------
# GUI
# --------------------------------------------------------------------------
def gui():
    import tkinter as tk
    from tkinter import filedialog, messagebox, simpledialog, ttk

    cfg = load_config()
    save_config(cfg)
    events = queue.Queue()
    cancel = threading.Event()
    busy = {"on": False, "what": ""}
    held = {"session": None}                            # the drive explorer's open connection to the PS2 drive

    root = tk.Tk()
    root.title(f"PS2 Games Network Loader {VERSION}")
    icon_file = ""
    for base in (getattr(sys, "_MEIPASS", None), APP_DIR):
        icon = os.path.join(base, "ps2loader.ico") if base else ""
        if icon and os.path.exists(icon):
            icon_file = icon
            try:
                root.iconbitmap(default=icon)
            except tk.TclError:
                pass
            break
    root.geometry("1280x900")
    root.minsize(1200, 820)
    dark = cfg.get("dark")
    if dark is None:                                    # not chosen yet: follow Windows
        dark = ps2look.windows_wants_dark()
    v_dark = tk.BooleanVar(value=bool(dark))
    ps2look.apply(root, v_dark.get())

    v_lib = tk.StringVar(value=cfg["library"])
    v_ip = tk.StringVar(value=cfg["ps2_ip"])
    v_port = tk.StringVar(value=str(cfg["port"]))
    v_user = tk.StringVar(value=cfg["user"])
    v_pass = tk.StringVar(value=cfg["password"])
    v_mode = tk.StringVar(value=cfg["mode"])
    v_verify = tk.BooleanVar(value=bool(cfg.get("verify", True)))
    v_skip = tk.BooleanVar(value=bool(cfg.get("skip_filler", True)))
    v_autoart = tk.BooleanVar(value=bool(cfg.get("auto_art", True)))
    NET_CHOICE = "in the PS2 (over the network)"
    PC_CHOICE = "plugged into this PC (fast)..."
    cfg.pop("hdd_drive", None)                          # disk numbers change; always ask again
    set_hdd_mode(cfg)
    v_hddmode = tk.StringVar(value=NET_CHOICE)
    v_pc_space = tk.StringVar()
    v_ps2_space = tk.StringVar(value="PS2 drive: not read yet")
    v_filter = tk.StringVar()
    v_favs = tk.BooleanVar(value=False)
    AFTER_NOTHING, AFTER_OFF = "do nothing", "shut down this PC"
    v_after = tk.StringVar(value=AFTER_NOTHING)
    tray = {"obj": None, "hidden": False}
    trouble = {"login": 0.0, "user": "", "said": 0.0}   # the PS2's last failed login
    fresh = {"lib": None, "paths": None, "pending": []} # games that appeared since the last look
    cards = {"busy": False}
    v_found = tk.StringVar()
    v_covers = tk.BooleanVar(value=bool(cfg.get("show_covers", True)))
    thumbs = {}                       # game ID -> (file date, picture) for the list
    hdd_rows = {}                     # row in the PS2 hard drive table -> game details
    warned = set()                    # games already reported as having no English
    detail = {"id": None, "title": "", "img": None, "asked": set()}
    plays = ps2more.PlayLog(PLAYS_PATH)
    v_ps1 = tk.StringVar()
    v_status = tk.StringVar(value="Ready")
    seen = {"ps2": None, "nbd": None, "ip": None, "busy": False, "auto": False}     # what the network check last saw
    hdlbridge.slots_file(os.path.join(APP_DIR, "nbdslots.json"))
    slots_seen = {"n": hdlbridge.slots_used()}
    broken = {"games": load_pending(cfg)}               # sends that never finished, by game ID
    stop_after = threading.Event()                      # finish the game being sent, then stop
    closing = {"after": False}                          # close the program when the job ends
    lamp = {"now": {}, "widgets": {}}                               # the status lights
    v_server = tk.StringVar(value="Game server: starting...")
    v_ps2 = tk.StringVar(value="Ready - looking for the PS2...")
    v_hdd = tk.StringVar(value="Not read yet. On the PS2: OPL menu > Start NBD Server - the list then fills by itself.")
    v_queue = tk.StringVar(value="Nothing is being sent. Select games on the first tab and click "
                                 "'Send selected to PS2 HDD...'.")
    hdd_ids = None                    # game IDs on the PS2 drive, once it has been read
    seen_notes = set()                # folder notes already shown, so they are not repeated
    scan = {"stable": {}, "rejects": {}, "sig": None, "ticks": 0}
    send = {"games": [], "start": 0.0, "bytes": 0, "phase_start": 0.0, "verify": False, "state": {},
            "now": None, "live": False}

    def sync_cfg():
        cfg["library"] = v_lib.get().strip() or DEFAULTS["library"]
        cfg["ps2_ip"] = v_ip.get().strip() or DEFAULTS["ps2_ip"]
        cfg["mode"] = v_mode.get()
        cfg["verify"] = bool(v_verify.get())
        cfg["skip_filler"] = bool(v_skip.get())
        cfg["auto_art"] = bool(v_autoart.get())
        cfg["show_covers"] = bool(v_covers.get())
        try:
            port = int(v_port.get())
        except ValueError:
            port = 0
        if not 1 <= port <= 1024 or port == 445:
            # OPL's port field only goes to 1024, and Windows itself owns 445
            port = cfg["port"]
        v_port.set(str(port))
        cfg["port"] = port
        # OPL can only type plain keyboard characters, and its fields are short
        clean = lambda t: "".join(ch for ch in t if 32 < ord(ch) < 127)[:31]
        cfg["user"] = clean(v_user.get()) or DEFAULTS["user"]
        cfg["password"] = clean(v_pass.get())
        v_user.set(cfg["user"])
        v_pass.set(cfg["password"])
        save_config(cfg)

    def log(text):
        txt.configure(state="normal")
        txt.insert("end", text.rstrip() + "\n")
        txt.see("end")
        txt.configure(state="disabled")

    stamp = lambda t: events.put(("log", time.strftime("%H:%M:%S ") + t))

    def show_hdd(games, totals, when=None):
        """Fill the PS2 hard drive tab. when=None: just read from the drive; otherwise the
        time of the remembered list being shown again."""
        nonlocal hdd_ids
        hdd_ids = {g["id"] for g in games}
        if when is None and not send["live"]:
            # the drive has just been read: forget unfinished sends that left nothing on it
            for gone in [b for b in broken["games"].values() if b["id"] not in hdd_ids]:
                log(f"Nothing of '{gone['name']}' (the send that did not finish) is on the PS2 hard "
                    "drive, so there is nothing to clean up. Send it again when you like.")
                clear_pending(cfg, gone["id"])
                broken["games"].pop(gone["id"], None)
        if when is None:
            try:
                save_hddlist(cfg, games, totals)
            except OSError as e:
                log(f"(the PS2 drive's list could not be remembered for next time: {e})")
        if totals and when is None:
            cfg["hdd_last"] = dict(totals)
            save_config(cfg)
            paint_space()
        tree_hdd.delete(*tree_hdd.get_children())
        hdd_rows.clear()
        for g in sorted(games, key=lambda g: g["title"].lower()):
            bad_copy = g["id"] in broken["games"]
            row = tree_hdd.insert("", "end", values=(
                g["title"], g["id"], g["media"],
                ("INCOMPLETE - " if bad_copy else "") + fmt_size(g["size"])), tags=("broken",) if bad_copy else ())
            hdd_rows[row] = g
        summary = f"{len(games)} game(s) on the PS2 hard drive"
        if totals:
            summary += (f"   -   {totals['used'] / 1024:.1f} GB used, "
                        f"{totals['free'] / 1024:.1f} GB free of {totals['total'] / 1024:.0f} GB")
        if when is None:
            v_hdd.set(summary + time.strftime("   (read at %H:%M)"))
            log(time.strftime("%H:%M:%S ") + summary)
        else:
            day = ("today" if time.strftime("%Y%m%d") == time.strftime("%Y%m%d", time.localtime(when))
                   else time.strftime("on %d %b", time.localtime(when)))
            v_hdd.set(f"{len(games)} game(s)  -  as it was {day} at "
                      + time.strftime("%H:%M", time.localtime(when))
                      + ". It updates by itself when the PS2's NBD server is started.")

    def folder_signature():
        sig = []
        for media in ("CD", "DVD"):
            folder = os.path.join(cfg["library"], media)
            try:
                sig += sorted((media, e.name, e.stat().st_size) for e in os.scandir(folder)
                              if e.name.lower().endswith(GAME_EXT))
            except OSError:
                pass
        return sig

    def note(msg):
        if msg not in seen_notes or msg.startswith("added"):
            log(msg)
        seen_notes.add(msg)

    def thumb(game_id):
        """Small cover picture for the list, or None."""
        art = os.path.join(cfg["library"], "ART")
        for ext in (".jpg", ".png"):
            path = os.path.join(art, f"{game_id}_COV{ext}")
            try:
                stamp = os.path.getmtime(path)
            except OSError:
                continue
            if thumbs.get(game_id, (None, None))[0] != stamp:
                try:
                    from PIL import Image, ImageTk
                    img = Image.open(path).convert("RGB")
                    img.thumbnail((28, 40), Image.LANCZOS)
                    thumbs[game_id] = (stamp, ImageTk.PhotoImage(img))
                except Exception:                       # no picture support, or a bad file
                    thumbs[game_id] = (stamp, None)
            return thumbs[game_id][1]
        return None

    def apply_cover_mode():
        show = bool(v_covers.get())
        tree.configure(style="Cover.Treeview" if show else "Treeview")
        tree.column("#0", width=44 if show else 0, minwidth=44 if show else 0, stretch=False)
        tree_q.configure(style="Cover.Treeview" if show else "Treeview")
        tree_q.column("#0", width=44 if show else 0, minwidth=44 if show else 0, stretch=False)
        queue_pictures()

    def queue_word(path):
        """'Queued', 'Sending' ... for a game in the send that is running or just ended, else None."""
        games = send.get("list")
        if not games or games is not send["games"]:
            return None
        for i, q in enumerate(games):
            if q["path"] == path:
                state = send["state"].get(i, "Waiting" if send["live"] else "")
                if state in ("Waiting", WAIT_PS2):
                    return "Queued"
                if state == "Checking":
                    return "Checking"
                if state == ART_STATUS:
                    return "Sending cover"
                if state.startswith(("Sending", "Unpacking", "Looking", "Removing")):
                    return "Sending"
                if state.startswith("Done"):
                    return "Yes"
                if state.startswith("COPY"):
                    return "INCOMPLETE"
                return None
        return None

    def hdd_word(g):
        """The 'On PS2 HDD' column for one game in the list."""
        word = queue_word(g["path"])
        if word:
            return word
        if g["id"] in broken["games"]:
            return "INCOMPLETE"
        return "not read" if hdd_ids is None else ("Yes" if g["id"] in hdd_ids else "-")

    def mark_queue_words():
        """Show the send queue's progress in the games list too."""
        games = send.get("list")
        if not games or games is not send["games"]:
            return
        for q in games:
            if tree.exists(q["path"]):
                tree.set(q["path"], "hdd", hdd_word(q))

    def redraw():
        selected, top_of_view = tree.selection(), tree.yview()[0]
        tree.delete(*tree.get_children())
        total = 0
        games = list_library(cfg["library"])
        zso_mode1(games)
        check_of = {}
        words = v_filter.get().lower().split()
        favs = set(cfg.get("favourites", ()))
        favs_only = bool(v_favs.get())
        show = bool(v_covers.get())
        shown = 0
        discs = ps2info.load_discs()
        for g in games:
            total += g["size"]
            check = ps2info.saved_check(g["id"], g["path"])
            check_of[g["path"]] = check
            langs = ps2info.languages_of(g["id"], discs, (check or {}).get("name") or None)
            english = ps2info.has_english(langs)
            if english is False and g["id"] not in warned:
                warned.add(g["id"])
                log(f"Note: '{g['title']}' ({g['id']}) has NO English - it is in {', '.join(langs)}.")
            if words and not all(w in (g["title"] + " " + g["id"]).lower() for w in words):
                continue
            if favs_only and g["id"] not in favs:
                continue
            shown += 1
            on_hdd = hdd_word(g)
            picture = thumb(g["id"]) if show else None
            tags = (("noeng",) if english is False else ()) + \
                   (("badcopy",) if check and check["result"] == "differs" else ())
            tree.insert("", "end", iid=g["path"], image=picture or "", tags=tags,
                        values=("\u2605" if g["id"] in favs else "", g["title"], g["id"],
                                g["media"] + (" zso" if g.get("zso") else ""),
                                fmt_size(g["size"]),
                                ps2info.region_of(g["id"], discs) if GAME_ID_RE.fullmatch(g["id"]) else "",
                                ps2info.language_text(langs),
                                COPY_WORDS.get(check["result"], "") if check else "",
                                plays.short(g["id"]), on_hdd))
        v_found.set(f"showing {shown} of {len(games)}" if words or favs_only else "")
        paths = {g["path"] for g in games}
        if fresh["lib"] == cfg["library"] and fresh["paths"] is not None:
            for g in games:
                if (g["path"] not in fresh["paths"] and not g.get("zso") and GAME_ID_RE.fullmatch(g["id"])
                        and not check_of.get(g["path"]) and g["path"] not in fresh["pending"]):
                    fresh["pending"].append(g["path"])
        fresh["lib"], fresh["paths"] = cfg["library"], paths
        keep = [i for i in selected if tree.exists(i)]
        if keep:
            tree.selection_set(keep)
        tree.yview_moveto(top_of_view)
        scan["sig"] = folder_signature()
        v_status.set(f"{len(games)} game(s) in {cfg['library']}  -  {fmt_size(total)}"
                     "      (drag games onto this window, or put downloads in the games folder)")
        opl.configure(state="normal")
        opl.delete("1.0", "end")
        opl.insert("end", opl_settings_text(cfg))
        opl.configure(state="disabled")

    def refresh():
        sync_cfg()
        if server["key"] is not None and server_key() != server["key"]:
            if server["obj"] and server["obj"].active:  # restarting would freeze the game being played
                note("The games folder, port or login was changed while a PS2 is connected. The change "
                     "takes effect when you click 'Restart server' (that cuts the PS2 off).")
            else:
                start_server()                          # folder, port or login changed: serve the new ones
        for msg in import_loose(cfg["library"]):
            note(msg)
        redraw()
        try:
            ps2ps1.sync_launchers(cfg["library"])
        except OSError:
            pass
        redraw_ps1()
        redraw_extras()

    def on_refresh():
        scan["rejects"].clear()                         # try failed downloads again
        refresh()

    def auto_scan():
        """Every few seconds: pick up ISOs that appeared in the games folder."""
        if busy["on"]:
            return
        try:
            messages = import_loose(cfg["library"], scan["stable"], scan["rejects"])
        except OSError:
            return
        for msg in messages:
            note(msg)
        if any(m.startswith("added") for m in messages) or folder_signature() != scan["sig"]:
            redraw()
        archives = find_archives(cfg["library"], scan["stable"], scan["rejects"])
        if archives:
            run_bg(lambda: unpack_archives(archives, stamp, scan["rejects"],
                                           lambda pct: events.put(("progress", pct)), cancel),
                   "Unpack downloads", quiet=True)
        elif fresh["pending"] and cfg.get("auto_check", True):
            want, fresh["pending"] = set(fresh["pending"]), []
            todo = [g for g in list_library(cfg["library"]) if g["path"] in want
                    and not ps2info.saved_check(g["id"], g["path"])]

            def job():
                stamp(f"new game(s): checking {len(todo)} against the list of known-good discs...")
                check_copies(todo, stamp, lambda pct: events.put(("progress", pct)), cancel,
                             lambda: events.put(("redraw", None)))
                bad = [g["title"] for g in todo
                       if (ps2info.saved_check(g["id"], g["path"]) or {}).get("result") == "differs"]
                if bad:
                    events.put(("alert", ("New game may be a bad copy",
                                          "Not the same as the known-good disc:\n\n  " + "\n  ".join(bad[:8])
                                          + "\n\nThe file may be damaged, cut short, patched or translated. "
                                          "If the game shows a white or black screen or freezes, "
                                          "get a fresh copy.")))
            if todo:
                run_bg(job, "Check new games", quiet=True)

    def drop_held():
        """Close the drive explorer's connection to the PS2 drive, if it has one open."""
        session, held["session"] = held["session"], None
        if session:
            try:
                session.close()
            except Exception:                           # it may already be dead
                pass

    def run_bg(fn, what="job", quiet=False):
        if busy["on"]:
            if not quiet:
                if busy["what"] == "PS2 hard drive":    # the automatic read when the PS2 is first seen
                    messagebox.showinfo(
                        "One moment",
                        "Please wait a few seconds: the program is connecting to the PS2 and reading "
                        "what is on its hard drive.\n\nThen click again.")
                else:
                    messagebox.showinfo(
                        "One moment",
                        f"The program is still busy with '{busy['what']}'.\n\n"
                        "Please wait for that to finish (the bar at the bottom shows how far it is), "
                        "then click again.")
            return False
        if what != "PS2 drive explorer":
            drop_held()                                 # the PS2 takes one connection at a time
        busy["on"], busy["what"], busy["since"] = True, what, time.time()
        cancel.clear()

        def work():
            try:
                fn()
            except HDD_ERRORS as e:
                events.put(("log", time.strftime("%H:%M:%S ") + f"{what}: {admin_hint(str(e))}"))
                events.put(("alert", (what, admin_hint(str(e)))))
            except Exception as e:                      # surface, never swallow
                events.put(("log", admin_hint(f"ERROR in {what}: {e!r}")))
                if "740" in repr(e) or "requires elevation" in repr(e):
                    events.put(("alert", (what, admin_hint(str(e)))))
            events.put(("done", None))
        threading.Thread(target=work, daemon=True).start()
        return True

    # ---- send queue display ----
    def queue_set(games, verify):
        send.update(games=games, start=time.time(), verify=verify, state={}, sent_bytes=0)
        tree_q.delete(*tree_q.get_children())
        for i, g in enumerate(games):
            tree_q.insert("", "end", iid=str(i), values=(g["title"], fmt_size(g["size"]), "Waiting"))
        queue_pictures()
        mark_queue_words()
        v_queue.set("Contacting the PS2...")
        tabs.select(tab_q)
        if v_covers.get():                              # covers not on the PC yet: fetch them quietly
            ids = [g["id"] for g in games if g.get("id")]
            root_dir = cfg["library"]

            def fetch():
                for game_id in ids:
                    try:
                        if fetch_cover(root_dir, game_id) == "added":
                            events.put(("call", queue_pictures))
                    except (OSError, urllib.error.URLError):
                        pass
            threading.Thread(target=fetch, daemon=True).start()

    def queue_pictures():
        """Put each game's small cover in the send queue (when covers are shown)."""
        show = bool(v_covers.get())
        for i, g in enumerate(send["games"]):
            if tree_q.exists(str(i)):
                picture = thumb(g["id"]) if show and g.get("id") else None
                tree_q.item(str(i), image=picture or "")

    WAIT_PS2 = "Waiting for the PS2"
    WAIT_PS2_SECS = 30 * 60

    def queue_status(i, text):
        send["state"][i] = text
        mark_queue_words()
        if tree_q.exists(str(i)):
            tree_q.set(str(i), "status", text)
            tree_q.see(str(i))
        if text.startswith(("Done", "COPY", "FAILED", "Cancelled", "Not ", "Already", "Skipped", REMOVED)):
            waiting = [s for s in send["state"].values()
                       if s in ("Waiting", WAIT_PS2, "Sending", "Checking", "Copying", ART_STATUS)]
            if not waiting and len(send["state"]) == len(send["games"]):
                done = sum(1 for s in send["state"].values() if s.startswith("Done"))
                v_queue.set(f"Finished: {done} game(s) done in "
                            f"{fmt_duration(time.time() - send['start'])}.")

    def queue_progress(i, phase, pct, speed):
        bar_set(pct)
        games = send["games"]
        g = games[i]
        doing = {"send": "Sending", "check": "Checking", "copy": "Copying"}[phase]
        if tree_q.exists(str(i)):
            tree_q.set(str(i), "status", f"{doing} {pct}%")
        rate = lambda mbps, fallback: (mbps if mbps > 0.05 else fallback) * 1024 * 1024
        left_here = g["size"] * (100 - pct) / 100 / rate(speed, HDD_MB_PER_SEC if phase == "send"
                                                         else HDD_READ_MB_PER_SEC)
        if phase == "send" and send["verify"]:
            left_here += g["size"] / rate(0, HDD_READ_MB_PER_SEC)
        waiting = [games[j] for j, s in send["state"].items() if s == "Waiting"]
        left_rest = sum(w["size"] for w in waiting) / rate(0, HDD_MB_PER_SEC if phase != "copy"
                                                           else HDD_READ_MB_PER_SEC)
        if send["verify"]:
            left_rest += sum(w["size"] for w in waiting) / rate(0, HDD_READ_MB_PER_SEC)
        position = sorted(send["state"]).index(i) + 1 if i in send["state"] else i + 1
        text = (f"{doing} {g['title']}  -  {pct}%  at "
                f"{speed:.2f} MB/s  -  about {fmt_duration(left_here)} left for this game")
        if waiting:
            text += f", {fmt_duration(left_here + left_rest)} for everything ({len(waiting)} waiting)"
        v_queue.set(text)
        v_status.set(f"PS2 hard drive: game {position} of {len(send['state'])}  -  " + text)

    # A job that cannot say how far it is (deleting, renaming, reading the drive...) shows a
    # moving bar and a counting line instead, so it never looks as if nothing is happening.
    working = {"on": False, "pct": 0, "said": None}

    def bar_set(pct):
        working["pct"] = pct
        if pct and working["on"]:
            working_off()
        if not working["on"]:
            bar["value"] = pct

    def working_off():
        if working["on"]:
            working["on"] = False
            bar.stop()
            bar.configure(mode="determinate")
            bar["value"] = working["pct"]
        if working["said"] is not None:
            if v_status.get() == working["said"]:       # put back what the line said before
                v_status.set(working["before"])
            working["said"] = None

    def working_show():
        """Called ten times a second while the window is up."""
        if not busy["on"] or working["pct"]:
            return
        secs = time.time() - busy.get("since", time.time())
        if secs < 0.7:                                  # quick jobs: no flicker
            return
        if not working["on"]:
            working["on"] = True
            bar.configure(mode="indeterminate")
            bar.start(15)
        if busy["what"] == "Send to PS2 HDD":           # its own line already says what it is doing
            return
        text = f"Working: {busy['what']}{'.' * (int(secs * 2) % 4)}   ({int(secs)} s)"
        if working["said"] is None:
            working["before"] = v_status.get()
        elif v_status.get() != working["said"]:         # something else wrote the line: keep that for later
            working["before"] = v_status.get()
        working["said"] = text
        v_status.set(text)

    def pump():
        try:
            try:
                while True:
                    kind, val = events.get_nowait()
                    if kind == "log":
                        log(val)
                    elif kind == "progress":
                        bar_set(val)
                    elif kind == "hdd":
                        show_hdd(*val)
                        redraw()
                        if not send["state"] or busy["what"] != "Send to PS2 HDD":
                            tabs.select(tab_hdd)
                    elif kind == "hddquiet":            # read by itself: do not change tab
                        show_hdd(*val)
                        redraw()
                    elif kind == "queue":
                        queue_set(*val)
                    elif kind == "qstat":
                        queue_status(*val)
                    elif kind == "qprog":
                        queue_progress(*val)
                    elif kind == "alert":
                        messagebox.showwarning(val[0], val[1])
                    elif kind == "info":
                        messagebox.showinfo(val[0], val[1])
                    elif kind == "names":
                        confirm_names(val)
                    elif kind == "redraw":
                        redraw()
                    elif kind == "call":
                        val()
                    elif kind == "details":
                        if val == detail["id"]:
                            show_details(detail["id"], detail["title"])
                    elif kind == "done":
                        busy["on"] = False
                        bar_set(0)
                        working_off()
                        refresh()
                        if closing["after"]:
                            root.after(1500, force_close)
            except queue.Empty:
                pass
            working_show()
        finally:
            root.after(100, pump)                       # keep going whatever happened above

    def tick():
        """Once a second: console status, keep the PC awake, watch the games folder."""
        try:
            scan["ticks"] += 1
            if scan["ticks"] % 10 == 1:
                paint_space()
            srv = server["obj"]
            sessions = srv.status() if srv else []
            text, level = ps2_status(sessions)
            if plays.update(sessions):
                redraw()                                    # a game has just counted as played
            hdd_job = busy["on"] and busy["what"] in HDD_JOBS
            if scan["ticks"] % 10 == 2 and not seen["busy"]:
                seen["busy"] = True                      # is the PS2 on? is its NBD server started?

                # once the NBD server has been seen, look in on it only once a minute: every
                # look is a visit the PS2 has to deal with
                seldom = seen["nbd"] is True and scan["ticks"] % 60 != 2

                def probe(ip=cfg["ps2_ip"], linked=level in ("playing", "menu"),
                          quiet=(level == "playing" or bool(busy["on"]) or held["session"] is not None
                                 or seldom)):
                    try:
                        # never knock on the NBD port while a game is playing, a job is running or
                    # the drive explorer has its connection open
                        nbd = None if quiet else hdlbridge.nbd_port_open(ip, 10809, 1.0)
                        on = True if (linked or nbd) else ps2tools.ping(ip)
                        if seen["ip"] == ip or seen["ip"] is None:
                            seen["ps2"] = on
                            if nbd is not None:
                                seen["nbd"] = nbd
                            elif not on:
                                seen["nbd"] = False
                        seen["ip"] = ip
                    except Exception as e:              # surface, never swallow
                        stamp(f"(the check for the PS2 failed: {e!r})")
                    finally:
                        seen["busy"] = False
                threading.Thread(target=probe, daemon=True).start()
            if seen["nbd"] is False:
                seen["auto"] = False                    # NBD went away: read again when it comes back
            elif seen["nbd"] and not seen["auto"] and not busy["on"] and not drive_mode(cfg):
                seen["auto"] = True
                run_bg(auto_read_hdd, "PS2 hard drive", quiet=True)
            if seen["ip"] not in (None, cfg["ps2_ip"]):
                seen["ps2"] = seen["nbd"] = seen["ip"] = None      # the address was changed: look again
            if hdlbridge.slots_used() != slots_seen["n"]:
                slots_seen["n"] = n_used = hdlbridge.slots_used()
                if n_used >= hdlbridge.SLOTS:
                    log(f">>> PS2 connections used: {n_used} of {hdlbridge.SLOTS} - this is the last one. Everything "
                        "works as long as this program stays open. Before you open the program again, stop "
                        "and start the NBD server on the PS2 (OPL's server accepts only five connections "
                        "each time it is started).")
                elif n_used:
                    log(f"PS2 connections used since its NBD server started: about {n_used} of {hdlbridge.SLOTS} "
                        "(one for each time this program is opened).")
            lights, sentence = status_lights(
                server["obj"] is not None, level, text, time.time() - trouble["login"] < 120,
                seen["ps2"], seen["nbd"], bool(drive_mode(cfg)), bool(hdd_job))
            lamp["now"] = lights
            v_ps2.set(sentence)
            worst = "bad" if any(v[0] == "bad" for v in lights.values()) else lights["link"][0]
            ps2_label.configure(foreground=ps2look.now[worst])
            for key, (colour, words, _advice) in lights.items():
                dot, label = lamp["widgets"][key]
                dot.configure(background=ps2look.now["bg"])
                dot.itemconfigure("dot", fill=ps2look.now[colour] if colour != "muted" else ps2look.now["border"])
                label.configure(text=words, foreground=ps2look.now["text" if colour != "muted" else "muted"])
            if scan["ticks"] % 30 == 7 and level != "playing" and not cards["busy"]:
                cards["busy"] = True                    # dated safety copies of the virtual memory cards

                def copy_cards(lib=cfg["library"]):
                    try:
                        for card in ps2tools.vmc_backup_pass(lib):
                            stamp(f"saves: a safety copy of virtual memory card '{card}' was made")
                    except Exception as e:              # surface, never swallow
                        stamp(f"(safety copies of the virtual memory cards failed: {e!r})")
                    finally:
                        cards["busy"] = False
                threading.Thread(target=copy_cards, daemon=True).start()
            if scan["ticks"] % 20 == 0 and (busy["on"] or level == "playing"):
                keep_awake()                                # a long send or a game in play
            if scan["ticks"] % 3 == 0:
                auto_scan()
            if tray["hidden"] and tray["obj"]:
                tray["obj"].tip(v_queue.get() if busy["what"] == "Send to PS2 HDD" and busy["on"]
                                else v_status.get())
        finally:
            root.after(1000, tick)                       # keep going whatever happened above

    # ---- adding games ----
    def add_files(paths):
        paths = [p for p in paths if p.lower().endswith(GAME_EXT)]
        if not paths:
            return
        sync_cfg()
        try:
            ensure_library(cfg["library"])
            need = sum(os.path.getsize(p) for p in paths
                       if cfg["mode"] == "copy" or not same_volume(p, cfg["library"]))
            free = shutil.disk_usage(cfg["library"]).free
        except OSError:
            need = free = 0
        if need and need + (1 << 30) > free:
            messagebox.showwarning(
                "Not enough room",
                f"These {len(paths)} game(s) need {fmt_size(need)} and the games drive has only "
                f"{fmt_size(free)} free.\n\nNothing was added. Free some space or pick fewer games.")
            return

        def job():
            for i, src in enumerate(paths, 1):
                if cancel.is_set():
                    break
                events.put(("log", f"[{i}/{len(paths)}] {os.path.basename(src)}"))
                try:
                    status, msg = add_game(
                        cfg["library"], src, cfg["mode"], cancel=cancel,
                        progress=lambda d, t: events.put(("progress", d * 100 / t)))
                    events.put(("log", f"    {status}: {msg}"))
                except (IsoError, OSError) as e:
                    events.put(("log", f"    FAILED: {e}"))
            events.put(("log", "Finished."))
        run_bg(job, "Add games")

    def isos_in(folder):
        found = []
        for base, _dirs, files in os.walk(folder):
            found += [os.path.join(base, f) for f in files if f.lower().endswith(GAME_EXT)]
        return sorted(found)

    def on_drop(paths):
        isos, skipped = [], []
        for p in paths:
            if os.path.isdir(p):
                isos += isos_in(p)
            elif p.lower().endswith(GAME_EXT):
                isos.append(p)
            elif p.lower().endswith(ps2extras.ARCHIVE_EXT):
                log(f"'{os.path.basename(p)}' is an archive: put it in the games folder "
                    f"({cfg['library']}) and it is unpacked and added by itself.")
            else:
                skipped.append(os.path.basename(p))
        if skipped:
            log("not .iso files, ignored: " + ", ".join(skipped[:8]) + (" ..." if len(skipped) > 8 else ""))
        if isos:
            tabs.select(tab_pc)
            add_files(isos)
        elif not skipped:
            log("nothing to add in what was dropped (no .iso files).")

    def on_add_files():
        add_files(filedialog.askopenfilenames(
            title="Choose PS2 game files",
            filetypes=[("PS2 games", "*.iso *.zso"), ("All files", "*.*")]))

    def on_add_folder():
        folder = filedialog.askdirectory(title="Folder containing PS2 ISO files")
        if not folder:
            return
        found = isos_in(folder)
        if not found:
            messagebox.showinfo("No ISOs", "No .iso files in that folder.")
            return
        add_files(found)

    def on_remove():
        sel = tree.selection()
        if not sel:
            return
        if not messagebox.askyesno(
                "Remove", f"Delete {len(sel)} game file(s) from the library folder?\n\n"
                "Hard-linked games only lose the library entry; your original ISO stays."):
            return
        for path in sel:
            try:
                os.remove(path)
                log(f"removed {os.path.basename(path)}")
            except OSError as e:
                log(f"could not remove {os.path.basename(path)}: {e}")
        refresh()

    def on_rename():
        sel = tree.selection()
        if len(sel) != 1:
            messagebox.showinfo("Rename", "Select one game in the list first.")
            return
        path = sel[0]
        old, gid = tree.set(path, "title"), tree.set(path, "id")
        new = simpledialog.askstring("Rename", f"Title shown in OPL (max {NAME_MAX} chars):",
                                     initialvalue=old, parent=root)
        if not new:
            return
        new = clean_title(new + ".iso")
        prefix = f"{gid}." if GAME_ID_RE.fullmatch(gid) else ""
        try:
            os.rename(path, os.path.join(os.path.dirname(path), f"{prefix}{new}{path[-4:]}"))
        except OSError as e:
            messagebox.showerror("Rename", str(e))
        refresh()

    def on_fix_names():
        sync_cfg()

        def job():
            stamp("names: getting the list of proper game names...")
            events.put(("names", plan_names(cfg["library"], load_names(download=True))))
        run_bg(job, "Fix names")

    def confirm_names(plan):
        if not plan:
            messagebox.showinfo("Fix all names",
                                "Nothing to fix: no game has a cut-off, ALL-CAPITALS or "
                                "'X, The' style name.")
            return
        sample = "\n".join(f"  {g['title']}   ->   {new}" for g, new in plan[:20])
        more = f"\n  ... and {len(plan) - 20} more" if len(plan) > 20 else ""
        if messagebox.askyesno(
                "Fix all names",
                f"Tidy the names of {len(plan)} game(s)? These were cut off at OPL's "
                f"{NAME_MAX}-character limit, written in capitals, or back to front.\n\n"
                f"{sample}{more}\n\nOnly the names in the games folder change; your original files "
                "keep their names."):
            count = apply_names(plan, log)
            log(f"names: {count} game(s) renamed.")
            redraw()

    def on_browse():
        folder = filedialog.askdirectory(title="Games library folder (this gets shared)")
        if folder:
            v_lib.set(os.path.normpath(folder))
            scan["stable"].clear()
            scan["rejects"].clear()
            refresh()

    def on_check():
        sync_cfg()
        run_bg(lambda: events.put(("log", "--- check ---\n" + check_text(cfg))), "Check")

    def on_setup():
        sync_cfg()
        if not messagebox.askyesno(
                "Allow the PS2 through the firewall",
                "This changes Windows settings (administrator prompt):\n\n"
                f"  - allows TCP port {cfg['port']} in from {cfg['ps2_ip']} only\n"
                "  - removes the unused Windows share, account and port-445 rule\n"
                "    from the earlier setup, and makes Windows require SMB\n"
                "    signing again (its default)\n\n"
                "'Undo firewall setup' removes the rule again. Continue?"):
            return

        def job():
            events.put(("log", "--- firewall setup ---\n" + _powershell(setup_script(cfg), elevate=True)))
            events.put(("log", "--- state after setup ---\n" + check_text(cfg)))
        run_bg(job, "Firewall setup")

    def on_undo():
        sync_cfg()
        if messagebox.askyesno("Undo firewall setup",
                               "Remove the firewall rule that lets the PS2 in?\n\n"
                               "Your games folder is not touched."):
            run_bg(lambda: events.put(
                ("log", "--- undo ---\n" + _powershell(undo_script(cfg), elevate=True))), "Undo firewall")

    def on_get_art():
        sync_cfg()
        sel = set(tree.selection())
        games = [g for g in list_library(cfg["library"]) if not sel or g["path"] in sel]
        run_bg(lambda: get_artwork(cfg["library"], games, stamp,
                                   lambda pct: events.put(("progress", pct)), cancel), "Cover art")

    def selected_games():
        sel = set(tree.selection())
        return [g for g in list_library(cfg["library"]) if g["path"] in sel]

    def on_favourite():
        games = selected_games()
        if not games:
            messagebox.showinfo("Favourites", "Select one or more games in the list first.")
            return
        favs = set(cfg.get("favourites", ()))
        ids = {g["id"] for g in games if GAME_ID_RE.fullmatch(g["id"])}
        if not ids:
            messagebox.showinfo("Favourites", "That game has no game ID, so it cannot be starred.")
            return
        if ids <= favs:
            favs -= ids                                 # all starred already: take the stars off
        else:
            favs |= ids
        cfg["favourites"] = sorted(favs)
        save_config(cfg)
        redraw()

    def on_more_art():
        sync_cfg()
        games = selected_games() or list_library(cfg["library"])
        run_bg(lambda: get_artwork(cfg["library"], games, stamp,
                                   lambda pct: events.put(("progress", pct)), cancel, extras=True),
               "More artwork")

    def on_convert(to_zso):
        sync_cfg()
        games = [g for g in selected_games() if bool(g.get("zso")) != to_zso]
        if not games:
            messagebox.showinfo("Compress games" if to_zso else "Decompress games",
                                "Select one or more " + ("uncompressed" if to_zso else "compressed (zso)")
                                + " games in the list first.")
            return
        total = sum(g["size"] for g in games)
        if to_zso:
            linked = sum(1 for g in games if os.stat(g["path"]).st_nlink > 1)
            text = (f"Compress {len(games)} game(s), {fmt_size(total)}, to OPL's ZSO format?\n\n"
                    "Typically saves 10-40% of disk space; some games barely shrink.\n"
                    "Compressed games still play over the network on OPL 1.2 or newer, but they\n"
                    "cannot be sent to the PS2 hard drive until decompressed again.\n")
            if linked:
                text += (f"\nNote: {linked} of these share their file with your original ISO "
                         "(a hard link). Compressing makes a new file, so space is only saved "
                         "once you delete the original yourself.\n")
            text += "\nThis has not been tried on your PS2 yet - compress one game and test it first."
        else:
            text = f"Turn {len(games)} compressed game(s) back into normal .iso files?"
        if not messagebox.askyesno("Compress games" if to_zso else "Decompress games", text):
            return

        def job():
            before = after = 0
            for n, g in enumerate(games, 1):
                if cancel.is_set():
                    break
                stamp(f"{'compressing' if to_zso else 'decompressing'} [{n}/{len(games)}] {g['title']}...")
                try:
                    new = ps2extras.convert_game(g["path"], to_zso,
                                                 lambda pct: events.put(("progress", pct)), cancel)
                except ps2extras.ExtraError as e:
                    stamp(f"    {g['title']}: {e}")
                    continue
                before += g["size"]
                after += os.path.getsize(new)
                stamp(f"    {g['title']}: {fmt_size(g['size'])} -> {fmt_size(os.path.getsize(new))}")
            if before:
                stamp(f"done: {fmt_size(before)} -> {fmt_size(after)} "
                      f"({after * 100 // before}% of the size before)")
        run_bg(job, "Compress games" if to_zso else "Decompress games")

    def on_check_copies():
        sync_cfg()
        games = [g for g in (selected_games() or list_library(cfg["library"]))
                 if GAME_ID_RE.fullmatch(g["id"])]
        todo = [g for g in games if not g.get("zso") and not ps2info.saved_check(g["id"], g["path"])]
        if not todo:
            messagebox.showinfo("Check game copies",
                                "These games have already been checked - see the 'Copy' column.\n"
                                "(Compressed games must be decompressed to be checked.)")
            return
        total = sum(g["size"] for g in todo)
        if not messagebox.askyesno(
                "Check game copies",
                f"Compare {len(todo)} game(s), {fmt_size(total)}, with the public list of known-good "
                "PS2 discs?\n\n"
                "Each file is read once from start to end, so this takes a few minutes. Nothing is "
                "changed and nothing about your files is sent anywhere.\n\n"
                "Results go in the 'Copy' column:\n"
                "  Good - exactly the same as the original disc\n"
                "  Not matching - damaged, cut short, patched or translated\n"
                "  Not in list - nobody has recorded that disc"):
            return
        run_bg(lambda: check_copies(todo, stamp, lambda pct: events.put(("progress", pct)), cancel,
                                    lambda: events.put(("redraw", None))), "Check game copies")

    def on_widescreen():
        sync_cfg()
        games = [g for g in (selected_games() or list_library(cfg["library"]))
                 if GAME_ID_RE.fullmatch(g["id"])]
        if not games:
            return
        if not messagebox.askyesno(
                "Widescreen patches",
                f"Look for a widescreen patch for {len(games)} game(s) and switch on the ones found?\n\n"
                "A patch makes the game draw a true 16:9 picture (set the TV to wide). They are made "
                "by fans: most work well, a few cause glitches. Not every game has one.\n\n"
                "Each patch is a small cheat file in the CHT folder. You can switch one off again in "
                "Game tools > Game settings."):
            return
        run_bg(lambda: get_widescreen(cfg["library"], games, stamp,
                                      lambda pct: events.put(("progress", pct)), cancel),
               "Widescreen patches")

    def on_duplicates():
        sync_cfg()
        groups = ps2info.find_duplicates(list_library(cfg["library"]))
        if not groups:
            messagebox.showinfo("Find duplicate games", "No game is in the games folder twice.")
            return
        win = tk.Toplevel(root)
        win.title("Duplicate games")
        win.transient(root)
        win.geometry("860x420")
        ttk.Label(win, padding=8, wraplength=830, justify="left",
                  text="These games are in the games folder more than once (another region or language, "
                       "or both a normal and a compressed copy). Select the copies you do not want and "
                       "click Remove. 'Frees' is the disk space you really get back: 0 means the file is "
                       "shared with your original ISO, which stays where it is.").pack(anchor="w")
        cols = (("title", "Title", 300, "w"), ("id", "Game ID", 100, "w"), ("region", "Region", 70, "w"),
                ("lang", "Language", 170, "w"), ("size", "Size", 80, "e"), ("frees", "Frees", 80, "e"))
        table = ttk.Treeview(win, columns=[c[0] for c in cols], show="tree headings", selectmode="extended")
        table.column("#0", width=20, stretch=False)
        for c, text, w, anchor in cols:
            table.heading(c, text=text)
            table.column(c, width=w, anchor=anchor, stretch=(c == "title"))
        table.pack(fill="both", expand=True, padx=8)

        def fill():
            table.delete(*table.get_children())
            found = ps2info.find_duplicates(list_library(cfg["library"]))
            for n, group in enumerate(found):
                top_row = table.insert("", "end", iid=f"group{n}", open=True,
                                       values=(f"{len(group)} copies", "", "", "", "", ""))
                for g in group:
                    table.insert(top_row, "end", iid=g["path"], values=(
                        g["title"] + (" (compressed)" if g.get("zso") else ""), g["id"],
                        ps2info.region_of(g["id"]), ps2info.language_text(ps2info.languages_of(g["id"])),
                        fmt_size(g["size"]), fmt_size(g["frees"]) if g["frees"] else "0"))
            return found

        def remove():
            paths = [i for i in table.selection() if not i.startswith("group")]
            if not paths:
                messagebox.showinfo("Duplicate games", "Select the copies to remove first.", parent=win)
                return
            if not messagebox.askyesno(
                    "Duplicate games", f"Delete {len(paths)} game file(s) from the games folder?\n\n"
                    + "\n".join("  " + os.path.basename(p) for p in paths[:12]), parent=win,
                    icon="warning", default="no"):
                return
            for path in paths:
                try:
                    os.remove(path)
                    log(f"removed {os.path.basename(path)}")
                except OSError as e:
                    log(f"could not remove {os.path.basename(path)}: {e}")
            refresh()
            if not fill():
                win.destroy()
        row = ttk.Frame(win, padding=8)
        row.pack(fill="x")
        ttk.Button(row, text="Close", command=win.destroy).pack(side="right")
        ttk.Button(row, text="Remove selected copies...", command=remove).pack(side="right", padx=6)
        fill()
        return win

    # ---- details panel ----
    def show_details(game_id, title):
        detail.update(id=game_id, title=title)
        picture = None
        for ext in (".jpg", ".png"):
            path = os.path.join(cfg["library"], "ART", f"{game_id}_COV{ext}")
            if os.path.exists(path):
                try:
                    from PIL import Image, ImageTk
                    img = Image.open(path).convert("RGB")
                    img.thumbnail((140, 200), Image.LANCZOS)
                    picture = ImageTk.PhotoImage(img)
                except Exception:
                    pass
                break
        detail["img"] = picture
        cover_label.configure(image=picture or "", text="" if picture else "(no cover yet)")
        valid = bool(GAME_ID_RE.fullmatch(game_id or ""))
        info = ps2info.cached_info(game_id) if valid else {}
        match = [g for g in list_library(cfg["library"]) if g["id"] == game_id]
        check = ps2info.saved_check(game_id, match[0]["path"]) if match else None
        text = ps2info.info_text(game_id, title, info, check)
        if valid:
            cheat = ps2info.cheat_summary(cfg["library"], game_id)
            if cheat:
                text += f"\n\nCheat file: {cheat} - " + \
                        ("ON" if ps2extras.cheats_enabled(cfg["library"], game_id) else "off")
            card = ps2extras.vmc_of(cfg["library"], game_id)
            if card:
                text += f"\nSaves: on this PC (VMC\\{card}.bin)"
            if match:
                text += "\n\n" + plays.long(game_id)
            mine = load_notes().get(game_id)
            if mine:
                text += "\n\nYour notes: " + mine
        info_box.configure(state="normal")
        info_box.delete("1.0", "end")
        info_box.insert("end", text)
        info_box.tag_add("head", "1.0", "1.end")
        info_box.configure(state="disabled")
        if valid and info is None and game_id not in detail["asked"]:
            detail["asked"].add(game_id)

            def lookup():
                try:
                    ps2info.fetch_info(game_id)
                except Exception as e:                  # offline: the panel just stays short
                    ps2info._info_db()[game_id] = {"opl": None}
                    stamp(f"(could not look up details for {game_id}: {e})")
                events.put(("details", game_id))
            threading.Thread(target=lookup, daemon=True).start()

    def on_pick_pc(_event=None):
        sel = tree.selection()
        if sel and tree.exists(sel[0]):
            title, gid = tree.set(sel[0], "title"), tree.set(sel[0], "id")
            show_details(gid, title)

    def on_pick_hdd(_event=None):
        sel = tree_hdd.selection()
        if sel and sel[0] in hdd_rows:
            show_details(hdd_rows[sel[0]]["id"], hdd_rows[sel[0]]["title"])

    def on_game_settings():
        games = selected_games()
        if len(games) != 1 or not GAME_ID_RE.fullmatch(games[0]["id"]):
            messagebox.showinfo("Game settings", "Select one game in the list first.")
            return None
        return open_settings(games[0], network=True)

    def on_hdd_settings():
        sel = [row for row in tree_hdd.selection() if row in hdd_rows]
        if len(sel) != 1:
            messagebox.showinfo("Game settings",
                                "Click 'Read PS2 hard drive' and select one game in this list first.")
            return None
        return open_settings(hdd_rows[sel[0]], network=False)

    def open_settings(game, network):
        sync_cfg()
        lib = cfg["library"]
        current = ps2extras.game_settings(lib, game["id"])
        win = tk.Toplevel(root)
        win.title(f"Game settings - {game['title']}")
        win.transient(root)
        win.resizable(False, False)
        body = ttk.Frame(win, padding=12)
        body.pack(fill="both", expand=True)
        ttk.Label(body, text=f"{game['title']}   ({game['id']})",
                  font=("Segoe UI", 10, "bold")).pack(anchor="w")
        ttk.Label(body, wraplength=520, text=(
            "Used when this game is played over the network. Leave everything off unless the game "
            "has a problem." if network else
            "For the copy on the PS2's hard drive. After saving, click 'Send artwork, settings and "
            "cheats to PS2 HDD...' to put the settings on the PS2.")).pack(anchor="w", pady=(2, 8))
        box = ttk.LabelFrame(body, text="Compatibility modes", padding=8)
        box.pack(fill="x")
        mode_vars = {}
        for number, name, hint in ps2extras.COMPAT_MODES:
            mode_vars[number] = tk.BooleanVar(value=number in current["modes"])
            row = ttk.Frame(box)
            row.pack(fill="x", anchor="w")
            ttk.Checkbutton(row, text=name, variable=mode_vars[number], width=28).pack(side="left")
            ttk.Label(row, text=hint, style="Muted.TLabel").pack(side="left")
        shape = ttk.LabelFrame(body, text="Picture shape the game is told the TV has", padding=8)
        shape.pack(fill="x", pady=8)
        v_aspect = tk.StringVar(value=ps2extras.ASPECTS[current["aspect"]])
        ttk.Combobox(shape, textvariable=v_aspect, values=ps2extras.ASPECTS, state="readonly",
                     width=24).pack(side="left")
        ttk.Label(shape, text="  only games with a built-in widescreen mode react to this",
                  style="Muted.TLabel").pack(side="left")

        cheat = ttk.LabelFrame(body, text="Cheats and widescreen patch", padding=8)
        cheat.pack(fill="x")
        was_cheat = ps2extras.cheats_enabled(lib, game["id"])
        v_cheat = tk.BooleanVar(value=was_cheat)
        v_cheat_file = tk.StringVar()

        def describe():
            summary = ps2info.cheat_summary(lib, game["id"])
            v_cheat_file.set(f"CHT\\{game['id']}.cht: {summary}" if summary else
                             f"No cheat file for this game yet (CHT\\{game['id']}.cht).")
        describe()
        ttk.Label(cheat, textvariable=v_cheat_file, style="Muted.TLabel", wraplength=500).pack(anchor="w")
        row = ttk.Frame(cheat)
        row.pack(fill="x", pady=(4, 0))
        ttk.Checkbutton(row, text="Use the cheat file when this game starts",
                        variable=v_cheat).pack(side="left")

        def get_patch():
            try:
                result = ps2info.fetch_widescreen(lib, game["id"])
            except (OSError, urllib.error.URLError) as e:
                messagebox.showwarning("Widescreen patch", f"Could not download: {e}", parent=win)
                return
            if result == "missing":
                messagebox.showinfo("Widescreen patch",
                                    "Nobody has made a widescreen patch for this game.", parent=win)
                return
            describe()
            v_cheat.set(True)
        ttk.Button(row, text="Get widescreen patch", command=get_patch).pack(side="right")
        ttk.Button(row, text="Choose cheats...",
                   command=lambda: open_cheats(game, win, lambda: (describe(), v_cheat.set(
                       ps2extras.cheats_enabled(lib, game["id"]))))).pack(side="right", padx=6)

        was_card = bool(ps2extras.vmc_of(lib, game["id"]))
        v_card = tk.BooleanVar(value=was_card)
        if network:
            card = ttk.LabelFrame(body, text="Saves", padding=8)
            card.pack(fill="x", pady=8)
            ttk.Checkbutton(card, text="Keep this game's saves on this PC (its own 8 MB virtual memory card)",
                            variable=v_card).pack(anchor="w")
            ttk.Label(card, style="Muted.TLabel", wraplength=500,
                      text="The game then saves to a file in the VMC folder instead of the real card. "
                           "Saves already on the real card are not moved across.").pack(anchor="w")
        buttons = ttk.Frame(body)
        buttons.pack(fill="x", pady=(8, 0))

        def save():
            modes = {n for n, v in mode_vars.items() if v.get()}
            path = ps2extras.save_game_settings(lib, game["id"], modes,
                                                ps2extras.ASPECTS.index(v_aspect.get()))
            extra = ""
            if v_cheat.get() != was_cheat:
                ps2extras.set_cheats(lib, game["id"], v_cheat.get())
            if v_cheat.get():
                extra += ", cheat file ON"
                if not ps2info.cheat_summary(lib, game["id"]):
                    extra += " (but there is no cheat file yet)"
            if network and v_card.get() != was_card:
                made = ps2extras.set_vmc(lib, game["id"], v_card.get())
                extra += f", saves on this PC ({os.path.basename(made)})" if made else ", saves on the real card"
            log(f"settings for {game['title']}: modes {sorted(modes) or 'none'}, picture "
                f"'{v_aspect.get()}'{extra}  ({os.path.relpath(path, lib)})")
            win.destroy()
            if detail["id"] == game["id"]:
                show_details(game["id"], game["title"])
        ttk.Button(buttons, text="Save", command=save, style="Accent.TButton").pack(side="right")
        ttk.Button(buttons, text="Cancel", command=win.destroy).pack(side="right", padx=6)
        win.grab_set()
        win.controls = {"modes": mode_vars, "aspect": v_aspect, "cheat": v_cheat, "card": v_card,
                        "save": save, "get_patch": get_patch}
        return win

    # ---- PS2 hard drive ----
    def read_hdd(session=None):
        """Background-thread helper: read the PS2 drive's game list into the HDD tab."""
        own = session is None
        session = session or HddSession(cfg, read_only=True)
        try:
            events.put(("hdd", session.listing()))
        finally:
            if own:
                session.close()

    def auto_read_hdd():
        """The PS2's NBD server has just come up: read the game list without being asked."""
        try:
            session = HddSession(cfg, read_only=True)
            try:
                events.put(("hddquiet", session.listing()))
            finally:
                session.close()
        except HDD_ERRORS as e:
            stamp(f"(the PS2 hard drive list could not be read automatically: {e})")

    def add_to_send(games):
        """A send is running: put more games at the end of its queue."""
        title = "Add to the send queue"
        if cancel.is_set() or stop_after.is_set() or closing["after"]:
            messagebox.showinfo(title, "The send is being stopped, so nothing can be added to it.")
            return
        queue, more = send["list"], send["more"]
        there = {g["path"] for g in queue}
        new = [g for g in games if g["path"] not in there]
        if not new:
            messagebox.showinfo(title, "Already in the send queue.")
            tabs.select(tab_q)
            return
        total = sum(send_size(g) for g in new)
        if not messagebox.askyesno(
                title,
                f"A send is running. Add {len(new)} more game(s), {fmt_size(total)}, to the end of its queue?\n\n"
                + "\n".join("    " + g["title"] for g in new[:12])
                + (f"\n    ... and {len(new) - 12} more" if len(new) > 12 else "")
                + f"\n\nAbout {hdd_estimate(new, send['verify'])} more. They are sent after the games already "
                "waiting, with the same settings. A game that is already on the PS2, or that there is no "
                "room for, is left out and the queue says so."):
            return
        with more["lock"]:
            if not more["open"]:
                messagebox.showinfo(title, "The send has just finished. Click Send again to send these.")
                return
            first = len(queue)
            queue.extend(new)
        for i, g in enumerate(new, first):
            send["state"][i] = "Waiting"
            tree_q.insert("", "end", iid=str(i), values=(g["title"], fmt_size(g["size"]), "Waiting"))
        queue_pictures()
        mark_queue_words()
        tabs.select(tab_q)
        log(f"Added to the send queue: {', '.join(g['title'] for g in new)}")

    def on_queue_remove():
        """Take games that are still waiting out of the running send's queue."""
        title = "Remove from the send queue"
        picked = [int(r) for r in tree_q.selection()]
        more = send.get("more")
        if not (busy["on"] and busy["what"] == "Send to PS2 HDD" and more and send["live"]):
            messagebox.showinfo(title, "No send is running, so there is nothing to remove.")
            return
        if not picked:
            messagebox.showinfo(title, "Click the game(s) in the queue below first, then click Remove.\n\n"
                                       "Only games that are still waiting can be removed.")
            return
        took, kept = [], []
        with more["lock"]:
            for i in picked:
                if (more["open"] and i not in more["started"] and i not in more["drop"]
                        and send["state"].get(i, "Waiting") in ("Waiting", WAIT_PS2)):
                    more["drop"].add(i)
                    took.append(i)
                else:
                    kept.append(i)
        for i in took:
            queue_status(i, REMOVED)
        tree_q.selection_remove(*tree_q.selection())
        if took:
            log("Removed from the send queue: " + ", ".join(send["list"][i]["title"] for i in took))
        if kept:
            messagebox.showinfo(
                title,
                (f"{len(took)} game(s) removed.\n\n" if took else "")
                + "Not removed, because only games still waiting can be:\n\n"
                + "\n".join(f"    {send['list'][i]['title']}  ({send['state'].get(i, '?')})" for i in kept[:12])
                + "\n\nTo stop the game being sent now, use Cancel.")

    def on_send_hdd():
        sync_cfg()
        games = selected_games()
        if not games:
            messagebox.showinfo("Send to PS2 HDD", "Select one or more games in the list first.")
            return
        if busy["on"] and busy["what"] == "Send to PS2 HDD" and send.get("more") and send["live"]:
            add_to_send(games)
            return
        verify = cfg["verify"]
        total = sum(send_size(g) for g in games)
        last = cfg.get("hdd_last")
        need = sum(hdd_space_needed(send_size(g)) for g in games)
        if last and need > last["free"] << 20 and not messagebox.askyesno(
                "Send to PS2 HDD",
                f"These {len(games)} game(s) need about {need / 2**30:.1f} GB on the PS2 drive, and it "
                f"had only {last['free'] / 1024:.1f} GB free when it was last read.\n\n"
                "They will probably not fit. Try anyway?", icon="warning", default="no"):
            return
        set_hdd_mode(cfg)
        over_network = not drive_mode(cfg) and not cfg.get("hdd_test_image")
        if drive_mode(cfg):
            how = (".\n\nThe games go straight onto the PS2 drive plugged into this PC "
                   f"(disk {cfg['hdd_drive']}).\n\n")
        elif over_network and not seen["nbd"]:
            how = (" (the PS2's network is slow).\n\n"
                   "THE PS2 IS NOT READY YET: its hard drive light above is grey.\n"
                   "On the PS2: OPL menu > Start NBD Server, and wait for 'NBD Server running'.\n"
                   "You can click Yes now - the send waits and starts by itself when the PS2 is ready.\n\n")
        else:
            how = (" (the PS2's network is slow"
                   + ("; blank filler in a game is left out to save time" if cfg.get("skip_filler", True) else "")
                   + ").\n\n"
                   "Before you click Yes, on the PS2: OPL menu > Start NBD Server,\n"
                   "and wait for 'NBD Server running'. Leave the PS2 on that screen.\n"
                   "This PC is kept awake until it finishes.\n\n")
        if not messagebox.askyesno(
                "Send to PS2 HDD",
                f"Copy {len(games)} game(s), {fmt_size(total)}, onto the PS2's internal hard drive?\n\n"
                f"Estimated time: about {hdd_estimate(games, verify)}"
                + (" including the check of each copy" if verify else "")
                + how
                + ("Each game's cover, settings and cheats follow it (about 2 minutes more per game).\n\n"
                   if cfg.get("auto_art", True) else "") +
                "The free space on the PS2 is checked first; nothing is sent if the\n"
                "games do not all fit.\n\n"
                "'Cancel' stops after the game being sent; a game cannot be\n"
                "interrupted part-way without leaving a broken entry."):
            return
        start_send(games, verify)

    def start_send(games, verify):
        if busy["on"] and busy["what"] == "PS2 hard drive":
            # the automatic read of the PS2 drive is still running: wait for it, then carry on
            waiting = send.get("start_soon")
            if waiting is not None and waiting is not games:
                # Send was clicked again before the first one could start: one send, all the games
                there = {g["path"] for g in waiting}
                waiting.extend(g for g in games if g["path"] not in there)
                return True
            if waiting is None:
                games = send["start_soon"] = list(games)
                log("One moment: connecting to the PS2 and reading its hard drive. The send starts by itself.")
                v_queue.set("One moment: connecting to the PS2 and reading its hard drive. "
                            "The send starts by itself in a few seconds...")
                tabs.select(tab_q)
            root.after(500, lambda: start_send(games, verify))
            return True
        send["start_soon"] = None
        stop_after.clear()
        games = list(games)
        more = {"lock": threading.Lock(), "open": True, "drop": set(), "started": set(),
                "skip_check": threading.Event(), "no_check": False}
        send.update(list=games, more=more)

        def job():
            last = {"t": 0.0}
            send["live"] = True

            def prog(i, phase, pct, speed):
                send["now"] = (i, phase, pct)
                events.put(("qprog", (i, phase, pct, speed)))
                if time.time() - last["t"] > 120:
                    last["t"] = time.time()
                    stamp(f"    {games[i]['title']}: {'sending' if phase == 'send' else 'checking'} "
                          f"{pct}%  {speed:.2f} MB/s")
            events.put(("queue", (games, verify)))
            send["finished"] = False
            told = {}                                   # the last status given to each game

            def qstat(i, text):
                told[i] = text
                if text == ART_STATUS or not text.startswith(("Sending", "Checking")):
                    send["now"] = None                  # between games: nothing is part-written
                events.put(("qstat", (i, text)))

            def give_up(text):
                for i in range(len(games)):
                    if told.get(i, "Waiting") in ("Waiting", WAIT_PS2):
                        qstat(i, text)
            try:
                if not nbd_ready(cfg):
                    # the NBD server is not running: wait for it instead of failing
                    for i in range(len(games)):
                        qstat(i, WAIT_PS2)
                    events.put(("call", lambda: v_queue.set(
                        "Waiting for the PS2. On the PS2: OPL menu > Start NBD Server. "
                        "The send starts by itself. (Cancel to give up.)")))
                    stamp("The PS2's NBD server is not running yet. On the PS2: OPL menu > Start NBD Server "
                          "and wait for 'NBD Server running'. If the PS2 already says it is running, "
                          "stop it and start it again (OPL's server can stop answering while still "
                          "saying 'running'). The send will start by itself "
                          f"(it waits up to {WAIT_PS2_SECS // 60} minutes; click Cancel to give up).")
                    began = time.time()
                    while not nbd_ready(cfg):
                        if cancel.wait(3):
                            give_up("Cancelled")
                            stamp("Stopped waiting for the PS2, as requested. Nothing was sent.")
                            return
                        if time.time() - began > WAIT_PS2_SECS:
                            give_up("Not sent - PS2 not reachable")
                            stamp(f"The PS2's NBD server did not start within {WAIT_PS2_SECS // 60} "
                                  "minutes, so nothing was sent. Start it and click Send again.")
                            return
                    stamp("The PS2 is ready - starting the send.")
                    time.sleep(2)                       # let the PS2 finish starting its server
                    for i in range(len(games)):
                        qstat(i, "Waiting")
                    events.put(("call", lambda: v_queue.set("Contacting the PS2...")))
                try:
                    send_to_hdd(cfg, games, stamp, prog, cancel, qstat, verify, stop_after,
                                art=bool(cfg.get("auto_art", True)), more=more)
                except HDD_ERRORS:
                    # nothing may be left saying "Waiting" when the job has stopped
                    give_up("Not sent - PS2 not reachable" if not told or
                            all(t in ("Waiting", WAIT_PS2) for t in told.values()) else "Not sent")
                    raise
                send["finished"] = True
            finally:
                with more["lock"]:
                    more["open"] = False
                for i in range(len(games)):             # added after the send had already stopped
                    if i not in told:
                        qstat(i, "Not sent")
                send["now"] = None
                broken["games"] = load_pending(cfg)
                send["live"] = False
                try:
                    read_hdd()
                except HDD_ERRORS:
                    pass
                events.put(("call", after_queue))
        return run_bg(job, "Send to PS2 HDD")

    def ask_broken():
        """At start-up: one or more sends did not finish last time. Offer to put them right."""
        games = sorted(broken["games"].values(), key=lambda b: b["when"])
        if not games or busy["on"]:
            return
        library = {g["id"]: g for g in list_library(cfg["library"])}
        here = [library[b["id"]] for b in games if b["id"] in library]
        gone = [b for b in games if b["id"] not in library]
        why = lambda b: "failed its check" if b["why"] == "bad" else "did not finish"
        names = "\n".join(f"    {b['name']}  (the send {why(b)})" for b in games)
        log(">>> Not properly on the PS2 hard drive since last time:\n" + names + "\n"
            "Send again to put it right (anything left on the PS2 is removed first).")
        if gone:
            messagebox.showwarning(
                "Unfinished send",
                "Not properly on the PS2 hard drive since last time:\n\n"
                + "\n".join(f"    {b['name']}  (the send {why(b)})" for b in gone) +
                "\n\nNo longer in the games folder on this PC, so it cannot be sent again. "
                "If it shows on the 'Games on the PS2 hard drive' tab, delete it there.")
        if not here:
            return
        if not messagebox.askyesno(
                "Unfinished send",
                "Not properly on the PS2 hard drive since last time:\n\n"
                + "\n".join(f"    {b['name']}  (the send {why(b)})" for b in games if b["id"] in library) +
                "\n\nIt will not play as it is.\n\n"
                "Send again now? (Anything left of it on the PS2 is removed first.)\n\n"
                "On the PS2: OPL menu > Start NBD Server. If it is not running yet, the program waits for it.\n\n"
                "(If you say No, it stays marked INCOMPLETE; sending it again later does the same thing.)"):
            return
        sync_cfg()
        set_hdd_mode(cfg)
        start_send(here, cfg["verify"])

    def queue_summary():
        """Result of the last send, one line per game."""
        lines = [f"{send['state'].get(i, '?'):<22} {g['title']}" for i, g in enumerate(send["games"])]
        return "\n".join(lines)

    def after_queue():
        states = list(send["state"].values())
        done = sum(1 for s in states if s.startswith("Done"))
        bad = sum(1 for s in states if s.startswith(("FAILED", "COPY", "Not ")))
        headline = f"{done} game(s) sent" + (f", {bad} NOT sent" if bad else "")
        try:                                            # a record that survives a shutdown
            with open(os.path.join(APP_DIR, "lastsend.txt"), "w", encoding="utf-8") as f:
                f.write(time.strftime("%Y-%m-%d %H:%M  ") + headline + "\n\n" + queue_summary() + "\n\n"
                        + txt.get("1.0", "end"))
        except OSError:
            pass
        if tray["obj"] and tray["hidden"]:
            tray["obj"].balloon("PS2 Loader has finished", headline)
        redraw()                                        # the INCOMPLETE mark may have changed
        if closing["after"]:
            return                                      # the program is about to close itself
        if v_after.get() != AFTER_OFF or cancel.is_set():
            return
        v_after.set(AFTER_NOTHING)                      # one time only
        if not send.get("finished") or bad or not done:
            log("This PC was NOT shut down, because not everything was sent - see the lines above.")
            show_window()
            return
        plays.save()
        if not ps2tools.shutdown_pc(90):
            log("Windows refused the shut down request.")
            return
        log(time.strftime("%H:%M:%S ") + "Finished - this PC shuts down in 90 seconds "
            "(the result is saved in lastsend.txt).")
        show_window()
        win = tk.Toplevel(root)
        win.title("Shutting down")
        win.transient(root)
        win.attributes("-topmost", True)
        left = {"n": 90}
        v_count = tk.StringVar()
        ttk.Label(win, text="Finished: " + headline + ".", style="Title.TLabel").pack(padx=24, pady=(18, 6))
        ttk.Label(win, textvariable=v_count).pack(padx=24, pady=4)

        def stop():
            ps2tools.cancel_shutdown()
            log("Shut down cancelled.")
            left["n"] = -1
            win.destroy()

        def count():
            if left["n"] < 0 or not win.winfo_exists():
                return
            v_count.set(f"This PC shuts down in {left['n']} seconds.")
            left["n"] = max(0, left["n"] - 1)
            win.after(1000, count)
        ttk.Button(win, text="Don't shut down", command=stop, style="Accent.TButton").pack(pady=(8, 18))
        win.protocol("WM_DELETE_WINDOW", stop)
        count()

    def show_window():
        if tray["hidden"]:
            tray["hidden"] = False
            root.deiconify()
            root.lift()
            if tray["obj"]:
                tray["obj"].hide()

    def on_hide():
        """Tuck the window away; an icon by the clock brings it back."""
        if tray["obj"] is None:
            try:
                tray["obj"] = ps2tools.Tray(root, icon_file, show_window)
            except Exception as e:                      # the icon is a convenience only
                log(f"(the icon by the clock is not available: {e})")
                root.iconify()
                return
        if not tray["obj"].show(v_status.get()):
            root.iconify()
            return
        tray["hidden"] = True
        root.withdraw()
        tray["obj"].balloon("PS2 Loader is still working",
                            "Click this icon to bring the window back.")

    def on_net_test():
        """Measure the link to the PS2 and say what to fix."""
        sync_cfg()
        ip = cfg["ps2_ip"]

        def drive_read(nbytes):
            if not hdlbridge.kept_open() or drive_mode(cfg) or cfg.get("hdd_test_image"):
                return 0                                # not connected: do not use up a PS2 connection
            dev = hdlbridge.connect(ip)
            try:
                for at in range(0, nbytes, hdlbridge.BLOCK):
                    dev.read((64 << 20) + at, hdlbridge.BLOCK)
                return nbytes
            finally:
                dev.close()

        def job():
            srv = server["obj"]
            advice = ps2tools.network_test(ip, stamp, srv.read_speed if srv else None, drive_read)
            if advice:
                stamp("Network test - what to do:\n" + "\n".join("  - " + a for a in advice))
            else:
                stamp("Network test: nothing wrong found with the link to the PS2.")
            text = ("\n\n".join(advice) if advice else
                    "Nothing wrong was found with the link between this PC and the PS2.\n\n"
                    "If a game still stutters, try Mode 1 (Accurate reads) in its Game settings, or "
                    "'Problems with this game' on the Game tools menu.")
            events.put(("call", lambda: messagebox.showinfo("Network speed test", text + "\n\nThe figures are in the log.")))
        run_bg(job, "Network speed test")

    def zso_mode1(games):
        """Compressed games need OPL's Mode 1 to run: turn it on once for each (it can be turned off again)."""
        done = set(cfg.get("zso_mode1", ()))
        new = [g for g in games if g.get("zso") and GAME_ID_RE.fullmatch(g["id"]) and g["id"] not in done]
        if not new:
            return
        for g in new:
            try:
                now = ps2extras.game_settings(cfg["library"], g["id"])
                if 1 not in now["modes"]:
                    ps2extras.save_game_settings(cfg["library"], g["id"], now["modes"] | {1}, now["aspect"])
                    log(f"{g['title']}: it is compressed (.zso), so Mode 1 (Accurate reads) was turned on in its "
                        "Game settings - compressed games usually need it. You can turn it off there.")
            except OSError as e:
                log(f"{g['title']}: could not turn on Mode 1 for this compressed game ({e})")
                continue
            done.add(g["id"])
        cfg["zso_mode1"] = sorted(done)
        save_config(cfg)

    # ---- "What's wrong?" ----
    def on_whats_wrong(focus=None):
        sync_cfg()
        win = tk.Toplevel(root)
        win.title("What's wrong?")
        win.transient(root)
        win.geometry("760x560")
        v_head = tk.StringVar(value="Checking... (a few seconds)")
        ttk.Label(win, textvariable=v_head, style="Title.TLabel").pack(anchor="w", padx=16, pady=(14, 6))
        row = ttk.Frame(win, padding=12)
        row.pack(side="bottom", fill="x")
        box = ps2look.flat(tk.Text(win, wrap="word", font=("Segoe UI", 10), state="disabled",
                                   padx=10, pady=8))
        box.pack(fill="both", expand=True, padx=16)
        alive = lambda: bool(win.winfo_exists())

        def show(results):
            if not alive():
                return
            pal = ps2look.now
            box.tag_configure("good", foreground=pal["good"], font=("Segoe UI", 10, "bold"))
            box.tag_configure("warn", foreground=pal["warn"], font=("Segoe UI", 10, "bold"))
            box.tag_configure("bad", foreground=pal["bad"], font=("Segoe UI", 10, "bold"))
            box.tag_configure("advice", lmargin1=58, lmargin2=58, foreground=pal["muted"])
            box.configure(state="normal")
            box.delete("1.0", "end")
            if focus and focus in lamp["now"]:
                colour, words, advice = lamp["now"][focus]
                box.tag_configure("muted", foreground=pal["muted"], font=("Segoe UI", 10, "bold"))
                box.tag_configure("plain", lmargin1=10, lmargin2=10)
                box.insert("end", "  The light you clicked:  ", "muted")
                box.insert("end", words + "\n", colour)
                if advice:
                    box.insert("end", advice + "\n", "plain")
                box.insert("end", "\n  Everything else that was checked:\n", "muted")
            order = {"bad": 0, "warn": 1, "good": 2}
            for level, title, advice in sorted(results, key=lambda r: order[r[0]]):
                box.insert("end", {"good": "  OK     ", "warn": "  CHECK  ", "bad": "  FIX    "}[level], level)
                box.insert("end", title + "\n")
                if advice:
                    box.insert("end", advice + "\n", "advice")
            box.configure(state="disabled")
            bad = sum(1 for r in results if r[0] == "bad")
            warn = sum(1 for r in results if r[0] == "warn")
            v_head.set(f"{bad} thing(s) to fix" + (f", {warn} to look at" if warn else "") if bad
                       else ("Nothing is broken" + (f" - {warn} thing(s) worth a look" if warn else "")))
            again.configure(state="normal")

        def run():
            again.configure(state="disabled")
            v_head.set("Checking... (a few seconds)")
            srv = server["obj"]
            sessions = srv.status() if srv else []
            if ps2_status(sessions)[1] not in ("playing", "menu"):
                sessions = []                           # a connection that has gone quiet does not count
            games_now = list_library(cfg["library"]) if os.path.isdir(cfg["library"]) else []
            count = len(games_now)
            snapshot = dict(cfg)

            def work():
                try:
                    tools_found = {name: bool(ps2extras.find_tool(name))
                                   for name in ("hdl_dump.exe", "maxcso.exe", "7zr.exe", "pfsshell.exe")}
                    results = ps2tools.diagnose(
                        snapshot, local_ip_for(snapshot["ps2_ip"]), srv is not None, sessions, count,
                        tools_found, ps2tools.firewall_rule_ok(FIREWALL_RULE, snapshot["port"], snapshot["ps2_ip"]), is_admin())
                    results += ps2tools.library_problems(snapshot["library"], games_now)
                    ago = time.time() - trouble["login"]
                    if ago < 600:
                        results.append(("bad", f"The PS2 was refused {max(1, round(ago / 60))} min ago: wrong user "
                                        "name or password",
                                        f"On the PS2: OPL > Network Settings, set User to {snapshot['user']} and "
                                        f"Password to {snapshot['password']} exactly, then OK and Save Changes."))
                except Exception as e:                  # surface, never swallow
                    results = [("bad", "The check itself failed", repr(e))]
                events.put(("call", lambda: show(results)))
            threading.Thread(target=work, daemon=True).start()

        again = ttk.Button(row, text="Check again", command=run)
        again.pack(side="left")
        ttk.Button(row, text="OPL shows an error number...", command=lambda: on_error_help(win)).pack(
            side="left", padx=6)
        ttk.Button(row, text="Close", command=win.destroy).pack(side="right")
        win.controls = {"box": box}
        run()

    # ---- games on a NAS ----
    def on_nas():
        sync_cfg()
        win = tk.Toplevel(root)
        win.title("Games on a NAS")
        win.transient(root)
        win.geometry("780x560")
        ttk.Label(win, text="Keep the games on a NAS", style="Title.TLabel").pack(anchor="w", padx=16, pady=(14, 2))
        ttk.Label(win, text="Type the NAS folder for your PS2 games (or Browse to it under Network), "
                            "then click Check.", style="Muted.TLabel").pack(anchor="w", padx=16)
        row = ttk.Frame(win, padding=(16, 8))
        row.pack(fill="x")
        current = cfg["library"] if ps2tools.split_unc(cfg["library"]) else "\\\\"
        v_path = tk.StringVar(value=cfg.get("nas_path") or current)
        entry = ttk.Entry(row, textvariable=v_path)
        entry.pack(side="left", fill="x", expand=True)

        def browse():
            folder = filedialog.askdirectory(title="Games folder on the NAS", parent=win)
            if folder:
                v_path.set(os.path.normpath(folder))
        ttk.Button(row, text="Browse...", command=browse).pack(side="left", padx=4)
        nav = ttk.Frame(win, padding=12)
        nav.pack(side="bottom", fill="x")
        box = ps2look.flat(tk.Text(win, wrap="word", font=("Consolas", 9), state="disabled", padx=8, pady=6))
        box.pack(fill="both", expand=True, padx=16)
        state = {"info": None}
        alive = lambda: bool(win.winfo_exists())

        def put(text):
            box.configure(state="normal")
            box.delete("1.0", "end")
            box.insert("end", text)
            box.configure(state="disabled")

        def show(info):
            if not alive():
                return
            state["info"] = info
            put(ps2tools.nas_text(info, cfg["user"]))
            check_btn.configure(state="normal")
            use_btn.configure(state="normal" if info["reachable"] else "disabled")

        def check():
            path = os.path.normpath(v_path.get().strip())
            if len(path) < 3:
                return
            check_btn.configure(state="disabled")
            use_btn.configure(state="disabled")
            put("Checking " + path + " ...")
            def work():
                try:
                    info = ps2tools.nas_info(path)
                except Exception as e:                  # surface, never swallow
                    info = dict(ps2tools.nas_info(""), error=f"the check failed ({e})")
                events.put(("call", lambda: show(info)))
            threading.Thread(target=work, daemon=True).start()

        def use():
            info = state["info"]
            if not info or not info["reachable"]:
                return
            if busy["on"]:
                messagebox.showinfo("Busy", f"Wait for '{busy['what']}' to finish.", parent=win)
                return
            if not info["writable"] and not messagebox.askyesno(
                    "Games on a NAS", "This PC cannot write to that folder, so games cannot be added "
                    "or renamed from here.\n\nUse it anyway?", parent=win, default="no"):
                return
            if not messagebox.askyesno(
                    "Games on a NAS",
                    f"Use this as the games folder?\n\n{info['path']}\n\n"
                    f"Your present folder ({cfg['library']}) and its games are left as they are; "
                    "nothing is moved. You can switch back any time with Browse...", parent=win):
                return
            cfg["nas_path"] = info["path"]
            v_lib.set(info["path"])
            scan["stable"].clear()
            scan["rejects"].clear()
            refresh()
            start_server()
            win.destroy()
            log(f"Games folder is now {info['path']} (on the NAS).")

        check_btn = ttk.Button(nav, text="Check", command=check, style="Accent.TButton")
        check_btn.pack(side="left")
        use_btn = ttk.Button(nav, text="Use this as my games folder", command=use, state="disabled")
        use_btn.pack(side="left", padx=6)
        ttk.Button(nav, text="Close", command=win.destroy).pack(side="right")
        entry.bind("<Return>", lambda _e: str(check_btn.cget("state")) == "normal" and check())
        put("WAY 1: this program serves the games from the NAS to the PS2 (this PC stays on).\n"
            "WAY 2: the PS2 reads the NAS by itself (this PC can be off) - the NAS must allow "
            "the old 'SMB1'.\n\nClick Check to see what your NAS allows and what to type into OPL.")
        if ps2tools.split_unc(v_path.get()) :
            check()

    def on_list_hdd():
        sync_cfg()
        run_bg(read_hdd, "PS2 hard drive")

    def selected_hdd_game():
        sel = tree_hdd.selection()
        if len(sel) != 1:
            messagebox.showinfo("PS2 hard drive",
                                "Click 'Read PS2 hard drive' and select one game in this list first.")
            return None
        title, gid, _media, size = tree_hdd.item(sel[0], "values")
        return {"title": title, "id": gid, "size": size}

    def on_hdd_copy():
        games = [hdd_rows[row] for row in tree_hdd.selection() if row in hdd_rows]
        if not games:
            messagebox.showinfo("Copy to this PC",
                                "Click 'Read PS2 hard drive', then select the games to copy "
                                "(Ctrl-click or Shift-click for several).")
            return
        sync_cfg()
        on_pc = {g["id"] for g in list_library(cfg["library"])}
        todo = [g for g in games if g["id"] not in on_pc]
        if not todo:
            messagebox.showinfo("Copy to this PC", "The selected games are already in the games folder on this PC.")
            return
        total = sum(g["size"] for g in todo)
        if not messagebox.askyesno(
                "Copy to this PC",
                f"Copy {len(todo)} game(s), {fmt_size(total)}, from the PS2's hard drive into "
                f"{cfg['library']}?\n\n"
                f"Estimated time: about {fmt_duration(total / (HDD_READ_MB_PER_SEC * 1024 * 1024))}.\n"
                "Nothing on the PS2 is changed. 'Cancel' stops straight away and removes the "
                "unfinished file.\n\n" + hdd_where(cfg)):
            return

        def job():
            events.put(("queue", (games, False)))
            copy_from_hdd(cfg, games, stamp,
                          lambda i, phase, pct, speed: events.put(("qprog", (i, phase, pct, speed))),
                          cancel, lambda i, text: events.put(("qstat", (i, text))))
        run_bg(job, "Copy to this PC")

    def on_hdd_undo():
        found = latest_undo()
        if not found:
            messagebox.showinfo("Undo last change",
                                "There is nothing to undo: no delete or cover-art change has been "
                                "saved by this program.")
            return
        if not messagebox.askyesno(
                "Undo last change",
                f"Put the PS2's hard drive back to how it was before this change?\n\n    {found[1]}\n\n"
                "This only works if nothing else has changed that part of the drive since; "
                "the program checks, and refuses if it has.\n\n"
                + hdd_where(cfg),
                icon="warning", default="no"):
            return
        sync_cfg()

        def job():
            what = undo_last(cfg)
            stamp(f"PS2 hard drive: undone - {what}")
            read_hdd()
        run_bg(job, "Undo last change")

    def on_memcard():
        sync_cfg()
        if not messagebox.askyesno(
                "Back up memory card",
                "Copy the whole memory card in slot 1 of the PS2 to a file in the 'saves' folder "
                "next to this program?\n\n"
                "Nothing on the card is changed. It holds your game saves and Free McBoot.\n\n"
                "The PS2 must be on the 'NBD Server running' screen."):
            return

        def job():
            stamp("memory card: reading...")
            path, size = backup_memory_card(cfg, 0, lambda pct: events.put(("progress", pct)), cancel)
            stamp(f"memory card: {size // 1024} KB saved to {path}")
            events.put(("info", ("Back up memory card", f"Saved {size // 1024} KB to:\n{path}")))
        run_bg(job, "Memory card backup")

    def on_mem_restore():
        sync_cfg()
        path = filedialog.askopenfilename(
            title="Memory card backup to put back on the PS2",
            initialdir=SAVES_DIR if os.path.isdir(SAVES_DIR) else APP_DIR,
            filetypes=[("Memory card backup", "*.bin"), ("All files", "*.*")])
        if not path:
            return
        try:
            with open(path, "rb") as f:
                about = ps2extras.check_card_image(f.read())
        except (OSError, ps2extras.ExtraError) as e:
            messagebox.showerror("Restore memory card", f"{os.path.basename(path)}\n\n{e}")
            return
        if not messagebox.askyesno(
                "Restore memory card",
                f"Write this backup over the memory card in slot 1 of the PS2?\n\n"
                f"    {os.path.basename(path)}\n    {about}\n\n"
                "EVERYTHING on the card is replaced by what is in the backup: saves made since the "
                "backup are lost, and Free McBoot is replaced by the copy in the backup.\n\n"
                "First the card is copied as it is now to the 'saves' folder, so this can be "
                "reversed by restoring that file. Only the parts that differ are written, then "
                "everything is read back and compared.\n\n"
                "Do NOT switch off the PS2 or close this program until it says it has finished.\n\n"
                "This has not been tried on a real PS2 yet. The PS2 must be on the "
                "'NBD Server running' screen. Continue?",
                icon="warning", default="no"):
            return

        def job():
            count, safety = restore_memory_card(cfg, path, 0, lambda pct: events.put(("progress", pct)),
                                                cancel, stamp)
            text = (f"{count} block(s) written and read back correctly." if count else
                    "The card already matches the backup - nothing needed writing.")
            stamp(f"memory card: restore finished. {text}")
            events.put(("info", ("Restore memory card",
                                 f"Finished. {text}\n\nThe card as it was before is saved in:\n{safety}")))
        run_bg(job, "Memory card restore")

    def on_hdd_rename():
        game = selected_hdd_game()
        if not game:
            return
        new = simpledialog.askstring("Rename on the PS2 hard drive",
                                     f"New title for this game (max {NAME_MAX} chars):",
                                     initialvalue=game["title"], parent=root)
        new = ascii_name(new or "")[:NAME_MAX].rstrip(" .-")
        if not new or new == game["title"]:
            return
        sync_cfg()

        def job():
            session = HddSession(cfg)
            try:
                session.rename(game["title"], new)
                stamp(f"PS2 hard drive: renamed '{game['title']}' to '{new}'")
                read_hdd(session)
            finally:
                session.close()
        run_bg(job, "Rename on PS2")

    def on_hdd_delete():
        game = selected_hdd_game()
        if not game:
            return
        if not messagebox.askyesno(
                "Delete from the PS2 hard drive",
                f"Delete this game from the PS2's hard drive?\n\n    {game['title']}\n"
                f"    {game['id']},  {game['size']}\n\n"
                "The game disappears from HDD Games and its space becomes free.\n"
                "Games on this PC are not touched. To get it back you would send it again.",
                icon="warning", default="no"):
            return
        sync_cfg()

        def job():
            session = HddSession(cfg)
            try:
                freed, undo = session.delete(game["id"], game["title"])
                clear_pending(cfg, game["id"])
                broken["games"].pop(game["id"], None)
                stamp(f"PS2 hard drive: deleted '{game['title']}', {fmt_size(freed)} freed. "
                      f"Undo file: {undo}")
                read_hdd(session)
            finally:
                session.close()
        run_bg(job, "Delete from PS2")

    def on_hdd_check():
        game = selected_hdd_game()
        if not game:
            return
        sync_cfg()
        match = [g for g in list_library(cfg["library"]) if g["id"] == game["id"]]
        if not match:
            messagebox.showinfo("Check against PC copy",
                                f"There is no game with ID {game['id']} in the games folder on this PC "
                                "to compare with.")
            return
        iso = match[0]
        if not messagebox.askyesno(
                "Check against PC copy",
                f"Read '{game['title']}' back from the PS2 and compare it with\n{os.path.basename(iso['path'])}?\n\n"
                f"This takes about {fmt_duration(iso['size'] / (HDD_READ_MB_PER_SEC * 1024 * 1024))} and "
                f"needs {fmt_size(iso['size'])} of temporary space on this PC. Nothing on the PS2 is changed."):
            return

        def job():
            session = HddSession(cfg, read_only=True)
            try:
                stamp(f"check: reading '{game['title']}' back from the PS2...")
                ok, msg = session.verify(
                    game["title"], iso["path"],
                    lambda pct, left, speed: events.put(("progress", pct)), cancel, filler_of(iso))
                stamp(f"check: '{game['title']}' - " + ("OK, " if ok else "PROBLEM: ") + msg)
                if msg != "check cancelled":
                    events.put(("info" if ok else "alert",
                                ("Check against PC copy",
                                 f"{game['title']}\n\n" + ("The copy on the PS2 is " if ok else "") + msg
                                 + ("" if ok else ".\n\nDelete it from the PS2 and send it again."))))
            finally:
                session.close()
        run_bg(job, "Check game")

    def on_hdd_covers():
        sync_cfg()
        if not messagebox.askyesno(
                "Artwork, settings and cheats for PS2 hard drive games",
                "Put these into OPL's settings area on the PS2's hard drive (+OPL), for the games "
                "that are on that drive:\n\n"
                "  - cover pictures (downloaded if not here already)\n"
                "  - extra artwork you have downloaded, if it fits\n"
                "  - game settings you have saved in this program\n"
                "  - cheat files / widescreen patches from the CHT folder\n\n"
                "The PS2's small settings area is read first (a minute or two), then only the "
                "changed parts are written back. Settings made on the PS2 itself are kept.\n\n"
                "The old contents of everything that gets changed are saved first in the "
                "'undo' folder next to this program.\n\n"
                + hdd_where(cfg) + " Continue?"):
            return
        run_bg(lambda: send_covers_to_hdd(cfg, stamp, lambda pct: events.put(("progress", pct))),
               "Artwork and settings to PS2")

    def on_art_check():
        """Which games on the PS2 drive have no cover? Offer to download and send them."""
        sync_cfg()
        set_hdd_mode(cfg)

        def job():
            stamp("cover check: reading the PS2 drive (nothing is changed)...")
            have, without = covers_on_ps2(cfg)
            events.put(("call", lambda: art_result(have, without)))
        run_bg(job, "Check covers")

    def art_result(have, without):
        total = len(have) + len(without)
        if not without:
            log(f"cover check: all {total} game(s) on the PS2 hard drive have a cover.")
            messagebox.showinfo("Check covers", f"All {total} game(s) on the PS2 hard drive have a cover.")
            return
        log(f"cover check: {len(without)} of {total} game(s) on the PS2 hard drive have no cover: "
            + ", ".join(g["title"] for g in without))
        names = "\n".join("    " + g["title"] for g in without[:15]) \
            + (f"\n    ... and {len(without) - 15} more" if len(without) > 15 else "")
        if not messagebox.askyesno(
                "Check covers",
                f"{len(without)} of {total} game(s) on the PS2 hard drive have no cover:\n\n{names}\n\n"
                "Download the missing covers and send them to the PS2 now?\n\n"
                "This writes to the PS2's settings area (+OPL): it is read first (a minute or two), only "
                "the new parts are written, and the old contents are kept in the 'undo' folder. Settings "
                "and cheats that are missing are sent at the same time.\n\n"
                "A game stays without a cover if no picture for it can be found online; the log will say."):
            return

        def start():
            if busy["on"]:                              # the check itself is still winding up
                root.after(300, start)
                return
            run_bg(lambda: send_covers_to_hdd(cfg, stamp, lambda pct: events.put(("progress", pct))),
                   "Artwork and settings to PS2")
        start()

    # ---- details panel for things that are not PS2 games ----
    def show_plain(head, lines, picture_path=None):
        detail.update(id=None, title="")
        picture = None
        if picture_path:
            try:
                from PIL import Image, ImageTk
                img = Image.open(picture_path).convert("RGB")
                img.thumbnail((230, 170), Image.LANCZOS)
                picture = ImageTk.PhotoImage(img)
            except Exception:
                picture = None
        detail["img"] = picture
        cover_label.configure(image=picture or "", text="")
        info_box.configure(state="normal")
        info_box.delete("1.0", "end")
        info_box.insert("end", head + "\n" + "\n".join(lines))
        info_box.tag_add("head", "1.0", "1.end")
        info_box.configure(state="disabled")

    # ---- PS1 games ----
    def redraw_ps1():
        lib = cfg["library"]
        keep = tree_ps1.selection()
        tree_ps1.delete(*tree_ps1.get_children())
        status = ps2ps1.pops_status(lib)
        games = ps2ps1.list_games(lib)
        for g in games:
            if not g["launcher"]:
                state = "Needs POPSTARTER.ELF  (see PS1 setup)"
            elif not status["pak"]:
                state = "Needs POPS_IOX.PAK  (see PS1 setup)"
            else:
                state = "Ready - in OPL under Apps"
            tree_ps1.insert("", "end", iid=g["path"], values=(g["title"], fmt_size(g["size"]), state))
        tree_ps1.selection_set([i for i in keep if tree_ps1.exists(i)])
        missing = [name for name, ok in (("POPSTARTER.ELF", status["starter"]), ("POPS_IOX.PAK", status["pak"]))
                   if not ok]
        v_ps1.set(f"{len(games)} PS1 game(s).   "
                  + ("Still needed before they can be played: " + " and ".join(missing)
                     + "  -  click 'PS1 setup...'" if missing else
                     "POPStarter's files are in place. 'PS1 setup...' shows the memory card step."))

    def on_ps1_add():
        paths = filedialog.askopenfilenames(
            title="PS1 disc images to add",
            filetypes=[("PS1 disc image", "*.cue *.bin *.img *.zip *.7z"), ("All files", "*.*")])
        if not paths:
            return
        sources = []
        for p in paths:
            src = ps2ps1.source_for(p)
            if os.path.normcase(src) not in [os.path.normcase(x) for x in sources]:
                sources.append(src)
        sync_cfg()

        def job():
            added = 0
            for i, src in enumerate(sources, 1):
                if cancel.is_set():
                    break
                stamp(f"PS1 [{i}/{len(sources)}] converting {os.path.basename(src)}...")
                try:
                    g = ps2ps1.add_game(cfg["library"], src, None,
                                        lambda pct: events.put(("progress", pct)), cancel)
                except ps2ps1.Ps1Error as e:
                    stamp(f"PS1: {os.path.basename(src)} - {e}")
                    continue
                added += 1
                stamp(f"PS1: added '{g['title']}'" + (f" ({g['id']})" if g["id"] else "")
                      + f" - {g['tracks']} track(s), {fmt_size(g['size'])}")
            if added:
                status = ps2ps1.pops_status(cfg["library"])
                stamp("PS1: the game(s) will show in OPL under Apps." if status["starter"] and status["pak"]
                      else "PS1: converted. Before they can be played, finish 'PS1 setup...' on the PS1 games tab.")
            events.put(("call", lambda: tabs.select(tab_ps1)))
        run_bg(job, "Add PS1 games")

    def on_ps1_remove():
        chosen = [i for i in tree_ps1.selection() if tree_ps1.exists(i)]
        if not chosen:
            messagebox.showinfo("Remove PS1 game", "Select a PS1 game in the list first.")
            return
        titles = [tree_ps1.item(i, "values")[0] for i in chosen]
        if not messagebox.askyesno(
                "Remove PS1 game",
                "Delete the converted copy of:\n\n    " + "\n    ".join(titles[:12])
                + ("\n    ..." if len(titles) > 12 else "")
                + "\n\nYour original .cue/.bin files are not touched.", default="no"):
            return
        for title in titles:
            try:
                ps2ps1.remove_game(cfg["library"], title)
                log(f"PS1: removed '{title}'")
            except OSError as e:
                log(f"PS1: could not remove '{title}' (is the PS2 playing it?): {e}")
        redraw_ps1()
        redraw_extras()

    def on_pick_ps1(_event=None):
        sel = [i for i in tree_ps1.selection() if tree_ps1.exists(i)]
        if not sel:
            return
        title, size, state = tree_ps1.item(sel[0], "values")
        lines = ["PlayStation 1 game", f"Size: {size}", ""]
        try:
            gid, tracks = ps2ps1.vcd_info(sel[0])
            lines[1:1] = [f"Game ID: {gid or 'not found on the disc'}",
                          "Tracks: 1 (no CD music)" if tracks == 1 else f"Tracks: {tracks} (game + CD music)"]
        except (OSError, ps2ps1.Ps1Error) as e:
            lines.append(f"Could not read it: {e}")
        lines += [state, "", "Played on the PS2 by POPStarter. Not every PS1 game works; action games "
                             "with CD music are the most likely to have trouble."]
        show_plain(title, lines)

    def on_ps1_setup():
        sync_cfg()
        lib = cfg["library"]
        os.makedirs(ps2ps1.pops_folder(lib), exist_ok=True)

        def text():
            try:
                ps2ps1.write_card_files(lib, local_ip_for(cfg["ps2_ip"]), cfg["port"], cfg["share"],
                                        cfg["user"], cfg["password"], cfg["ps2_ip"])
            except ps2ps1.Ps1Error as e:
                return f"The PS1 setup files could not be written: {e}"
            try:
                ps2ps1.sync_launchers(lib)
            except OSError:
                pass
            return ps2ps1.setup_text(lib)
        win = tk.Toplevel(root)
        win.title("PS1 setup")
        win.transient(root)
        box = tk.Text(win, width=100, height=24, font=("Consolas", 9), wrap="word", padx=8, pady=8)
        box.pack(fill="both", expand=True)

        def fill():
            box.configure(state="normal")
            box.delete("1.0", "end")
            box.insert("end", text())
            box.configure(state="disabled")
            redraw_ps1()
            redraw_extras()
        row = ttk.Frame(win, padding=8)
        row.pack(fill="x")
        ttk.Button(row, text="Open the POPS folder",
                   command=lambda: os.startfile(ps2ps1.pops_folder(lib))).pack(side="left")
        ttk.Button(row, text="Check again", command=fill).pack(side="left", padx=6)
        ttk.Button(row, text="Close", command=win.destroy).pack(side="right")
        fill()
        return win

    # ---- apps and themes ----
    def redraw_extras():
        lib = cfg["library"]
        tree_apps.delete(*tree_apps.get_children())
        for a in ps2more.list_apps(lib):
            note = "PS1 game" if a["ps1"] else ("" if a["ok"] else "file missing")
            tree_apps.insert("", "end", iid=a["folder"], values=(a["title"], kb_text(a["size"]), note))
        keep = tree_thm.selection()
        tree_thm.delete(*tree_thm.get_children())
        for t in ps2more.installed_themes(lib):
            tree_thm.insert("", "end", iid=t["name"], values=(t["name"], kb_text(t["size"])))
        tree_thm.selection_set([i for i in keep if tree_thm.exists(i)])

    def on_app_add():
        path = filedialog.askopenfilename(title="PS2 program to add",
                                          filetypes=[("PS2 program", "*.elf"), ("All files", "*.*")])
        if not path:
            return
        suggestion = re.sub(r"[_\-.]+", " ", os.path.splitext(os.path.basename(path))[0]).strip()[:32]
        title = simpledialog.askstring("Add app", "Name to show in OPL's Apps list:",
                                       initialvalue=suggestion, parent=root)
        if not title:
            return
        sync_cfg()
        try:
            ps2more.add_app(cfg["library"], path, title)
        except (OSError, ps2more.MoreError) as e:
            messagebox.showerror("Add app", str(e))
            return
        log(f"apps: added '{title}'. It shows in OPL under Apps (network play). For the PS2's own hard "
            "drive use 'Send apps and themes to PS2 HDD...'.")
        redraw_extras()

    def on_app_remove():
        sel = tree_apps.selection()
        if not sel:
            messagebox.showinfo("Remove app", "Select an app in the list first.")
            return
        title, _size, note = tree_apps.item(sel[0], "values")
        if note == "PS1 game":
            messagebox.showinfo("Remove app", "That is a PS1 game's launcher. Remove the game on the "
                                              "'PS1 games' tab instead.")
            return
        if not messagebox.askyesno("Remove app", f"Remove '{title}' from the games folder on this PC?",
                                   default="no"):
            return
        try:
            ps2more.remove_app(cfg["library"], sel[0])
        except (OSError, ps2more.MoreError) as e:
            messagebox.showerror("Remove app", str(e))
        redraw_extras()

    def on_pick_theme(_event=None):
        sel = tree_thm.selection()
        if not sel:
            return
        for t in ps2more.installed_themes(cfg["library"]):
            if t["name"] == sel[0]:
                show_plain(t["name"], ["OPL theme", f"Size: {kb_text(t['size'])}", "",
                                       "To use it on the PS2: OPL > Settings > Display > Theme. "
                                       "For network play, OPL lists it once it has connected to this PC."],
                           t["preview"])

    def on_theme_remove():
        sel = tree_thm.selection()
        if not sel:
            messagebox.showinfo("Remove theme", "Select a theme in the list first.")
            return
        if not messagebox.askyesno("Remove theme", f"Remove the theme '{sel[0]}' from the games folder "
                                                   "on this PC?", default="no"):
            return
        try:
            ps2more.remove_theme(cfg["library"], sel[0])
        except (OSError, ps2more.MoreError) as e:
            messagebox.showerror("Remove theme", str(e))
        redraw_extras()

    def on_theme_from(folder):
        source = (filedialog.askdirectory(title="Folder that holds an OPL theme") if folder else
                  filedialog.askopenfilename(title="Theme .zip file",
                                             filetypes=[("Zip file", "*.zip"), ("All files", "*.*")]))
        if not source:
            return
        sync_cfg()
        try:
            names = ps2more.install_theme_from(cfg["library"], source)
        except (OSError, ps2more.MoreError, zipfile.BadZipFile) as e:
            messagebox.showerror("Add theme", str(e))
            return
        log("themes: added " + ", ".join(names) + ". In OPL: Settings > Display > Theme.")
        redraw_extras()

    def on_theme_get():
        sync_cfg()
        win = tk.Toplevel(root)
        win.title("Get OPL themes")
        win.transient(root)
        win.geometry("820x470")
        state = {"themes": [], "img": None, "shown": None}
        right = ttk.Frame(win, padding=8)
        right.pack(side="right", fill="y")
        pic = ttk.Label(right, text="(select a theme to see it)", anchor="center", width=44)
        pic.pack(pady=(0, 8))
        v_msg = tk.StringVar(value="Getting the list of themes...")
        ttk.Label(right, textvariable=v_msg, wraplength=290, justify="left").pack(anchor="w")
        left = ttk.Frame(win, padding=8)
        left.pack(side="left", fill="both", expand=True)
        frame, table = make_table(left, (("title", "Theme", 190, "w"), ("kb", "Size", 70, "e"),
                                         ("by", "Made by", 110, "w"), ("have", "On this PC", 75, "center")),
                                  "browse")
        frame.pack(fill="both", expand=True)

        def alive():
            return bool(win.winfo_exists())

        def fill(themes):
            if not alive():
                return
            state["themes"] = themes
            have = {t["name"].lower() for t in ps2more.installed_themes(cfg["library"])}
            keep = table.selection()
            table.delete(*table.get_children())
            for i, t in enumerate(themes):
                table.insert("", "end", iid=str(i), values=(
                    t["name"], kb_text(t["size"]), t["repo"].split("/")[0],
                    "Yes" if re.sub(r"[^A-Za-z0-9_-]", "", t["name"]).lower() in have else ""))
            table.selection_set([i for i in keep if table.exists(i)])
            v_msg.set(f"{len(themes)} themes, made by OPL users and shared on GitHub. Select one to see "
                      "its background picture, then click Install.")

        def load(refresh):
            v_msg.set("Getting the list of themes...")

            def work():
                try:
                    themes = ps2more.theme_catalog(refresh)
                    events.put(("call", lambda: fill(themes)))
                except Exception as e:
                    events.put(("call", lambda e=e: alive() and v_msg.set(
                        f"The list could not be downloaded: {e}")))
            threading.Thread(target=work, daemon=True).start()

        def current():
            sel = table.selection()
            return state["themes"][int(sel[0])] if sel else None

        def show(theme, path):
            if not alive() or current() is not theme:
                return
            try:
                from PIL import Image, ImageTk
                img = Image.open(path).convert("RGB")
                img.thumbnail((290, 220), Image.LANCZOS)
                state["img"] = ImageTk.PhotoImage(img)
                pic.configure(image=state["img"], text="")
            except Exception:
                state["img"] = None
                pic.configure(image="", text="(no picture for this one)")

        def on_pick(_event=None):
            theme = current()
            if not theme:
                return
            pic.configure(image="", text="(loading picture...)")
            v_msg.set(f"{theme['name']}  -  {kb_text(theme['size'])}, {len(theme['files'])} files\n"
                      f"From github.com/{theme['repo']}")

            def work():
                try:
                    path = ps2more.theme_preview(theme)
                except Exception:
                    path = ""
                events.put(("call", lambda: show(theme, path)))
            threading.Thread(target=work, daemon=True).start()

        def install():
            theme = current()
            if not theme:
                messagebox.showinfo("Get OPL themes", "Select a theme in the list first.", parent=win)
                return

            def job():
                stamp(f"themes: downloading '{theme['name']}' ({kb_text(theme['size'])})...")
                ps2more.install_theme(cfg["library"], theme, lambda pct: events.put(("progress", pct)), cancel)
                stamp(f"themes: '{theme['name']}' installed. On the PS2: OPL > Settings > Display > Theme.")
                events.put(("call", lambda: fill(state["themes"])))
            run_bg(job, "Download theme")
        table.bind("<<TreeviewSelect>>", on_pick)
        row = ttk.Frame(right)
        row.pack(side="bottom", fill="x")
        ttk.Button(row, text="Install", command=install, style="Accent.TButton").pack(side="left")
        ttk.Button(row, text="Refresh list", command=lambda: load(True)).pack(side="left", padx=6)
        ttk.Button(row, text="Close", command=win.destroy).pack(side="right")
        win.controls = {"table": table, "install": install, "state": state, "msg": v_msg}
        load(False)
        return win

    def on_send_extras():
        sync_cfg()
        if not messagebox.askyesno(
                "Apps and themes for the PS2 hard drive",
                "Copy the apps and themes in these two lists into OPL's settings area on the PS2's "
                "hard drive (+OPL), so they are there without the network?\n\n"
                "PS1 game launchers are left out (PS1 games play over the network).\n\n"
                "The settings area is small (128 MB) and the PS2 link is slow: a 2 MB theme takes "
                "about 3 minutes. Only new or changed files are sent, and the old contents of "
                "anything changed are saved in the 'undo' folder first.\n\n"
                + hdd_where(cfg) + " Continue?"):
            return
        run_bg(lambda: send_extras_to_hdd(cfg, stamp, lambda pct: events.put(("progress", pct))),
               "Apps and themes to PS2")

    # ---- saves inside a memory card file ----
    def card_files():
        lib = cfg["library"]
        titles = {g["id"]: g["title"] for g in list_library(lib)}
        out = []
        if os.path.isdir(SAVES_DIR):
            for name in sorted(os.listdir(SAVES_DIR), reverse=True):
                if name.lower().endswith(".bin"):
                    out.append((f"Backup of the real card:  {name[:-4]}", os.path.join(SAVES_DIR, name)))
        vmc = os.path.join(lib, "VMC")
        if os.path.isdir(vmc):
            for name in sorted(os.listdir(vmc)):
                if name.lower().endswith(".bin"):
                    game = titles.get(name[:11], "")
                    out.append((f"Virtual card:  {game or name[:-4]}" + (f"  ({name[:-4]})" if game else ""),
                                os.path.join(vmc, name)))
        return out

    def on_card_saves():
        sync_cfg()
        names = load_names()
        cards = dict(card_files())
        win = tk.Toplevel(root)
        win.title("Saves on a memory card")
        win.transient(root)
        win.geometry("900x480")
        top = ttk.Frame(win, padding=8)
        top.pack(fill="x")
        ttk.Label(top, text="Card:").pack(side="left")
        v_card = tk.StringVar()
        combo = ttk.Combobox(top, textvariable=v_card, values=list(cards), state="readonly", width=70)
        combo.pack(side="left", padx=6)
        v_sum = tk.StringVar(value="Choose a card. Backups come from 'Back up memory card...'; a virtual "
                                   "card is made in Game settings.")
        state = {"card": None, "path": None}
        frame, table = make_table(win, (("title", "Save", 240, "w"), ("game", "Game", 220, "w"),
                                        ("folder", "Name on the card", 180, "w"), ("kb", "Size", 70, "e"),
                                        ("when", "Last changed", 120, "w")), "extended")

        def fill():
            table.delete(*table.get_children())
            card = state["card"]
            if card is None:
                return
            for s in card.saves():
                game = names.get(s["game_id"], "") if s["game_id"] else ""
                table.insert("", "end", iid=s["name"], values=(
                    s["title"] or s["name"], game or s["game_id"], s["name"], kb_text(s["size"]), s["modified"]))
            v_sum.set(card.summary() + ("   (an emulator card: can be read, not changed)" if card.ecc else ""))

        def open_card(path):
            try:
                state["card"], state["path"] = ps2mc.Card.load(path), path
            except (OSError, ps2mc.CardError) as e:
                state["card"], state["path"] = None, None
                v_sum.set(f"{os.path.basename(path)}: {e}")
            fill()

        def on_choose(_event=None):
            path = cards.get(v_card.get())
            if path:
                open_card(path)

        def on_other():
            path = filedialog.askopenfilename(
                parent=win, title="Memory card file",
                filetypes=[("Memory card", "*.bin *.ps2 *.vmc"), ("All files", "*.*")])
            if path:
                label = f"File:  {path}"
                cards[label] = path
                combo.configure(values=list(cards))
                v_card.set(label)
                open_card(path)

        def chosen():
            picked = [i for i in table.selection() if table.exists(i)]
            if state["card"] is None or not picked:
                messagebox.showinfo("Saves on a memory card", "Choose a card, then select one or more "
                                                              "saves in the list.", parent=win)
                return []
            return picked

        def busy_card(path):
            """A virtual card must not be changed while the PS2 has a game running from this PC."""
            srv = server["obj"]
            vmc = os.path.normcase(os.path.join(cfg["library"], "VMC"))
            if os.path.normcase(os.path.dirname(path)) == vmc and srv and any(s["iso"] for s in srv.status()):
                messagebox.showwarning("Saves on a memory card",
                                       "The PS2 is playing a game from this PC right now, and may be using "
                                       "this virtual card. Quit the game on the PS2 first.", parent=win)
                return True
            return False

        def write(card, path):
            """Save a changed card over its file, keeping the old file in saves\\card-edits."""
            keep = os.path.join(SAVES_DIR, "card-edits")
            os.makedirs(keep, exist_ok=True)
            old = os.path.join(keep, os.path.splitext(os.path.basename(path))[0]
                               + time.strftime("-before-%Y%m%d-%H%M%S") + ".bin")
            n = 1
            while os.path.exists(old):
                n += 1
                old = old[:-4] + f"-{n}.bin"
            shutil.copy2(path, old)
            card.save(path + ".new")
            os.replace(path + ".new", path)
            return old

        def after_change(path, what):
            log(f"memory card: {what} in {os.path.basename(path)}. The file as it was before is kept in "
                "saves\\card-edits.")
            if os.path.normcase(os.path.dirname(path)) == os.path.normcase(SAVES_DIR):
                log("memory card: that file is a backup. To put it on the real card: PS2 hard drive tab > "
                    "'Restore memory card...'.")

        def on_export():
            picked = chosen()
            if not picked:
                return
            folder = filedialog.askdirectory(parent=win, title="Folder to save the .psu file(s) in")
            if not folder:
                return
            try:
                for name in picked:
                    with open(os.path.join(folder, name + ".psu"), "wb") as f:
                        f.write(state["card"].export_psu(name))
            except (OSError, ps2mc.CardError) as e:
                messagebox.showerror("Save to file", str(e), parent=win)
                return
            log(f"memory card: {len(picked)} save(s) written as .psu file(s) to {folder}")
            messagebox.showinfo("Save to file", f"{len(picked)} save(s) written to:\n{folder}\n\n"
                                                "A .psu file is the usual way to keep or share one PS2 save.",
                                parent=win)

        def add_to(card, path, items):
            """items: [(name, function that puts it on the card)]. Returns how many were added."""
            added = 0
            for name, put in items:
                replace = False
                if card.has_save(name):
                    if not messagebox.askyesno(
                            "Already on that card",
                            f"'{name}' is already on that card.\n\nReplace it with this one?",
                            parent=win, default="no"):
                        continue
                    replace = True
                put(replace)
                added += 1
            if added:
                write(card, path)
            return added

        def on_import():
            card, path = state["card"], state["path"]
            if card is None:
                messagebox.showinfo("Add a save", "Choose the card to add to first.", parent=win)
                return
            files = filedialog.askopenfilenames(parent=win, title="Save file(s) to add to this card",
                                                filetypes=[("PS2 saves", " ".join("*" + e for e in ps2saves.FORMATS)),
                                                           ("All files", "*.*")])
            if not files or busy_card(path):
                return
            try:
                items = []
                for file in files:
                    folder, parts = ps2saves.load_save(file)
                    items.append((folder.name,
                                  lambda replace, fo=folder, pa=parts: card.add_save(fo, pa, replace)))
                added = add_to(card, path, items)
            except (OSError, ps2mc.CardError) as e:
                messagebox.showerror("Add a save", str(e), parent=win)
                open_card(path)
                return
            if added:
                after_change(path, f"{added} save(s) added")
            open_card(path)

        def on_copy():
            picked = chosen()
            if not picked:
                return
            others = [(label, p) for label, p in cards.items()
                      if os.path.normcase(p) != os.path.normcase(state["path"])]
            if not others:
                messagebox.showinfo("Copy to another card",
                                    "There is no other card to copy to yet. Make a backup of the real card, "
                                    "or switch on 'Keep this game's saves on this PC' in Game settings.",
                                    parent=win)
                return
            ask = tk.Toplevel(win)
            ask.title("Copy to which card?")
            ask.transient(win)
            ttk.Label(ask, text=f"Copy {len(picked)} save(s) to:", padding=8).pack(anchor="w")
            box = tk.Listbox(ask, width=80, height=min(max(len(others), 3), 14), exportselection=False)
            for label, _p in others:
                box.insert("end", label)
            box.pack(padx=8)

            def go():
                if not box.curselection():
                    return
                dest_path = others[box.curselection()[0]][1]
                ask.destroy()
                if busy_card(dest_path):
                    return
                try:
                    dest = ps2mc.Card.load(dest_path)
                    source = state["card"]
                    added = add_to(dest, dest_path, [
                        (name, lambda replace, n=name: ps2mc.copy_save(source, n, dest, replace))
                        for name in picked])
                except (OSError, ps2mc.CardError) as e:
                    messagebox.showerror("Copy to another card", str(e), parent=win)
                    return
                if added:
                    after_change(dest_path, f"{added} save(s) copied")
                    messagebox.showinfo("Copy to another card",
                                        f"{added} save(s) copied to:\n{os.path.basename(dest_path)}",
                                        parent=win)
            row = ttk.Frame(ask, padding=8)
            row.pack(fill="x")
            ttk.Button(row, text="Cancel", command=ask.destroy).pack(side="right")
            ttk.Button(row, text="Copy", command=go).pack(side="right", padx=6)
            ask.controls = {"box": box, "go": go}
            win.ask = ask

        def on_delete():
            picked = chosen()
            path = state["path"]
            if not picked or busy_card(path):
                return
            if not messagebox.askyesno(
                    "Delete saves",
                    f"Delete {len(picked)} save(s) from this card file?\n\n    " + "\n    ".join(picked[:10])
                    + "\n\nThe file as it is now is kept in saves\\card-edits.", parent=win,
                    icon="warning", default="no"):
                return
            try:
                for name in picked:
                    state["card"].delete_save(name)
                write(state["card"], path)
            except (OSError, ps2mc.CardError) as e:
                messagebox.showerror("Delete saves", str(e), parent=win)
                open_card(path)
                return
            after_change(path, f"{len(picked)} save(s) deleted")
            open_card(path)

        combo.bind("<<ComboboxSelected>>", on_choose)
        ttk.Button(top, text="Open another file...", command=on_other).pack(side="left")
        ttk.Label(win, textvariable=v_sum, padding=(8, 0), wraplength=860, justify="left").pack(anchor="w")
        row = ttk.Frame(win, padding=8)
        row.pack(side="bottom", fill="x")
        ttk.Button(row, text="Copy to another card...", command=on_copy).pack(side="left")
        ttk.Button(row, text="Save to file (.psu)...", command=on_export).pack(side="left", padx=6)
        ttk.Button(row, text="Add a save from file...", command=on_import).pack(side="left")
        ttk.Button(row, text="Delete...", command=on_delete).pack(side="left", padx=6)
        ttk.Button(row, text="Close", command=win.destroy).pack(side="right")
        frame.pack(fill="both", expand=True, padx=8, pady=6)
        win.controls = {"combo": combo, "card": v_card, "choose": on_choose, "table": table, "state": state,
                        "copy": on_copy, "delete": on_delete, "export": on_export, "summary": v_sum,
                        "cards": cards, "open": open_card}
        if len(cards) == 1:
            v_card.set(next(iter(cards)))
            on_choose()
        return win

    # ---- library backup and printable list ----
    def on_backup():
        sync_cfg()
        dest = filedialog.askdirectory(
            title="Folder on another drive to keep the backup in",
            initialdir=cfg.get("backup_dir") if os.path.isdir(cfg.get("backup_dir") or "") else None)
        if not dest:
            return
        dest = os.path.normpath(dest)
        sources = backup_sources(cfg)
        try:
            for src, _label in sources:
                a, b = os.path.normcase(os.path.abspath(src)), os.path.normcase(os.path.abspath(dest))
                if b == a or b.startswith(a + os.sep):
                    raise ps2more.MoreError("that folder is inside the games folder - choose a folder on "
                                            "another drive")
            todo, same, _bytes, _extras = ps2more.plan_backup(sources, dest)
        except (OSError, ps2more.MoreError) as e:
            messagebox.showerror("Back up everything", str(e))
            return
        need = sum(size for _a, _b, size in todo)
        if not todo:
            messagebox.showinfo("Back up everything",
                                f"The backup in\n{dest}\nis already up to date ({same} files).")
            return
        free = shutil.disk_usage(dest).free
        if not messagebox.askyesno(
                "Back up everything",
                f"Copy {len(todo)} new or changed file(s), {fmt_size(need)}, to\n{dest} ?\n\n"
                f"{same} file(s) are already there and up to date. The drive has {fmt_size(free)} free.\n\n"
                "Covered: the games, PS1 games, covers, game settings, cheats, virtual memory cards, "
                "apps, themes, memory card backups and this program's settings. Downloads waiting to "
                "be unpacked are left out.\n\n"
                "Nothing in the backup is ever deleted, so a game you remove here stays in the backup."):
            return
        cfg["backup_dir"] = dest
        save_config(cfg)

        def job():
            r = ps2more.run_backup(sources, dest, stamp, lambda pct: events.put(("progress", pct)), cancel)
            text = (f"{r['copied']} file(s) copied ({fmt_size(r['bytes'])}), {r['same']} were already "
                    "up to date.")
            if r["failed"]:
                text += f" {r['failed']} could NOT be copied - see the log."
            if r["cancelled"]:
                text += " Cancelled before the end; run it again to finish."
            if r["extras"]:
                text += f" {len(r['extras'])} file(s) are in the backup only (removed here since)."
            stamp("backup: " + text)
            events.put(("alert" if r["failed"] else "info", ("Back up everything", text + f"\n\n{dest}")))
        run_bg(job, "Library backup")

    def on_game_list():
        sync_cfg()
        path = filedialog.asksaveasfilename(title="Save the game list as", defaultextension=".html",
                                            initialfile="PS2 games.html",
                                            filetypes=[("Web page (opens in your browser)", "*.html")])
        if not path:
            return
        lib = cfg["library"]
        discs = ps2info.load_discs()
        rows = []
        for g in list_library(lib):
            check = ps2info.saved_check(g["id"], g["path"])
            langs = ps2info.languages_of(g["id"], discs, (check or {}).get("name") or None)
            rows.append({"title": g["title"], "id": g["id"],
                         "media": g["media"] + (" zso" if g.get("zso") else ""), "size": fmt_size(g["size"]),
                         "region": ps2info.region_of(g["id"], discs) if GAME_ID_RE.fullmatch(g["id"]) else "",
                         "language": ps2info.language_text(langs),
                         "copy": COPY_WORDS.get(check["result"], "") if check else "",
                         "played": plays.short(g["id"])})
        sections = [("PS1 games", [f"{g['title']}   ({fmt_size(g['size'])})" for g in ps2ps1.list_games(lib)])]
        if hdd_rows:
            sections.append(("On the PS2's own hard drive",
                             [f"{g['title']}   {g['id']}" for g in
                              sorted(hdd_rows.values(), key=lambda g: g["title"].lower())]))
        try:
            count = ps2more.write_game_list(path, rows, os.path.join(lib, "ART"), "PS2 games", sections)
        except OSError as e:
            messagebox.showerror("Game list", str(e))
            return
        log(f"game list: {count} game(s) written to {path}. Print it from the browser (Ctrl+P).")
        if not cfg.get("no_open"):
            try:
                os.startfile(path)
            except OSError:
                pass

    server = {"obj": None, "key": None}        # key: the settings the running server was started with

    def server_event(text):
        """A line from the game server (called on its threads)."""
        stamp(text)
        m = re.search(r"login REJECTED for '(.*?)'", text)
        if m:
            events.put(("call", lambda u=m.group(1): login_failed(u)))

    def login_failed(user):
        trouble["login"], trouble["user"] = time.time(), user
        if time.time() - trouble["said"] < 30:
            return                                      # OPL retries; say it once
        trouble["said"] = time.time()
        if cfg["user"] and user.lower() != cfg["user"].lower():
            why = f"used the user name '{user}', but this program is set to '{cfg['user']}'"
        else:
            why = "used the wrong password"
        log(f"  >>> The PS2 tried to log in and was refused: it {why}.\n"
            f"      On the PS2: OPL > Network Settings, set User to  {cfg['user']}  and Password to  "
            f"{cfg['password']}  exactly (capital and small letters matter), then OK and Save Changes.")

    def server_key():
        return (cfg["library"], cfg["port"], cfg["user"], cfg["password"])


    # ---- free space ----
    def paint_space():
        try:
            u = shutil.disk_usage(cfg["library"])
            v_pc_space.set(f"PC games drive: {u.free / 2**30:,.0f} GB free")
            pct = 100 * u.used / u.total
            pc_bar.configure(value=pct, style=("Full" if pct > 92 else "Gauge") + ".Horizontal.TProgressbar")
        except OSError:
            v_pc_space.set("PC games drive: not found")
            pc_bar.configure(value=0)
        last = cfg.get("hdd_last")
        if last and last.get("total"):
            v_ps2_space.set(f"PS2 drive: {last['free'] / 1024:,.0f} GB free")
            pct = 100 * last["used"] / last["total"]
            ps2_bar.configure(value=pct, style=("Full" if pct > 92 else "Gauge") + ".Horizontal.TProgressbar")

    # ---- where the PS2 drive is ----
    def set_drive(drive):
        if drive is None:
            cfg.pop("hdd_drive", None)
            v_hddmode.set(NET_CHOICE)
        else:
            cfg["hdd_drive"] = drive["number"]
            v_hddmode.set(f"plugged into this PC: disk {drive['number']}, {drive['size'] / 1000**3:.0f} GB")
            log(f"PS2 drive plugged into this PC: {ps2drive.label(drive)}. Sending games is now fast.")
        set_hdd_mode(cfg)
        v_hdd.set("Not read yet. Click 'Read PS2 hard drive'.")

    def pick_drive():
        if busy["on"]:
            set_drive(None)
            messagebox.showinfo("Busy", f"Wait for '{busy['what']}' to finish.")
            return
        if not ps2drive.is_admin():
            set_drive(None)
            if messagebox.askyesno(
                    "Drive plugged into this PC",
                    "Windows only lets a program read a drive directly when it is started as "
                    "administrator.\n\nClose this program and start it again as administrator now?\n\n"
                    "(Windows will ask 'Do you want to allow this app to make changes?' - click Yes. "
                    "A PS2 playing over the network will be cut off.)"):
                cfg["ask_drive"] = True
                save_config(cfg)
                if ps2drive.restart_as_admin():
                    plays.save()
                    if tray["obj"]:
                        tray["obj"].close()
                    unhook()
                    root.destroy()
                else:
                    cfg.pop("ask_drive", None)
                    save_config(cfg)
            return
        try:
            drives = ps2drive.list_ps2_drives()
        except ps2drive.DriveError as e:
            set_drive(None)
            messagebox.showwarning("Drive plugged into this PC", str(e))
            return
        if not drives:
            set_drive(None)
            messagebox.showinfo(
                "No PS2 drive found",
                "No drive in PS2 format is plugged into this PC.\n\n"
                "1. Switch the PS2 off and take its hard drive out.\n"
                "2. Connect the drive to this PC with a USB adapter or dock.\n"
                "3. If Windows offers to 'initialize' or 'format' the disk, click CANCEL. "
                "Saying yes would wipe the games on it.\n"
                "4. Choose 'plugged into this PC' here again.\n\n"
                "A brand-new drive must be formatted in the PS2 first.")
            return

        def use(drive):
            if messagebox.askyesno(
                    "Drive plugged into this PC",
                    f"Use this drive as the PS2 hard drive?\n\n    {ps2drive.label(drive)}\n\n"
                    "Games, artwork and settings will be read from and written to it directly. "
                    "Memory card features still need the PS2 itself.\n\n"
                    "If Windows ever offers to initialize or format this disk, click Cancel."):
                set_drive(drive)
                tabs.select(tab_hdd)
                on_list_hdd()
            else:
                set_drive(None)
        if len(drives) == 1:
            use(drives[0])
            return
        win = tk.Toplevel(root)
        win.title("Which PS2 drive?")
        win.transient(root)
        ttk.Label(win, text="More than one PS2-format drive is plugged in. Choose one:", padding=10).pack(anchor="w")
        box = tk.Listbox(win, width=70, height=len(drives), exportselection=False)
        for d in drives:
            box.insert("end", "  " + ps2drive.label(d))
        box.selection_set(0)
        box.pack(padx=10)
        row = ttk.Frame(win, padding=10)
        row.pack(fill="x")

        def go():
            drive = drives[box.curselection()[0]] if box.curselection() else None
            win.destroy()
            use(drive) if drive else set_drive(None)
        ttk.Button(row, text="Cancel", command=lambda: (win.destroy(), set_drive(None))).pack(side="right")
        ttk.Button(row, text="Use this drive", style="Accent.TButton", command=go).pack(side="right", padx=6)
        win.protocol("WM_DELETE_WINDOW", lambda: (win.destroy(), set_drive(None)))

    def on_hdd_mode(_event=None):
        hdd_mode.selection_clear()
        if v_hddmode.get() == PC_CHOICE:
            pick_drive()
        else:
            set_drive(None)

    # ---- copy a game disc from the PC's DVD drive ----
    def on_rip():
        sync_cfg()
        drives = ps2rip.list_drives()
        if not drives:
            messagebox.showinfo(
                "Copy a game disc",
                "This PC has no CD/DVD drive.\n\nA USB DVD drive works: plug one in, put the game "
                "disc in it, and choose this again.")
            return
        info = letter = None
        problems = []
        for d in drives:
            try:
                info, letter = ps2rip.disc_info(d), d
                break
            except ps2rip.RipError as e:
                problems.append(str(e))
        if not info:
            messagebox.showinfo("Copy a game disc", "No game disc could be read.\n\n" + "\n".join(problems))
            return
        lib = cfg["library"]
        ensure_library(lib)
        if info["kind"] == "other" or (info["kind"] == "PS2" and not info["id"]):
            messagebox.showinfo("Copy a game disc",
                                f"The disc in drive {letter}: ('{info['label']}') is not a PS1 or PS2 game.")
            return
        if shutil.disk_usage(lib).free < info["size"] * (2 if info["kind"] == "PS1" else 1) + (1 << 30):
            messagebox.showwarning("Copy a game disc",
                                   f"Not enough room on the games drive: this disc needs {fmt_size(info['size'])}.")
            return
        if info["kind"] == "PS2":
            if any(g["id"] == info["id"] for g in list_library(lib)):
                messagebox.showinfo("Copy a game disc", f"{info['id']} is already in your games list.")
                return
            title = tidy_title(load_names().get(info["id"]) or info["label"].replace("_", " ").title()
                               or info["id"])
            dest = os.path.join(lib, info["media"], f"{info['id']}.{title}.iso")
            if not messagebox.askyesno(
                    "Copy a game disc",
                    f"Copy this PS2 disc into your games folder?\n\n    {title}  ({info['id']}, "
                    f"{fmt_size(info['size'])})\n\nA full DVD takes about 10 to 20 minutes. "
                    "'Cancel' on the main window stops it."):
                return

            def job():
                stamp(f"disc: copying '{title}' from drive {letter}:...")
                ps2rip.rip_iso(letter, dest, lambda pct: events.put(("progress", pct)), cancel)
                stamp(f"disc: '{title}' is now in the games list ({os.path.relpath(dest, lib)})")
                try:
                    fetch_cover(lib, info["id"])
                except (OSError, urllib.error.URLError):
                    pass
            run_bg(job, "Copy a game disc")
            return
        title = info["label"].replace("_", " ").title() or info["id"] or "PS1 game"
        if not messagebox.askyesno(
                "Copy a game disc",
                f"Copy this PS1 disc and add it to the PS1 games tab?\n\n    {title}"
                + (f"  ({info['id']})" if info["id"] else "") + "\n\n"
                "It takes about 5 to 10 minutes. Copying PS1 discs has not been tried on a real "
                "drive yet - if it fails, nothing is added."):
            return
        raw = os.path.join(ps2ps1.pops_folder(lib), "disc-copy.bin")

        def job_ps1():
            os.makedirs(os.path.dirname(raw), exist_ok=True)
            cue = None
            try:
                stamp(f"disc: copying PS1 disc '{title}' from drive {letter}:...")
                cue = ps2rip.rip_ps1(letter, raw, lambda pct: events.put(("progress", pct * 0.7)), cancel)
                g = ps2ps1.add_game(lib, cue, title, lambda pct: events.put(("progress", 70 + pct * 0.3)), cancel)
                stamp(f"disc: added PS1 game '{g['title']}' - {g['tracks']} track(s), {fmt_size(g['size'])}")
                events.put(("call", lambda: tabs.select(tab_ps1)))
            finally:
                for leftover in (raw, cue):
                    if leftover and os.path.exists(leftover):
                        os.remove(leftover)
        run_bg(job_ps1, "Copy a game disc")

    # ---- the PC emulator (PCSX2) ----
    def start_in_emulator(exe, game, parent=None):
        if not ps2emu.has_bios(exe) and not messagebox.askyesno(
                "Try on this PC",
                ps2emu.BIOS_NOTE + "\n\nNo BIOS file was found yet. Open PCSX2 anyway? "
                "(Its first-run guide will ask for the file.)", parent=parent or root):
            return
        try:
            ps2emu.launch(exe, game["path"] if game else None)
        except ps2emu.EmuError as e:
            messagebox.showerror("Try on this PC", str(e), parent=parent or root)
            return
        log(time.strftime("%H:%M:%S ") + "PCSX2 started"
            + (f" with '{game['title']}'" if game else "") + f"  ({exe})")

    def on_try():
        games = selected_games()
        if len(games) != 1:
            messagebox.showinfo("Try on this PC", "Select one game in the list first.")
            return
        exe = ps2emu.find(cfg.get("pcsx2"))
        if exe:
            start_in_emulator(exe, games[0])
        else:
            on_emulator(games[0])

    def on_emulator(game=None):
        win = tk.Toplevel(root)
        win.title("PC emulator (PCSX2)")
        win.transient(root)
        win.resizable(False, False)
        body = ttk.Frame(win, padding=14)
        body.pack(fill="both", expand=True)
        v_state = tk.StringVar()
        ttk.Label(body, text="PCSX2 - play PS2 games on this PC", style="State.TLabel").pack(anchor="w")
        ttk.Label(body, wraplength=520, justify="left", text=(
            "PCSX2 is the free, open-source PS2 emulator. With it you can try a game on this PC "
            "before spending an hour sending it to the PS2.\n\n" + ps2emu.BIOS_NOTE)).pack(anchor="w", pady=(4, 10))
        ttk.Label(body, textvariable=v_state, wraplength=520, justify="left").pack(anchor="w", pady=(0, 10))
        buttons = ttk.Frame(body)
        buttons.pack(fill="x")

        def show():
            if not win.winfo_exists():
                return
            exe = ps2emu.find(cfg.get("pcsx2"))
            if exe:
                bios = "a BIOS file is in place" if ps2emu.has_bios(exe) else "no BIOS file found yet"
                v_state.set(f"PCSX2 is on this PC:  {exe}\n({bios})")
                open_btn.state(["!disabled"])
            else:
                v_state.set("PCSX2 was not found on this PC.")
                open_btn.state(["disabled"])

        def fetch(kind):
            sizes = {"installer": "about 45 MB", "portable": "about 25 MB"}
            what = ("PCSX2's own installer - it installs PCSX2 for Windows like any other program"
                    if kind == "installer" else
                    "a self-contained copy kept in the 'emulator' folder next to this program "
                    "(nothing is installed into Windows)")
            if not messagebox.askyesno("Download PCSX2",
                                       f"Download {what}?\n\nIt is {sizes[kind]}, from PCSX2's official "
                                       "page on GitHub.", parent=win):
                return

            def job():
                rel = ps2emu.latest()
                if not rel[kind]:
                    raise ps2emu.EmuError("that kind of download is not offered for the newest PCSX2")
                stamp(f"PCSX2 {rel['version']}: downloading...")
                path = ps2emu.download(*rel[kind], lambda pct: events.put(("progress", pct)), cancel)
                if kind == "portable":
                    exe = ps2emu.install_portable(path, ps2extras.find_tool("7zr.exe"))
                    cfg["pcsx2"] = exe
                    save_config(cfg)
                    stamp(f"PCSX2 {rel['version']} is ready: {exe}")
                    events.put(("call", show))
                    events.put(("info", ("PCSX2 is ready",
                                         f"PCSX2 {rel['version']} is in:\n{os.path.dirname(exe)}\n\n"
                                         + ps2emu.BIOS_NOTE + "\n\nPut that file in the 'bios' folder there.")))
                    return
                stamp(f"PCSX2 {rel['version']}: installer downloaded to {path}")

                def ask():
                    if messagebox.askyesno(
                            "Install PCSX2",
                            f"The PCSX2 {rel['version']} installer is downloaded.\n\nStart it now? It asks its "
                            "own questions (the standard choices are fine). Windows may first show a blue "
                            "'Windows protected your PC' box, because PCSX2 is free software without a "
                            "paid signature: click 'More info', then 'Run anyway'.\n\nWhen it has "
                            "finished, come back here and choose 'Try on this PC' again."):
                        try:
                            ps2emu.run_installer(path)
                        except ps2emu.EmuError as e:
                            messagebox.showerror("Install PCSX2", str(e))
                    show()
                events.put(("call", ask))
            run_bg(job, "PCSX2 download")

        def browse():
            path = filedialog.askopenfilename(parent=win, title="Find PCSX2 (pcsx2-qt.exe)",
                                              filetypes=[("PCSX2", "pcsx2*.exe"), ("Programs", "*.exe")])
            if path:
                cfg["pcsx2"] = path
                save_config(cfg)
                show()

        def open_it():
            exe = ps2emu.find(cfg.get("pcsx2"))
            if exe:
                start_in_emulator(exe, game, win)

        ttk.Button(buttons, text="Download and install PCSX2", style="Accent.TButton",
                   command=lambda: fetch("installer")).grid(row=0, column=0, sticky="ew", padx=(0, 6), pady=3)
        ttk.Button(buttons, text="Download a copy just for this program",
                   command=lambda: fetch("portable")).grid(row=0, column=1, sticky="ew", pady=3)
        ttk.Button(buttons, text="I already have it - find it...",
                   command=browse).grid(row=1, column=0, sticky="ew", padx=(0, 6), pady=3)
        open_btn = ttk.Button(buttons, text="Start the game in PCSX2" if game else "Open PCSX2", command=open_it)
        open_btn.grid(row=1, column=1, sticky="ew", pady=3)
        buttons.columnconfigure(0, weight=1)
        buttons.columnconfigure(1, weight=1)
        ttk.Button(body, text="Close", command=win.destroy).pack(anchor="e", pady=(12, 0))
        win.controls = {"show": show, "state": v_state, "fetch": fetch}
        show()

    # ---- cheats ----
    def open_cheats(game, parent=None, after=None):
        lib = cfg["library"]
        win = tk.Toplevel(parent or root)
        win.title(f"Cheats - {game['title']}")
        win.transient(parent or root)
        win.geometry("760x520")
        v_note = tk.StringVar(value="Looking for cheats for this game...")
        ttk.Label(win, textvariable=v_note, wraplength=720, justify="left", padding=(10, 10, 10, 4)).pack(anchor="w")
        v_which = tk.StringVar()                        # which game/version the codes are for
        which_label = ttk.Label(win, textvariable=v_which, wraplength=720, justify="left",
                                padding=(10, 0, 10, 4), foreground=ps2look.now["warn"])
        row = ttk.Frame(win, padding=10)
        row.pack(side="bottom", fill="x")
        ver_row = ttk.Frame(win, padding=(10, 6, 10, 0))
        v_ver = tk.StringVar()
        ttk.Label(ver_row, text="Codes are for:").pack(side="left")
        ver_box = ttk.Combobox(ver_row, textvariable=v_ver, state="readonly", width=64)
        ver_box.pack(side="left", padx=6)
        frame = ttk.Frame(win)
        frame.pack(fill="both", expand=True, padx=10)
        table = ttk.Treeview(frame, columns=("on", "name", "lines"), show="headings", selectmode="browse")
        for col, text, width, anchor in (("on", "Use", 50, "center"), ("name", "Cheat", 560, "w"),
                                         ("lines", "Lines", 60, "e")):
            table.heading(col, text=text)
            table.column(col, width=width, anchor=anchor, stretch=(col == "name"))
        scroll = ttk.Scrollbar(frame, orient="vertical", command=table.yview)
        table.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        table.pack(side="left", fill="both", expand=True)
        items = []

        def mark(c):
            return "\u2714" if c.get("master") or c.get("on") else ""

        def fill():
            table.delete(*table.get_children())
            for i, c in enumerate(items):
                name = c["name"] + ("   (needed by the others - always on)" if c.get("master") else "")
                table.insert("", "end", iid=str(i), values=(mark(c), name, len(c["codes"])))
            on = sum(1 for c in items if c.get("on") and not c.get("master"))
            if items:
                v_note.set(f"{len(items)} cheat(s) for {game['title']} ({game['id']}), {on} switched on. "
                           "Click a line to tick or untick it. Every ticked cheat is on from the moment the "
                           "game starts, so tick only the ones you want - too many at once can crash a game.")

        def flip(row_id):
            c = items[int(row_id)]
            if not c.get("master"):
                c["on"] = not c.get("on")
                fill()
                table.selection_set(row_id)
                table.see(row_id)

        def set_all(value):
            for c in items:
                c["on"] = value
            fill()

        def save():
            try:
                note = ps2cheats.write_file(lib, game["id"], game["title"], items)
            except (ps2cheats.CheatError, OSError) as e:
                messagebox.showerror("Cheats", str(e), parent=win)
                return
            on = sum(1 for c in items if c.get("on") and not c.get("master"))
            ps2extras.set_cheats(lib, game["id"], on > 0)
            log(time.strftime("%H:%M:%S ") + f"cheats: {game['title']} - {on} cheat(s) switched on"
                + (f". {note}" if note else "")
                + (". For a game on the PS2 hard drive, also click 'Send artwork, settings and cheats "
                   "to PS2 HDD...'." if game["id"] in (hdd_ids or ()) else ""))
            if note:
                messagebox.showinfo("Cheats", note, parent=win)
            win.destroy()
            if after:
                after()

        table.bind("<ButtonRelease-1>", lambda e: table.identify_row(e.y) and flip(table.identify_row(e.y)))
        table.bind("<space>", lambda e: table.selection() and flip(table.selection()[0]))
        ttk.Button(row, text="Untick all", command=lambda: set_all(False)).pack(side="left")
        ttk.Button(row, text="Cancel", command=win.destroy).pack(side="right")
        save_btn = ttk.Button(row, text="Save", style="Accent.TButton", command=save)
        save_btn.pack(side="right", padx=6)
        save_btn.state(["disabled"])

        def load(variant=None):
            problem, info = "", {}
            try:
                have = ps2cheats.read_file(lib, game["id"])
            except (ps2cheats.CheatError, OSError):
                have = []
            try:
                check = ps2info.saved_check(game["id"], game["path"]) if game.get("path") else None
                info = ps2cheats.available_info(game["id"], title=(check or {}).get("name") or None,
                                                variant=variant)
                found = info["cheats"]
            except (ps2cheats.CheatError, OSError) as e:
                found, problem = [], str(e)
            except Exception as e:                      # surface, never swallow
                found, problem = [], f"the cheat lookup failed ({e!r})"
            merged = ps2cheats.merge(have, found)

            def done():
                if not win.winfo_exists():
                    return
                items[:] = merged
                fill()
                variants = list(info.get("variants") or [])
                if len(variants) > 1:
                    ver_box.configure(values=variants)
                    v_ver.set(info.get("variant") or variants[0])
                    if not ver_row.winfo_ismapped():
                        ver_row.pack(side="bottom", fill="x", before=frame)
                warn = ""
                if found and not info.get("exact", True):
                    warn = (f"Careful: these codes are listed under '{info.get('game')}', the closest title "
                            "found. If that is a different game, do not use them.")
                elif found and len(variants) > 1 and not info.get("variant_sure", True):
                    warn = ("This game came out in more than one version and the codes differ. The version "
                            "below is a guess - if the cheats do nothing, pick the other one and Save again.")
                v_which.set(warn)
                if warn and not which_label.winfo_ismapped():
                    which_label.pack(anchor="w", before=frame)
                elif not warn and which_label.winfo_ismapped():
                    which_label.pack_forget()
                if items:
                    save_btn.state(["!disabled"])
                if not items:
                    v_note.set(problem or f"No cheats were found for {game['title']} ({game['id']}). "
                               + ("The list covers many American-version games, but not this one."
                                  if game["id"].startswith(("SLUS", "SCUS")) else
                                  "The list only covers American versions of games (IDs starting SLUS "
                                  "or SCUS). Cheat codes are different for each region, so they cannot "
                                  "be borrowed for this copy."))
                elif problem:
                    v_note.set(v_note.get() + f"\n(The online list could not be reached: {problem})")
            events.put(("call", done))
        ver_box.bind("<<ComboboxSelected>>", lambda _e: threading.Thread(
            target=lambda v=v_ver.get(): load(v), daemon=True).start())
        threading.Thread(target=load, daemon=True).start()
        win.controls = {"items": items, "flip": flip, "save": save, "note": v_note, "which": v_which,
                        "ver": v_ver, "ver_box": ver_box}

    # ---- PS2 drive explorer: look at the folders and files on the PS2 drive (read-only) ----
    def on_explore():
        sync_cfg()
        set_hdd_mode(cfg)
        TITLE = "PS2 drive explorer"
        KINDS = {"files": "Files and folders", "game": "Game", "system": "System (nothing to open)",
                 "free": "Free space", "other": "Other (cannot be opened)"}
        win = tk.Toplevel(root)
        win.title(TITLE)
        win.geometry("900x580")
        # where we are: part None is the list of partitions; trail is the folders opened below it
        state = {"part": None, "trail": [], "rows": {}, "cache": {}, "said": 0.0, "open": True,
                 "editors": [], "viewers": [], "want": 0}
        v_path = tk.StringVar(value="PS2 hard drive")
        v_note = tk.StringVar()

        def size_text(n):
            if n < 1024:
                return f"{n} bytes"
            if n < 1 << 20:
                return f"{n / 1024:.0f} KB"
            return fmt_size(n) if n >= 10 << 20 else f"{n / (1 << 20):.1f} MB"

        def say(text):
            if state["open"]:
                v_note.set(text)

        def say_soon(text):
            """From the working thread, at most a few times a second."""
            if time.time() - state["said"] > 0.3:
                state["said"] = time.time()
                events.put(("call", lambda: say(text)))

        def bg(work, then, doing, again=True):
            """Run work(drive) off the window's thread, then hand the result to then() back on it.
            Problems are shown in this window.

            ONE read-only connection to the PS2 drive is opened and kept for as long as this
            window is open: the PS2's NBD server stops answering if it is connected to and
            dropped again for every click. again: if the connection turns out to be dead,
            connect once more and repeat the work."""
            say(doing)

            def job():
                try:
                    for attempt in (1, 2):
                        fresh = held["session"] is None
                        if fresh:
                            held["session"] = HddSession(cfg, read_only=True)
                        try:
                            result = work(held["session"].dev)
                            break
                        except (hdlbridge.BackendError, ConnectionError, TimeoutError):
                            drop_held()                 # the connection is no use any more
                            if fresh or not again or attempt == 2:
                                raise
                except HDD_ERRORS as e:
                    text = "Stopped, as requested." if str(e) == "cancelled" else admin_hint(str(e))
                    stamp(f"drive explorer: {text}")
                    events.put(("call", lambda: say(text)))
                    return
                finally:
                    if not state["open"]:
                        drop_held()                     # the window was closed meanwhile
                events.put(("call", lambda: state["open"] and then(result)))
            state["want"] += 1                          # a newer request replaces one still waiting
            if run_bg(job, TITLE, quiet=True):
                return
            if not again:                               # a copy: never started behind the user's back
                say(f"The program is busy with '{busy['what']}'. Try again when that has finished.")
                return
            say(f"Waiting for '{busy['what']}' to finish...")
            mine = state["want"]
            win.after(1000, lambda: state["open"] and state["want"] == mine and bg(work, then, doing))

        def on_shut():
            """The window is closing: let go of the PS2 drive."""
            unsaved = [e for e in state["editors"] if e.winfo_exists() and not e.controls["locked"]
                       and e.controls["changed"]()]
            if unsaved and not messagebox.askyesno(
                    TITLE, f"{len(unsaved)} open file(s) have changes that are not saved to the PS2.\n\n"
                           "Close and lose them?", default="no", parent=win):
                return
            state["open"] = False
            if busy["on"] and busy["what"] == TITLE:
                cancel.set()                            # the job closes the connection when it stops
            else:
                drop_held()
            win.destroy()

        def show(rows, summary):
            """rows: (name, type, size, changed, what) - what is kept for opening and copying."""
            table.delete(*table.get_children())
            state["rows"].clear()
            for name, kind, size, when, what in rows:
                state["rows"][table.insert("", "end", values=(name, kind, size, when))] = what
            v_path.set("  >  ".join(["PS2 hard drive"] + ([state["part"]["name"]] if state["part"] else [])
                                    + [name for name, _at in state["trail"]]))
            b_up.state(["!disabled"] if state["part"] else ["disabled"])
            say(summary)

        def show_drive(found):
            state["part"], state["trail"] = None, []
            state["cache"]["drive"] = found
            holding = sum(1 for p in found if p["kind"] == "files")
            show([(p["name"], KINDS[p["kind"]] + (f":  {p['title']}" if p["title"] else ""),
                   size_text(p["size"]), "", p) for p in found],
                 f"{len(found)} partitions: {holding} with files, "
                 f"{sum(1 for p in found if p['kind'] == 'game')} game(s). Double-click one to look inside "
                 "(for a game: the files on its disc). Looking changes nothing on the PS2.")

        def show_folder(part, trail, entries, problem=""):
            state["part"], state["trail"] = part, trail
            if problem:
                problem = "  NOTE: " + problem + "."
            show([(e["name"], "Folder" if e["dir"] else "Shortcut" if e["link"] else "File",
                   "" if e["dir"] else size_text(e["size"]), e["when"], e) for e in entries],
                 f"{sum(1 for e in entries if e['dir'])} folder(s), "
                 f"{sum(1 for e in entries if not e['dir'])} file(s), "
                 f"{size_text(sum(e['size'] for e in entries if not e['dir']))}." + problem
                 if entries else "This folder is empty." + problem)

        def load_drive():
            if "drive" in state["cache"]:
                show_drive(state["cache"]["drive"])
                return
            bg(ps2pfs.partitions, show_drive, "Reading the PS2 drive...")

        def load_folder(part, trail):
            at = trail[-1][1] if trail else None
            key = (part["part"]["start"], at)
            if key in state["cache"]:
                show_folder(part, trail, *state["cache"][key])
                return
            name = trail[-1][0] if trail else part["name"]

            def work(dev):
                volume = ps2pfs.Volume(dev, part)
                entries = volume.listdir(
                    at, lambda n, total: say_soon(f"Reading '{name}': {n} of {total}..."), cancel)
                return entries, volume.problem if at is None else ""

            def then(found):
                state["cache"][key] = found
                show_folder(part, trail, *found)
            bg(work, then, f"Reading '{name}'...")

        def on_open(_event=None):
            picked = [state["rows"][i] for i in table.selection() if i in state["rows"]]
            if len(picked) != 1:
                return
            what = picked[0]
            if state["part"] is None:
                if what["kind"] in ("files", "game"):
                    load_folder(what, [])
                else:
                    say(f"'{what['name']}' has nothing in it that can be opened.")
            elif what["dir"]:
                load_folder(state["part"], state["trail"] + [(what["name"], what["at"])])
            elif what["link"] or what["size"] > ps2pfs.VIEW_MAX:
                say(f"'{what['name']}' is too big to show here ({size_text(what['size'])}). To look at it, "
                    "select it and click 'Copy to this PC...'.")
            else:
                open_text(what)

        def open_text(what):
            """Read a small file and show it in a window of its own: text to read or change,
            a picture, or - for anything else - the words in it and its raw bytes."""
            part, trail, name = state["part"], list(state["trail"]), what["name"]

            def work(dev):
                pfs = ps2pfs.Volume(dev, part)
                data = bytearray()
                pfs.read(pfs.inode(what["at"]), data.extend, cancel)
                return bytes(data)

            def then(data):
                parsed = ps2pfs.as_text(data)
                say(f"'{name}' is open in its own window.")
                if parsed is not None:
                    edit_text(part, trail, name, data, parsed)
                elif not show_picture(name, data):
                    show_raw(part, trail, name, data)
            bg(work, then, f"Reading '{name}'...")

        def show_picture(name, data):
            """A window with the picture, if the file is one this PC can show. True if shown."""
            try:
                import io
                from PIL import Image, ImageTk
                img = Image.open(io.BytesIO(data))
                img.load()
                size = img.size
                img.thumbnail((860, 600))
                picture = ImageTk.PhotoImage(img)
            except Exception:                           # not a picture, or pictures cannot be shown
                return False
            pic = tk.Toplevel(win)
            pic.title(f"{name}  -  on the PS2 drive")
            label = ttk.Label(pic, image=picture)
            label.image = picture                       # keep it alive
            label.pack(padx=10, pady=10)
            ttk.Label(pic, text=f"{name}  -  {size[0]} x {size[1]}, {size_text(len(data))}"
                      + ("  (shown smaller)" if img.size != size else "")).pack(padx=10, pady=(0, 6))
            ttk.Button(pic, text="Close", command=pic.destroy).pack(pady=(0, 10))
            pic.controls = {"kind": "picture", "size": size}
            state["viewers"].append(pic)
            return True

        def show_raw(part, trail, name, data):
            """A file that is neither text nor a picture: the words found in it, then its bytes."""
            folder = "/".join(n for n, _at in trail)
            where = f"{part['name']}/{folder + '/' if folder else ''}{name}"
            words, more = ps2pfs.readable(data)
            raw = tk.Toplevel(win)
            raw.title(f"{name}  -  on the PS2 drive")
            raw.geometry("860x600")
            bar_raw = ttk.Frame(raw, padding=8)
            bar_raw.pack(side="bottom", fill="x")
            ttk.Label(raw, wraplength=820, justify="left", text=(
                f"{where}  -  {size_text(len(data))}. This is not a text file, so it cannot be changed here. "
                "Shown: the readable words found in it, then the file byte by byte.")).pack(
                side="bottom", anchor="w", padx=10, pady=(4, 0))
            body = ttk.Frame(raw)
            body.pack(fill="both", expand=True, padx=8, pady=(8, 0))
            box = ps2look.flat(tk.Text(body, wrap="none", font=("Consolas", 10), padx=6, pady=4))
            ys = ttk.Scrollbar(body, orient="vertical", command=box.yview)
            box.configure(yscrollcommand=ys.set)
            ys.pack(side="right", fill="y")
            box.pack(side="left", fill="both", expand=True)
            box.insert("end", "READABLE WORDS IN THIS FILE\n\n")
            box.insert("end", ("\n".join(words) if words else "(none)") + ("\n(and more)" if more else ""))
            box.insert("end", "\n\n\nTHE FILE, BYTE BY BYTE\n\n" + ps2pfs.raw_dump(data))
            if len(data) > ps2pfs.RAW_SHOWN:
                box.insert("end", f"\n\n(only the first {size_text(ps2pfs.RAW_SHOWN)} is listed; "
                                  "use 'Save a copy on this PC...' for the whole file)")
            box.configure(state="disabled")

            def save_copy():
                path = filedialog.asksaveasfilename(parent=raw, title="Save a copy on this PC", initialfile=name)
                if path:
                    try:
                        with open(path, "wb") as f:
                            f.write(data)
                    except OSError as e:
                        messagebox.showerror(TITLE, str(e), parent=raw)
            ttk.Button(bar_raw, text="Save a copy on this PC...", command=save_copy).pack(side="left")
            ttk.Button(bar_raw, text="Close", command=raw.destroy).pack(side="right")
            raw.controls = {"kind": "raw", "box": box, "words": words}
            state["viewers"].append(raw)

        def edit_text(part, trail, name, data, parsed):
            text, encoding, newline = parsed
            folder = "/".join(n for n, _at in trail)
            opl_name = cfg.get("hdd_test_opl", ps2hdd.OPL_PARTITION)
            where = f"{part['name']}/{folder + '/' if folder else ''}{name}"
            if part["name"] != opl_name:
                locked = (f"Read only: from here, files can only be changed on {opl_name}. "
                          "'Save a copy on this PC...' still works.")
            elif any(" " in n or not n.isascii() for n in [name] + [n for n, _at in trail]):
                locked = ("Read only: this file or its folder has a space or an unusual letter in its name, "
                          "which the tool that writes to the PS2 cannot handle.")
            else:
                locked = ""
            cur = {"data": data}                        # the file as it is on the PS2
            ed = tk.Toplevel(win)
            ed.title(f"{name}  -  on the PS2 drive")
            ed.geometry("820x600")
            v_ed = tk.StringVar(value=locked or
                                f"{where}  -  {size_text(len(data))}. Change it, then click 'Save to the PS2'.")
            bar_ed = ttk.Frame(ed, padding=8)
            bar_ed.pack(side="bottom", fill="x")
            ttk.Label(ed, textvariable=v_ed, wraplength=780, justify="left").pack(
                side="bottom", anchor="w", padx=10, pady=(4, 0))
            body = ttk.Frame(ed)
            body.pack(fill="both", expand=True, padx=8, pady=(8, 0))
            box = ps2look.flat(tk.Text(body, wrap="none", font=("Consolas", 10), undo=True, padx=6, pady=4))
            ys = ttk.Scrollbar(body, orient="vertical", command=box.yview)
            xs = ttk.Scrollbar(body, orient="horizontal", command=box.xview)
            box.configure(yscrollcommand=ys.set, xscrollcommand=xs.set)
            ys.pack(side="right", fill="y")
            xs.pack(side="bottom", fill="x")
            box.pack(side="left", fill="both", expand=True)
            box.insert("1.0", text)
            box.edit_reset()
            if locked:
                box.configure(state="disabled")

            def now():
                return ps2pfs.from_text(box.get("1.0", "end-1c"), encoding, newline)

            def changed():
                try:
                    return now() != cur["data"]
                except UnicodeEncodeError:
                    return True

            def saved(new, kept):
                cur["data"] = new
                if ed.winfo_exists():
                    v_ed.set(f"Saved to the PS2 and read back correctly. The file as it was is kept in {kept}. "
                             "'Undo last change...' on the hard drive tab puts the PS2 back. "
                             "OPL reads its settings when it starts, so restart OPL to see the change.")
                state["cache"].clear()                  # sizes and dates in the explorer are out of date
                root.after(600, lambda: state["open"] and not busy["on"] and refresh())

            def save(ask=True):
                try:
                    new = now()
                except UnicodeEncodeError:
                    messagebox.showerror(TITLE, "There is a letter or symbol in the text that this file "
                                                "cannot hold. Remove it and save again.", parent=ed)
                    return
                if new == cur["data"]:
                    v_ed.set("Nothing has been changed, so there is nothing to save.")
                    return
                if len(new) > ps2pfs.TEXT_MAX:
                    messagebox.showerror(TITLE, "The text is now too big to save from here (over 1 MB).", parent=ed)
                    return
                if busy["on"]:
                    v_ed.set(f"The program is busy with '{busy['what']}'. Save again when that has finished.")
                    return
                about = fmt_duration(part["size"] / (HDD_READ_MB_PER_SEC * 2 ** 20) + 30)
                if ask and not messagebox.askyesno(
                        TITLE,
                        f"Write the changed '{name}' to the PS2's hard drive?\n\n"
                        "THIS CHANGES THE PS2 DRIVE.\n\n"
                        f"The program first reads the PS2's whole settings area ({size_text(part['size'])}, "
                        f"about {about} over the network), changes the file on a working copy on this PC, "
                        "then writes only what changed and reads it back to be sure.\n\n"
                        "The file as it was is kept on this PC, and 'Undo last change...' on the hard drive "
                        "tab can put the PS2 back.\n\nLeave the PS2 on the NBD screen until it has finished.",
                        icon="warning", default="no", parent=ed):
                    return
                old = cur["data"]

                def job():
                    stamp(f"PS2 hard drive: saving the changed {where} (reading the settings area first)...")
                    kept, _undo = save_text_to_opl(cfg, folder, name, old, new, stamp,
                                                   lambda pct: events.put(("progress", pct)))
                    events.put(("call", lambda: saved(new, kept)))
                if run_bg(job, "Save file to PS2"):
                    v_ed.set(f"Saving to the PS2 (about {about})... The log in the main window shows how far "
                             "it has got. Do not turn the PS2 off.")

            def save_copy():
                try:
                    new = now()
                except UnicodeEncodeError:
                    new = box.get("1.0", "end-1c").encode("utf-8")
                path = filedialog.asksaveasfilename(parent=ed, title="Save a copy on this PC", initialfile=name)
                if path:
                    try:
                        with open(path, "wb") as f:
                            f.write(new)
                    except OSError as e:
                        messagebox.showerror(TITLE, str(e), parent=ed)
                        return
                    v_ed.set(f"A copy was saved on this PC: {os.path.normpath(path)}. The PS2 was not changed.")

            def shut():
                if not locked and changed() and not messagebox.askyesno(
                        TITLE, f"'{name}' has changes that are not saved to the PS2.\n\nClose and lose them?",
                        default="no", parent=ed):
                    return
                ed.destroy()

            if not locked:
                ttk.Button(bar_ed, text="Save to the PS2", command=save, style="Accent.TButton").pack(side="left")
            ttk.Button(bar_ed, text="Save a copy on this PC...", command=save_copy).pack(side="left", padx=4)
            ttk.Button(bar_ed, text="Close", command=shut).pack(side="right")
            ed.protocol("WM_DELETE_WINDOW", shut)
            ed.controls = {"box": box, "save": save, "note": v_ed, "locked": locked, "changed": changed,
                           "shut": shut}
            state["editors"].append(ed)
            box.focus_set()

        def go_up(_event=None):
            if state["part"] is None:
                return
            if state["trail"]:
                load_folder(state["part"], state["trail"][:-1])
            else:
                load_drive()

        def refresh():
            state["cache"].clear()
            if state["part"] is None:
                load_drive()
            else:
                load_folder(state["part"], state["trail"])

        def copy_to(folder):
            """Copy what is selected into a folder on this PC."""
            picked = [state["rows"][i] for i in table.selection() if i in state["rows"]]
            if state["part"] is None:                   # whole partitions
                jobs = [(p, [(p["name"], None, True)]) for p in picked if p["kind"] == "files"]
            else:
                jobs = [(state["part"], [(e["name"], e["at"], e["dir"]) for e in picked])]
            names = [name for _part, items in jobs for name, _at, _dir in items]

            def work(dev):
                files = size = links = 0
                for part, items in jobs:
                    pfs = ps2pfs.Volume(dev, part)
                    steps, total, left_out = ps2pfs.plan_copy(
                        pfs, items, folder,
                        lambda n, found: say_soon(f"Looking through the folders: {n} file(s), "
                                                  f"{size_text(found)} so far..."), cancel)
                    if shutil.disk_usage(folder).free < total + (64 << 20):
                        raise IsoError(f"not enough room in {folder}: {size_text(total)} is needed")

                    def progress(n, done, total, name):
                        events.put(("progress", done * 100 / (total or 1)))
                        say_soon(f"Copying '{name}'  -  {size_text(done)} of {size_text(total)}"
                                 f"  ({n} file(s) done). 'Stop' leaves what is already copied.")
                    n, done = ps2pfs.run_copy(pfs, steps, total, progress, cancel)
                    files, size, links = files + n, size + done, links + left_out
                return files, size, links

            def then(result):
                files, size, links = result
                text = (f"{files} file(s), {size_text(size)}, copied to {folder}"
                        + (f" ({links} shortcut(s) were left out)" if links else "") + ".")
                stamp(f"drive explorer: {', '.join(names[:6])}{'...' if len(names) > 6 else ''}: {text}")
                say("Done: " + text)
            stamp(f"drive explorer: copying {', '.join(names[:6])}{'...' if len(names) > 6 else ''} "
                  f"from the PS2 drive to {folder} (the PS2 is not changed)...")
            bg(work, then, "Looking through the folders...", again=False)

        def on_copy():
            picked = [state["rows"][i] for i in table.selection() if i in state["rows"]]
            if state["part"] is None:
                picked = [p for p in picked if p["kind"] == "files"]
            if not picked:
                messagebox.showinfo(
                    TITLE, "Select one or more files or folders in the list first."
                    if state["part"] else
                    "Select one or more partitions that say 'Files and folders' first.\n\n"
                    "(A whole game is copied with 'Copy to this PC...' above the list of games. To copy "
                    "single files out of a game, open the game here first.)", parent=win)
                return
            if busy["on"]:
                say(f"The program is busy with '{busy['what']}'. Try again when that has finished.")
                return
            folder = filedialog.askdirectory(parent=win, title="Folder on this PC to copy into")
            if folder:
                copy_to(os.path.normpath(folder))

        top = ttk.Frame(win, padding=8)
        top.pack(fill="x")
        b_up = ttk.Button(top, text="Up", width=6, command=go_up)
        b_up.pack(side="left")
        ttk.Button(top, text="Refresh", command=refresh).pack(side="left", padx=4)
        ttk.Label(top, textvariable=v_path, style="Title.TLabel").pack(side="left", padx=10)
        bottom = ttk.Frame(win, padding=8)
        bottom.pack(side="bottom", fill="x")
        ttk.Button(bottom, text="Copy to this PC...", command=on_copy, style="Accent.TButton").pack(side="left")
        ttk.Button(bottom, text="Stop", command=cancel.set).pack(side="left", padx=4)
        ttk.Button(bottom, text="Close", command=on_shut).pack(side="right")
        win.protocol("WM_DELETE_WINDOW", on_shut)
        ttk.Label(win, textvariable=v_note, wraplength=860, justify="left").pack(
            side="bottom", anchor="w", padx=10, pady=(4, 0))
        frame, table = make_table(win, (("title", "Name", 330, "w"), ("kind", "Type", 270, "w"),
                                        ("len", "Size", 90, "e"), ("when", "Changed", 130, "w")), "extended")
        for col in ("title", "kind", "len", "when"):    # kept in folder order: no sorting by heading
            table.heading(col, command="")
        frame.pack(fill="both", expand=True, padx=8)
        table.bind("<Double-1>", on_open)
        table.bind("<Return>", on_open)
        table.bind("<BackSpace>", go_up)
        win.controls = {"table": table, "state": state, "open": on_open, "up": go_up, "refresh": refresh,
                        "copy": copy_to, "note": v_note, "path": v_path}
        if not drive_mode(cfg) and not cfg.get("hdd_test_image") and not seen["nbd"]:
            b_up.state(["disabled"])
            say("The PS2 is not ready. On the PS2: OPL menu > Start NBD Server, and wait for "
                "'NBD Server running'. Then click Refresh.")
        else:
            load_drive()
        return win

    # ---- read-only health check of the PS2 drive ----
    def on_drive_check():
        sync_cfg()
        set_hdd_mode(cfg)
        if not drive_mode(cfg) and not cfg.get("hdd_test_image") and not messagebox.askyesno(
                "Check the PS2 drive",
                "This reads the PS2 drive's list of contents and checks it for damage. Nothing is changed.\n\n"
                "Before you click Yes, on the PS2: OPL menu > Start NBD Server, and wait for "
                "'NBD Server running'."):
            return

        def job():
            stamp("drive check: reading the PS2 drive (nothing is changed)...")
            session = HddSession(cfg, read_only=True)
            try:
                result = ps2drivecheck.check(session.dev, lambda pct: events.put(("progress", pct)), cancel)
            except ps2drivecheck.CheckError as e:
                stamp(f"drive check: {e}")
                if str(e) != "cancelled":
                    events.put(("alert", ("Check the PS2 drive", str(e))))
                return
            finally:
                session.close()
            for line in ps2drivecheck.describe(result).splitlines():
                stamp("drive check: " + line)
            events.put(("call", lambda: show_findings(
                "Check the PS2 drive",
                "The PS2 drive looks healthy" if result["ok"] else "The PS2 drive has problems",
                result["findings"])))
        run_bg(job, "Check the PS2 drive")

    def show_findings(title, headline, findings):
        """A window listing (level, title, advice) lines, worst first."""
        win = tk.Toplevel(root)
        win.title(title)
        win.transient(root)
        win.geometry("760x560")
        ttk.Label(win, text=headline, style="Title.TLabel").pack(anchor="w", padx=16, pady=(14, 6))
        row = ttk.Frame(win, padding=12)
        row.pack(side="bottom", fill="x")
        ttk.Button(row, text="Close", command=win.destroy).pack(side="right")
        box = ps2look.flat(tk.Text(win, wrap="word", font=("Segoe UI", 10), padx=10, pady=8))
        box.pack(fill="both", expand=True, padx=16)
        pal = ps2look.now
        for level in ("good", "warn", "bad"):
            box.tag_configure(level, foreground=pal[level], font=("Segoe UI", 10, "bold"))
        box.tag_configure("advice", lmargin1=58, lmargin2=58, foreground=pal["muted"])
        order = {"bad": 0, "warn": 1, "good": 2}
        for level, head_text, advice in sorted(findings, key=lambda r: order.get(r[0], 1)):
            box.insert("end", {"good": "  OK     ", "warn": "  CHECK  ", "bad": "  FIX    "}.get(level, "  "), level)
            box.insert("end", head_text + "\n")
            if advice:
                box.insert("end", advice + "\n", "advice")
        box.configure(state="disabled")
        win.controls = {"box": box}
        return win

    # ---- what OPL's error numbers mean ----
    def on_error_help(parent=None):
        sync_cfg()
        win = tk.Toplevel(parent or root)
        win.title("OPL error numbers")
        win.transient(parent or root)
        win.geometry("760x560")
        ttk.Label(win, text="What does OPL's error mean?", style="Title.TLabel").pack(anchor="w", padx=16, pady=(14, 2))
        ttk.Label(win, text="Type the number the PS2 shows (for example 300), or a few words of the message.",
                  style="Muted.TLabel").pack(anchor="w", padx=16)
        row = ttk.Frame(win, padding=(16, 8))
        row.pack(fill="x")
        v_code = tk.StringVar()
        entry = ttk.Entry(row, textvariable=v_code, width=30)
        entry.pack(side="left")
        nav = ttk.Frame(win, padding=12)
        nav.pack(side="bottom", fill="x")
        box = ps2look.flat(tk.Text(win, wrap="word", font=("Segoe UI", 10), padx=10, pady=8, state="disabled"))
        box.pack(fill="both", expand=True, padx=16)
        box.tag_configure("head", font=("Segoe UI", 11, "bold"))
        box.tag_configure("shown", foreground=ps2look.now["muted"])
        box.tag_configure("step", lmargin1=20, lmargin2=38)
        settings = dict(cfg, pc_ip=local_ip_for(cfg["ps2_ip"]))

        def put(items):
            box.configure(state="normal")
            box.delete("1.0", "end")
            for r in items:
                box.insert("end", r["title"] + "\n", "head")
                if r.get("shown"):
                    box.insert("end", "OPL shows: " + r["shown"] + "\n", "shown")
                box.insert("end", r["means"] + "\n")
                for n, step in enumerate(r["fix"], 1):
                    box.insert("end", f"{n}. {step}\n", "step")
                box.insert("end", "\n")
            box.configure(state="disabled")

        def explain(_e=None):
            text = v_code.get().strip()
            if text:
                put([ps2errors.explain(text, settings)])

        def show_all():
            put([ps2errors.explain(r["code"] if r.get("code") else r.get("shown") or r["title"], settings)
                 for r in ps2errors.all_errors()])
        ttk.Button(row, text="Explain", command=explain, style="Accent.TButton").pack(side="left", padx=6)
        ttk.Button(row, text="Show all errors", command=show_all).pack(side="left")
        ttk.Button(nav, text="Close", command=win.destroy).pack(side="right")
        entry.bind("<Return>", explain)
        entry.focus_set()
        win.controls = {"code": v_code, "explain": explain, "all": show_all, "box": box}

    # ---- the user's own notes on a game ----
    def on_notes():
        games = selected_games()
        if len(games) != 1 or not GAME_ID_RE.fullmatch(games[0]["id"]):
            messagebox.showinfo("Notes", "Select one game in the list first.")
            return
        game = games[0]
        win = tk.Toplevel(root)
        win.title("Notes - " + game["title"])
        win.transient(root)
        win.geometry("620x380")
        ttk.Label(win, text="Your notes on " + game["title"], style="Title.TLabel", wraplength=580,
                  justify="left").pack(anchor="w", padx=16, pady=(14, 2))
        ttk.Label(win, text="For example what made it work: 'needs Mode 6', 'videos stutter on the network'.",
                  style="Muted.TLabel").pack(anchor="w", padx=16)
        nav = ttk.Frame(win, padding=12)
        nav.pack(side="bottom", fill="x")
        box = ps2look.flat(tk.Text(win, wrap="word", font=("Segoe UI", 10), padx=8, pady=6, height=8))
        box.pack(fill="both", expand=True, padx=16, pady=8)
        box.insert("end", load_notes().get(game["id"], ""))

        def save():
            try:
                save_note(game["id"], box.get("1.0", "end")[:2000])
            except OSError as e:
                messagebox.showwarning("Notes", str(e), parent=win)
                return
            win.destroy()
            if detail["id"] == game["id"]:
                show_details(game["id"], game["title"])

        def share():
            import webbrowser
            webbrowser.open("https://github.com/ps2homebrew/Open-PS2-Loader-Compatibility-list")
        ttk.Button(nav, text="Save", command=save, style="Accent.TButton").pack(side="left")
        ttk.Button(nav, text="Cancel", command=win.destroy).pack(side="left", padx=6)
        ttk.Button(nav, text="Open the public OPL compatibility list (web page)", command=share).pack(side="right")
        win.controls = {"box": box, "save": save}
        box.focus_set()

    # ---- find the PS2 on the network ----
    def on_find_ps2():
        sync_cfg()
        win = tk.Toplevel(root)
        win.title("Find the PS2")
        win.transient(root)
        win.geometry("640x420")
        v_head = tk.StringVar(value="Looking for PlayStation 2s on your network... (about half a minute)")
        ttk.Label(win, textvariable=v_head, style="Title.TLabel", wraplength=600, justify="left").pack(
            anchor="w", padx=16, pady=(14, 4))
        ttk.Label(win, style="Muted.TLabel", wraplength=600, justify="left", text=(
            "The PS2 must be switched on with OPL running and its network cable in. If none is found: "
            "in OPL > Network Settings set the PS2's 'IP address type' to Static and give it an address "
            "like this PC's but with a different last number, then OK and Save Changes.")).pack(anchor="w", padx=16)
        nav = ttk.Frame(win, padding=12)
        nav.pack(side="bottom", fill="x")
        frame_f, tree_f = make_table(win, (("title", "Address", 150, "w"), ("mac", "Network card", 170, "w"),
                                           ("note", "", 240, "w")), "browse")
        frame_f.pack(fill="both", expand=True, padx=16, pady=8)
        stop = threading.Event()
        alive = lambda: bool(win.winfo_exists())

        def show(found, error):
            if not alive():
                return
            tree_f.delete(*tree_f.get_children())
            for d in found:
                note = ("Sony network card" if d["sony"] else "") + \
                       ("  -  hard drive link started" if d["hdd_link"] else "")
                tree_f.insert("", "end", iid=d["ip"], values=(d["ip"], d["mac"], note.strip(" -")))
            if error:
                v_head.set("The search failed: " + error)
            elif not found:
                v_head.set("No PlayStation 2 was found on your network.")
            else:
                v_head.set(f"Found {len(found)}: select it and click 'Use this address'."
                           + ("  (It is the address already set.)" if [d["ip"] for d in found] == [cfg["ps2_ip"]]
                              else ""))
                tree_f.selection_set(found[0]["ip"])
            again.configure(state="normal")

        def run():
            again.configure(state="disabled")
            v_head.set("Looking for PlayStation 2s on your network... (about half a minute)")
            mine = local_ip_for(cfg["ps2_ip"])

            def work():
                found, error = [], ""
                try:
                    found = ps2tools.find_ps2(mine, None, stop)
                except Exception as e:                  # surface, never swallow
                    error = repr(e)
                events.put(("call", lambda: show(found, error)))
            threading.Thread(target=work, daemon=True).start()

        def use():
            sel = tree_f.selection()
            if not sel:
                return
            v_ip.set(sel[0])
            sync_cfg()
            refresh()
            log(f"PS2 address set to {sel[0]}. If the firewall rule was made for the old address, click "
                "'Allow PS2 through firewall...' once more.")
            close()

        def close():
            stop.set()
            win.destroy()
        again = ttk.Button(nav, text="Look again", command=run)
        again.pack(side="left")
        ttk.Button(nav, text="Use this address", command=use, style="Accent.TButton").pack(side="left", padx=6)
        ttk.Button(nav, text="Close", command=close).pack(side="right")
        win.protocol("WM_DELETE_WINDOW", close)
        win.controls = {"head": v_head, "tree": tree_f}
        run()

    # ---- safety copies of the virtual memory cards ----
    def on_card_copies():
        sync_cfg()
        lib = cfg["library"]
        win = tk.Toplevel(root)
        win.title("Virtual memory card safety copies")
        win.transient(root)
        win.geometry("720x480")
        ttk.Label(win, text="Safety copies of your virtual memory cards", style="Title.TLabel").pack(
            anchor="w", padx=16, pady=(14, 2))
        ttk.Label(win, style="Muted.TLabel", wraplength=680, justify="left", text=(
            "Games set to save on this PC keep their saves in a card file. The program copies each card "
            f"whenever it has changed (the last {ps2tools.VMC_KEEP} copies are kept), so a spoiled save can "
            "be undone. Pick a copy and click 'Go back to this copy'.")).pack(anchor="w", padx=16)
        nav = ttk.Frame(win, padding=12)
        nav.pack(side="bottom", fill="x")
        frame_c, tree_c = make_table(win, (("title", "Card (game)", 300, "w"), ("when", "Copy made", 170, "w"),
                                           ("size", "Size", 80, "e")), "browse")
        frame_c.pack(fill="both", expand=True, padx=16, pady=8)
        rows = {}
        names = {g["id"]: g["title"] for g in list_library(lib)}

        def fill():
            tree_c.delete(*tree_c.get_children())
            rows.clear()
            for card, copies in sorted(ps2tools.vmc_backups(lib).items()):
                label = card + ("  -  " + names[card] if card in names else "")
                for path, when, size in copies:
                    item = tree_c.insert("", "end", values=(
                        label, time.strftime("%d %b %Y  %H:%M", time.localtime(when)), fmt_size(size)))
                    rows[item] = (card, path, when)
            if not rows:
                tree_c.insert("", "end", values=("(no copies yet - they are made after a game has saved)", "", "0 MB"))

        def playing():
            srv = server["obj"]
            return ps2_status(srv.status() if srv else [])[1] == "playing"

        def now():
            if playing():
                messagebox.showinfo("Safety copies", "A game is being played. Try again when it is closed.",
                                    parent=win)
                return
            made = ps2tools.vmc_backup_pass(lib)
            fill()
            messagebox.showinfo("Safety copies", f"{len(made)} card(s) copied." if made else
                                "Nothing has changed since the last copies.", parent=win)

        def back():
            sel = tree_c.selection()
            if not sel or sel[0] not in rows:
                messagebox.showinfo("Safety copies", "Select a copy in the list first.", parent=win)
                return
            card, path, when = rows[sel[0]]
            if playing():
                messagebox.showinfo("Safety copies", "A game is being played. Close the game on the PS2 "
                                    "first, then try again.", parent=win)
                return
            if not messagebox.askyesno(
                    "Safety copies",
                    f"Put card '{card}' back to how it was on "
                    f"{time.strftime('%d %b %Y at %H:%M', time.localtime(when))}?\n\n"
                    "Saves made after that are taken off the card. The card as it is now is kept "
                    "as one more safety copy, so this can itself be undone.", parent=win, default="no"):
                return
            try:
                ps2tools.vmc_restore(lib, card, path)
            except OSError as e:
                messagebox.showwarning("Safety copies", f"The card was not changed: {e}", parent=win)
                return
            log(f"saves: virtual memory card '{card}' put back to its copy of "
                f"{time.strftime('%d %b %Y %H:%M', time.localtime(when))}")
            fill()
        ttk.Button(nav, text="Go back to this copy...", command=back, style="Accent.TButton").pack(side="left")
        ttk.Button(nav, text="Make copies now", command=now).pack(side="left", padx=6)
        ttk.Button(nav, text="Close", command=win.destroy).pack(side="right")
        win.controls = {"tree": tree_c, "rows": rows, "fill": fill}
        fill()

    # ---- games on a USB drive ----
    def on_usb():
        sync_cfg()
        games = [g for g in selected_games() if GAME_ID_RE.fullmatch(g["id"])]
        win = tk.Toplevel(root)
        win.title("Games on a USB drive")
        win.transient(root)
        win.geometry("820x640")
        ttk.Label(win, text="Put games on a USB stick or drive", style="Title.TLabel").pack(
            anchor="w", padx=16, pady=(14, 2))
        ttk.Label(win, style="Muted.TLabel", wraplength=780, justify="left", text=(
            "For a PS2 with no network or hard drive: OPL plays the games straight from the USB drive. "
            "The drive must be FAT32 or exFAT; nothing on it is erased.")).pack(anchor="w", padx=16)
        row = ttk.Frame(win, padding=(16, 8))
        row.pack(fill="x")
        ttk.Label(row, text="USB drive:").pack(side="left")
        v_drive = tk.StringVar()
        box = ttk.Combobox(row, textvariable=v_drive, state="readonly", width=46)
        box.pack(side="left", padx=6)
        nav = ttk.Frame(win, padding=12)
        nav.pack(side="bottom", fill="x")
        v_plan = tk.StringVar()
        ttk.Label(win, textvariable=v_plan, wraplength=780, justify="left").pack(anchor="w", padx=16, pady=(0, 6))
        ttk.Label(win, text="Games on the drive now:", style="Muted.TLabel").pack(anchor="w", padx=16)
        frame_u, tree_u = make_table(win, (("title", "Title", 380, "w"), ("id", "Game ID", 110, "w"),
                                           ("size", "Size", 90, "e"), ("kind", "Stored as", 130, "w")), "browse")
        frame_u.pack(fill="both", expand=True, padx=16, pady=(2, 0))
        state = {"roots": {}, "root": None, "plan": None, "on": {}}
        alive = lambda: bool(win.winfo_exists())

        def look():
            try:
                drives = ps2usb.list_drives()
            except (ps2usb.UsbError, OSError):
                drives = []
            keep = {k: v for k, v in state["roots"].items() if v.get("folder")}
            state["roots"] = keep
            for d in drives:
                name = (f"{d['letter']}:  {d['label'] or 'USB drive'}  ({d['fs'] or 'not formatted'}, "
                        f"{fmt_size(d['free'])} free of {fmt_size(d['size'])})")
                state["roots"][name] = {"root": d["letter"] + ":\\"}
            names = list(state["roots"])
            box.configure(values=names)
            if v_drive.get() not in names:
                v_drive.set(names[0] if names else "")
            paint()

        def other():
            folder = filedialog.askdirectory(title="The USB drive (or a folder to use instead)", parent=win)
            if folder:
                folder = os.path.normpath(folder)
                state["roots"][folder] = {"root": folder, "folder": True}
                box.configure(values=list(state["roots"]))
                v_drive.set(folder)
                paint()

        def paint(_e=None):
            if not alive():
                return
            tree_u.delete(*tree_u.get_children())
            state["on"].clear()
            entry = state["roots"].get(v_drive.get())
            state["root"] = entry["root"] if entry else None
            state["plan"] = None
            copy_btn.configure(state="disabled")
            if not entry:
                v_plan.set("No USB drive found. Plug one in and click 'Look again'.")
                return
            usb_root = entry["root"]
            try:
                for g in ps2usb.inspect(usb_root):
                    item = tree_u.insert("", "end", values=(
                        g["title"], g["id"], fmt_size(g["size"]),
                        {"ul": "1 GB parts", "zso": "compressed"}.get(g["format"], "whole game")
                        + ("" if g.get("complete", True) else " - INCOMPLETE")))
                    state["on"][item] = g
                plan = ps2usb.plan(usb_root, games, library=cfg["library"])
            except (ps2usb.UsbError, OSError) as e:
                v_plan.set(f"That drive cannot be used: {e}")
                return
            if not plan["ok"]:
                v_plan.set("That drive cannot be used: " + plan["problem"])
                return
            if not games:
                v_plan.set("No games are selected. Close this, select games in the main list, "
                           "then open it again to copy them.")
                return
            todo = [e for e in plan["games"] if e["how"] in ("whole", "ul")]
            there = sum(1 for e in plan["games"] if e["how"] == "there")
            cannot = [e for e in plan["games"] if e["how"] == "no"]
            lines = [f"{len(todo)} of the {len(games)} selected game(s) will be copied: "
                     f"{fmt_size(plan['need'])} needed, {fmt_size(plan['free'])} free."]
            parts = sum(1 for e in todo if e["how"] == "ul")
            if parts:
                lines.append(f"{parts} of them are 4 GB or more and go on in 1 GB parts (needed on FAT32).")
            if there:
                lines.append(f"{there} are already on the drive.")
            for e in cannot[:3]:
                lines.append(f"Cannot copy '{e['title']}': {e['why']}")
            if not plan["fits"]:
                lines.append("They do NOT all fit - select fewer games.")
            v_plan.set("\n".join(lines))
            state["plan"] = plan
            if todo and plan["fits"]:
                copy_btn.configure(state="normal")

        def copy():
            usb_root, plan = state["root"], state["plan"]
            if not plan:
                return
            todo = [e["game"] for e in plan["games"] if e["how"] in ("whole", "ul")]
            if not messagebox.askyesno(
                    "Games on a USB drive",
                    f"Copy {len(todo)} game(s), {fmt_size(plan['need'])}, to {usb_root} ?\n\n"
                    "Their covers, settings and cheats go too. Nothing already on the drive is erased.",
                    parent=win):
                return

            def job():
                stamp(f"usb: copying {len(todo)} game(s) to {usb_root}...")
                try:
                    results = ps2usb.send(usb_root, todo, cfg["library"],
                                          lambda pct: events.put(("progress", pct)), cancel, stamp)
                    titles = {g["id"]: g["title"] for g in todo}
                    for gid, text in results:
                        stamp(f"usb: {titles.get(gid, gid)}: {text}")
                    stamp("usb: " + ps2usb.opl_note(plan["fs"]))
                    stamp("usb: before unplugging, use Windows' 'Safely remove hardware'.")
                finally:
                    events.put(("call", paint))
            if run_bg(job, "Copy to USB drive"):
                copy_btn.configure(state="disabled")
                v_plan.set("Copying... the bar at the bottom of the main window shows progress; "
                           "'Cancel' there stops it.")

        def remove():
            sel = tree_u.selection()
            game = state["on"].get(sel[0]) if sel else None
            if not game:
                messagebox.showinfo("Games on a USB drive", "Select a game in the list of games on the drive.",
                                    parent=win)
                return
            if busy["on"]:
                messagebox.showinfo("Busy", f"Wait for '{busy['what']}' to finish.", parent=win)
                return
            if not messagebox.askyesno("Games on a USB drive",
                                       f"Delete '{game['title']}' from the USB drive?\n\n"
                                       "The copy in your games folder on this PC is not touched.",
                                       parent=win, default="no"):
                return
            try:
                ps2usb.remove(state["root"], game)
                log(f"usb: removed '{game['title']}' from {state['root']}")
            except (ps2usb.UsbError, OSError, ValueError) as e:
                messagebox.showwarning("Games on a USB drive", str(e), parent=win)
            paint()

        ttk.Button(row, text="Look again", command=look).pack(side="left")
        ttk.Button(row, text="Other folder...", command=other).pack(side="left", padx=6)
        box.bind("<<ComboboxSelected>>", paint)
        copy_btn = ttk.Button(nav, text="Copy the selected games to the drive", command=copy,
                              style="Accent.TButton", state="disabled")
        copy_btn.pack(side="left")
        ttk.Button(nav, text="Remove from the drive...", command=remove).pack(side="left", padx=6)
        ttk.Button(nav, text="Close", command=win.destroy).pack(side="right")
        win.controls = {"state": state, "paint": paint, "plan": v_plan, "drive": v_drive, "box": box,
                        "tree": tree_u}
        look()

    # ---- update OPL ----
    def on_opl_update():
        win = tk.Toplevel(root)
        win.title("Update OPL")
        win.transient(root)
        win.geometry("700x430")
        ttk.Label(win, text="Update Open PS2 Loader (OPL)", style="Title.TLabel").pack(anchor="w", padx=16, pady=(14, 4))
        v_text = tk.StringVar(value="Looking for the newest OPL...")
        ttk.Label(win, textvariable=v_text, wraplength=660, justify="left").pack(anchor="w", padx=16, pady=4)
        ttk.Label(win, style="Muted.TLabel", wraplength=660, justify="left", text=(
            "How to use it: copy the file to a USB stick, plug the stick into the PS2 and start "
            "OPNPS2LD.ELF from it (the same way you started the present one). Your old OPL stays "
            "on the stick as OPNPS2LD.OLD in case you want to go back.")).pack(anchor="w", padx=16, pady=(8, 0))
        nav = ttk.Frame(win, padding=12)
        nav.pack(side="bottom", fill="x")
        state = {"info": None, "elf": None}
        alive = lambda: bool(win.winfo_exists())

        def have_text():
            have = ps2oplupd.current(APP_DIR)
            return have, ("You have: " + have["version"] if have else "You have: not known")

        def found_elf(have):
            if have:
                for name in sorted(os.listdir(have["folder"])):
                    if name.upper().endswith(".ELF"):
                        return os.path.join(have["folder"], name)
            return None

        def show(info, error):
            if not alive():
                return
            have, line = have_text()
            state["elf"] = found_elf(have)
            if error:
                v_text.set(f"{line}\nThe newest version could not be looked up: {error}")
            else:
                state["info"] = info
                when = (info.get("published") or "")[:10]
                newer = ps2oplupd.is_newer(info, have)
                v_text.set(f"{line}\nNewest:   {info['version']}" + (f"   (built {when})" if when else "") + "\n\n"
                           + ("A newer OPL is available. Click 'Download the newest OPL'." if newer else
                              "You already have the newest OPL - nothing to do."))
                get_btn.configure(state="normal")
                get_btn.configure(style="Accent.TButton" if newer else "TButton")
            usb_btn.configure(state="normal" if state["elf"] else "disabled")

        def look():
            info, error = None, ""
            try:
                info = ps2oplupd.latest()
            except ps2oplupd.OplError as e:
                error = str(e)
            except Exception as e:                      # surface, never swallow
                error = repr(e)
            events.put(("call", lambda: show(info, error)))

        def get():
            info = state["info"]
            if not info:
                return

            def job():
                try:
                    dest = os.path.join(APP_DIR, "OPL-" + info["version"])
                    stamp(f"OPL: downloading {info['version']}...")
                    archive = ps2oplupd.download(info, os.path.join(APP_DIR, "opldownload"),
                                                 lambda pct: events.put(("progress", pct)), cancel)
                    os.makedirs(dest, exist_ok=True)
                    elf, _others = ps2oplupd.extract_elf(archive, dest, ps2extras.find_tool("7zr.exe"))
                    final = os.path.join(dest, "OPNPS2LD.ELF")
                    if os.path.abspath(elf) != os.path.abspath(final):
                        os.replace(elf, final)
                    shutil.rmtree(os.path.join(APP_DIR, "opldownload"), ignore_errors=True)
                    stamp(f"OPL: {info['version']} is ready in {dest}")
                except (ps2oplupd.OplError, OSError) as e:
                    stamp(f"OPL: not downloaded - {e}")
                    if str(e) != "cancelled":
                        events.put(("alert", ("Update OPL", str(e))))
                events.put(("call", lambda: show(state["info"], "")))
            run_bg(job, "Download OPL")

        def to_usb():
            folder = None
            try:
                drives = ps2usb.list_drives()
            except (ps2usb.UsbError, OSError):
                drives = []
            if len(drives) == 1 and messagebox.askyesno(
                    "Update OPL", f"Copy OPL onto the USB drive {drives[0]['letter']}: "
                    f"({drives[0]['label'] or 'no name'})?", parent=win):
                folder = drives[0]["letter"] + ":\\"
            if not folder:
                folder = filedialog.askdirectory(title="USB stick to copy OPL onto", parent=win)
            if not folder:
                return
            try:
                dest = ps2oplupd.put_on(os.path.normpath(folder), state["elf"])
            except (ps2oplupd.OplError, OSError) as e:
                messagebox.showwarning("Update OPL", str(e), parent=win)
                return
            log(f"OPL: copied to {dest}. On the PS2, start it from the USB stick.")
            messagebox.showinfo("Update OPL", f"OPL was copied to:\n{dest}\n\n"
                                "Plug the stick into the PS2 and start OPNPS2LD.ELF from it.", parent=win)

        get_btn = ttk.Button(nav, text="Download the newest OPL", command=get, state="disabled")
        get_btn.pack(side="left")
        usb_btn = ttk.Button(nav, text="Copy OPL to a USB stick...", command=to_usb, state="disabled")
        usb_btn.pack(side="left", padx=6)
        ttk.Button(nav, text="Close", command=win.destroy).pack(side="right")
        win.controls = {"text": v_text, "state": state}
        threading.Thread(target=look, daemon=True).start()

    # ---- burn a game to a DVD ----
    def on_burn():
        sync_cfg()
        games = selected_games()
        if len(games) != 1 or not GAME_ID_RE.fullmatch(games[0]["id"]):
            messagebox.showinfo("Burn to DVD", "Select one game in the list first.")
            return
        game = games[0]
        if game.get("zso"):
            messagebox.showinfo("Burn to DVD", "This game is compressed. Use Game tools > "
                                "'Decompress back to ISO...' first, then burn it.")
            return
        try:
            reason = ps2burn.why_not(game["path"])
            patched = ps2burn.is_patched(game["path"]) if not reason else False
        except (ps2burn.BurnError, OSError) as e:
            reason, patched = str(e), False
        if reason and not patched:
            messagebox.showinfo("Burn to DVD", f"'{game['title']}' cannot be made into a disc:\n\n{reason}")
            return
        folder = os.path.join(APP_DIR, "burn")
        disc_file = os.path.join(folder, f"{game['id']}.{game['title']}.disc.iso")
        win = tk.Toplevel(root)
        win.title("Burn to DVD - " + game["title"])
        win.transient(root)
        win.geometry("720x560")
        ttk.Label(win, text="Burn '" + game["title"] + "' to a DVD", style="Title.TLabel",
                  wraplength=680, justify="left").pack(anchor="w", padx=16, pady=(14, 4))
        ttk.Label(win, justify="left", wraplength=680, text=(
            "A PS2 will not start a burned disc by itself. The disc is started with a small PS2 app "
            "called ESR, from your Free McBoot menu.\n\n"
            f"You need: {ps2burn.disc_needed(game['path'])} - use DVD-R, not DVD+R or RW - "
            "and a DVD burner on this PC.\n\n"
            "1.  Make the disc file (a changed COPY of the game; your game is not touched).\n"
            "2.  Burn it. Windows' own burner opens: tick 'Verify disc after burning', then Burn.\n"
            "3.  Once only: put ESR on the PS2 (button below adds it to your Apps list).\n"
            "4.  On the PS2: put the disc in FIRST, then start ESR.")).pack(anchor="w", padx=16)
        v_state = tk.StringVar()
        ttk.Label(win, textvariable=v_state, wraplength=680, justify="left",
                  font=("Segoe UI", 9, "bold")).pack(anchor="w", padx=16, pady=(12, 4))
        v_drive = tk.StringVar()
        drive_row = ttk.Frame(win, padding=(16, 2))
        drive_row.pack(fill="x")
        ttk.Label(drive_row, text="DVD burner:").pack(side="left")
        drive_box = ttk.Combobox(drive_row, textvariable=v_drive, state="readonly", width=44)
        drive_box.pack(side="left", padx=6)
        nav = ttk.Frame(win, padding=12)
        nav.pack(side="bottom", fill="x")
        row2 = ttk.Frame(win, padding=(12, 0))
        row2.pack(side="bottom", fill="x")
        found = {"drives": []}
        alive = lambda: bool(win.winfo_exists())

        def paint():
            if not alive():
                return
            have = os.path.exists(disc_file)
            try:
                found["drives"] = [d for d in ps2burn.burners() if d.get("can_write_dvd")]
            except (ps2burn.BurnError, OSError):
                found["drives"] = []
            names = [f"{d['letter']}:  {d['name']}" for d in found["drives"]]
            drive_box.configure(values=names)
            if names and v_drive.get() not in names:
                v_drive.set(names[0])
            if not names:
                v_drive.set("")
            lines = ["Disc file: " + ("ready (" + fmt_size(os.path.getsize(disc_file)) + ")" if have
                                      else "not made yet")]
            lines.append("DVD burner: " + (names[0] if names else
                                           "none found on this PC - plug in a USB DVD burner, then click 'Look again'"))
            v_state.set("\n".join(lines))
            make_btn.configure(state="disabled" if have else "normal")
            burn_btn.configure(state="normal" if have and names else "disabled")
            del_btn.configure(state="normal" if have else "disabled")

        def make():
            try:
                os.makedirs(folder, exist_ok=True)
                if shutil.disk_usage(folder).free < game["size"] + (256 << 20):
                    messagebox.showwarning("Burn to DVD", "Not enough free space on this PC for the disc "
                                           f"file ({fmt_size(game['size'])} needed).", parent=win)
                    return
            except OSError as e:
                messagebox.showwarning("Burn to DVD", str(e), parent=win)
                return

            def job():
                stamp(f"burn: making the disc file for {game['title']}...")
                try:
                    ps2burn.patch_copy(game["path"], disc_file,
                                       lambda pct: events.put(("progress", pct)), cancel)
                    stamp("burn: disc file ready - " + disc_file)
                except ps2burn.BurnError as e:
                    stamp(f"burn: {e}")
                    if str(e) != "cancelled":
                        events.put(("alert", ("Burn to DVD", str(e))))
                finally:
                    events.put(("call", paint))
            if run_bg(job, "Make disc file"):
                make_btn.configure(state="disabled")
                v_state.set("Making the disc file... (the bar at the bottom of the main window shows progress)")

        def burn():
            if not found["drives"]:
                return
            names = [f"{d['letter']}:  {d['name']}" for d in found["drives"]]
            drive = found["drives"][names.index(v_drive.get()) if v_drive.get() in names else 0]
            try:
                ps2burn.burn(disc_file, drive["letter"])
            except (ps2burn.BurnError, OSError) as e:
                messagebox.showwarning("Burn to DVD", str(e), parent=win)
                return
            log(f"burn: Windows' disc burner opened for {game['title']} on drive {drive['letter']}:. "
                "Tick 'Verify disc after burning', then click Burn.")

        def delete():
            try:
                os.remove(disc_file)
                if not os.listdir(folder):
                    os.rmdir(folder)
            except OSError as e:
                messagebox.showwarning("Burn to DVD", str(e), parent=win)
            paint()

        def get_esr():
            def job():
                try:
                    if os.path.isdir(os.path.join(cfg["library"], "APPS", "ESR")):
                        events.put(("info", ("Burn to DVD", "ESR is already in your Apps list.")))
                        return
                    elf = ps2burn.get_esr(os.path.join(APP_DIR, "burn", "esr"), None, cancel)
                    ps2more.add_app(cfg["library"], elf, "ESR")
                    stamp("burn: ESR is now in your Apps list. On the PS2: OPL > Apps > ESR (put the disc in first). "
                          "For a PS2 without the network, use 'Send apps and themes to PS2 HDD...'.")
                    events.put(("info", ("Burn to DVD", "ESR was added to your Apps list (Apps and themes tab).\n\n"
                                         "On the PS2: put the burned disc in, then OPL > Apps > ESR.")))
                except (ps2burn.BurnError, ps2more.MoreError, OSError) as e:
                    stamp(f"burn: ESR was not added - {e}")
                    events.put(("alert", ("Burn to DVD", f"ESR was not added: {e}")))
                events.put(("call", redraw_extras))
            run_bg(job, "Get ESR")

        make_btn = ttk.Button(nav, text="1. Make the disc file", command=make, style="Accent.TButton")
        make_btn.pack(side="left")
        burn_btn = ttk.Button(nav, text="2. Burn it...", command=burn)
        burn_btn.pack(side="left", padx=6)
        ttk.Button(nav, text="Close", command=win.destroy).pack(side="right")
        ttk.Button(row2, text="3. Put ESR in my Apps list", command=get_esr).pack(side="left")
        ttk.Button(row2, text="Look again", command=paint).pack(side="left", padx=6)
        del_btn = ttk.Button(row2, text="Delete the disc file", command=delete)
        del_btn.pack(side="left")
        win.controls = {"state": v_state, "paint": paint, "file": disc_file}
        paint()

    # ---- fixes for a game that will not start ----
    def on_fixes():
        games = selected_games()
        if len(games) != 1 or not GAME_ID_RE.fullmatch(games[0]["id"]):
            messagebox.showinfo("Game won't start", "Select one game in the list first.")
            return
        game = games[0]
        gid = game["id"]
        win = tk.Toplevel(root)
        win.title("Game problems - " + game["title"])
        win.transient(root)
        win.geometry("760x600")
        ttk.Label(win, text=game["title"], style="Title.TLabel").pack(anchor="w", padx=16, pady=(14, 0))
        v_note = tk.StringVar(value="Looking this game up in the OPL compatibility lists...")
        ttk.Label(win, textvariable=v_note, style="Muted.TLabel").pack(anchor="w", padx=16, pady=(0, 6))
        nav = ttk.Frame(win, padding=12)
        nav.pack(side="bottom", fill="x")
        box = ps2look.flat(tk.Text(win, wrap="word", font=("Segoe UI", 10), state="disabled", padx=10, pady=8))
        box.pack(fill="both", expand=True, padx=16)
        box.tag_configure("head", font=("Segoe UI", 10, "bold"))
        state = {"modes": []}
        alive = lambda: bool(win.winfo_exists())

        def show(result, error):
            if not alive():
                return
            box.configure(state="normal")
            box.delete("1.0", "end")
            box.insert("end", "What other people found\n", "head")
            if error:
                box.insert("end", error + "\n")
            else:
                box.insert("end", ps2compat.describe(result).strip() + "\n")
                state["modes"] = sorted(result.get("modes") or [])
            now = sorted(ps2extras.game_settings(cfg["library"], gid)["modes"])
            box.insert("end", "\nThis game's settings now\n", "head")
            box.insert("end", ("Modes switched on: " + ", ".join(f"Mode {m}" for m in now)) if now
                       else "No modes are switched on.")
            box.insert("end", "\n\nIf videos or sound stutter over the network\n", "head")
            box.insert("end", "The network is the slow part, and the modes above rarely cure it. What helps, "
                       "best first:\n1. Play it from the PS2's own hard drive (button below).\n"
                       + ("2. This game is compressed (.zso), which makes it worse: use Game tools > "
                          "'Decompress back to ISO...'.\n" if game.get("zso") else
                          "2. Keep the game uncompressed (it is).\n")
                       + "3. Plug the PS2 and this PC into the same router or switch with cables; avoid "
                       "Wi-Fi and powerline adaptors on this PC.\n")
            box.insert("end", "\n\nGeneral things to try if it will not start, in this order\n", "head")
            for n, (title, text, modes) in enumerate(ps2compat.suggestions(), 1):
                box.insert("end", f"{n}. {title}: ", "head")
                box.insert("end", text + "\n")
            box.configure(state="disabled")
            new = [m for m in state["modes"] if m not in now]
            if new:
                v_note.set("A fix is suggested: " + ", ".join(f"Mode {m}" for m in state["modes"]) + ".")
                apply_btn.configure(state="normal")
            elif state["modes"]:
                v_note.set("The suggested modes are already switched on for this game.")
            else:
                v_note.set("No special setting is known for this game - see the general tips below.")

        def work():
            result, error = None, ""
            try:
                result = ps2compat.lookup(gid, game["title"])
            except ps2compat.CompatError as e:
                error = str(e)
            except Exception as e:                      # surface, never swallow
                error = f"The lookup failed: {e!r}"
            events.put(("call", lambda: show(result, error)))

        def apply():
            current = ps2extras.game_settings(cfg["library"], gid)
            ps2extras.save_game_settings(cfg["library"], gid, current["modes"] | set(state["modes"]),
                                         current["aspect"])
            apply_btn.configure(state="disabled")
            v_note.set("Saved. Start the game again from OPL's ETH Games list.")
            log(f"{game['title']}: switched on " + ", ".join(f"Mode {m}" for m in state["modes"])
                + " (suggested by the OPL compatibility list)."
                + ("" if hdd_ids is None or gid not in hdd_ids else
                   " For the copy on the PS2 hard drive, also click 'Send artwork, settings and cheats to PS2 HDD...'."))

        def settings():
            win.destroy()
            open_settings(game, network=True)

        apply_btn = ttk.Button(nav, text="Switch on the suggested modes", command=apply,
                               style="Accent.TButton", state="disabled")
        apply_btn.pack(side="left")
        ttk.Button(nav, text="Open this game's settings...", command=settings).pack(side="left", padx=6)

        def to_hdd():
            win.destroy()
            tree.selection_set(game["path"]) if tree.exists(game["path"]) else None
            on_send_hdd()
        ttk.Button(nav, text="Send it to the PS2 hard drive...", command=to_hdd).pack(side="left")
        ttk.Button(nav, text="Close", command=win.destroy).pack(side="right")
        win.controls = {"note": v_note, "apply": apply, "state": state}
        threading.Thread(target=work, daemon=True).start()

    def on_cheats():
        games = selected_games()
        if len(games) != 1:
            messagebox.showinfo("Cheats", "Select one game in the list first.")
            return
        open_cheats(games[0])

    # ---- first-time setup guide ----
    def on_guide():
        sync_cfg()
        win = tk.Toplevel(root)
        win.title("Setup guide")
        win.transient(root)
        win.geometry("700x500")
        head_var, step_var = tk.StringVar(), tk.StringVar()
        top_row = ttk.Frame(win, padding=(16, 14, 16, 0))
        top_row.pack(fill="x")
        ttk.Label(top_row, textvariable=head_var, style="Title.TLabel").pack(side="left")
        ttk.Label(top_row, textvariable=step_var, style="Muted.TLabel").pack(side="right")
        nav = ttk.Frame(win, padding=14)
        nav.pack(side="bottom", fill="x")
        holder = ttk.Frame(win, padding=(16, 8))
        holder.pack(fill="both", expand=True)
        pages = []

        def page(title):
            frame = ttk.Frame(holder)
            pages.append((title, frame))
            return frame

        def words(frame, text):
            ttk.Label(frame, text=text, wraplength=650, justify="left").pack(anchor="w", pady=(0, 10))

        p = page("1. Where your games are kept")
        words(p, "This folder on the PC holds your PS2 games. The program makes the sub-folders "
                 "OPL expects (DVD, CD, ART and so on) by itself.")
        line = ttk.Frame(p)
        line.pack(fill="x", pady=(0, 10))
        ttk.Entry(line, textvariable=v_lib).pack(side="left", fill="x", expand=True)
        ttk.Button(line, text="Browse...", command=on_browse).pack(side="left", padx=(6, 0))
        words(p, "To add games later: click 'Add ISO files...', or drag game files onto the main window, "
                 "or simply put downloads (.iso, .zip, .7z) into this folder. "
                 "The program names them properly and fetches their covers.")

        p = page("2. Let the PS2 reach this PC")
        words(p, "The PS2 needs to be on the same home network as this PC, with a network cable. "
                 "Type the PS2's address here (OPL shows it under Settings > Network Settings).")
        line = ttk.Frame(p)
        line.pack(fill="x", pady=(0, 10))
        ttk.Label(line, text="PS2 address:").pack(side="left")
        ttk.Entry(line, textvariable=v_ip, width=16).pack(side="left", padx=6)
        words(p, "Windows blocks incoming connections until you allow them. This button adds one "
                 "firewall rule that lets only your PS2 in, on one port. Windows asks for permission.")
        ttk.Button(p, text="Allow PS2 through firewall...", command=on_setup).pack(anchor="w", pady=(0, 10))
        ttk.Label(p, textvariable=v_server, style="State.TLabel").pack(anchor="w")

        p = page("3. Type these settings into OPL")
        words(p, "On the PS2, start OPL and open Settings > Network Settings. Enter these values in the "
                 "PC section, exactly as shown:")
        box = ps2look.flat(tk.Text(p, height=10, width=70, font=("Consolas", 10)))
        box.insert("1.0", opl_settings_text(cfg))
        box.configure(state="disabled")
        box.pack(anchor="w", pady=(0, 10))
        words(p, "Also, under Settings, set 'ETH device start mode' to Auto. Then choose 'Save Changes' "
                 "so OPL remembers it all.")

        p = page("4. Test it")
        words(p, "On the PS2, go to OPL's game list and press left or right until the title says "
                 "'ETH Games'. Within a few seconds the line below should turn green and your games "
                 "should be listed on the TV.")
        ttk.Label(p, textvariable=v_ps2, style="State.TLabel").pack(anchor="w", pady=(4, 14))
        words(p, "If it stays grey: check the PS2 address on step 2, click the firewall button there, "
                 "and make sure the port, user and password in OPL match step 3. The 'Check' button "
                 "at the bottom of the main window lists what is and is not working.")
        words(p, "You can open this guide again any time with the 'Setup guide' button at the top "
                 "of the main window.")

        at = {"i": 0}

        def show(i):
            sync_cfg()
            at["i"] = i
            for _title, frame in pages:
                frame.pack_forget()
            title, frame = pages[i]
            frame.pack(fill="both", expand=True)
            head_var.set(title)
            step_var.set(f"step {i + 1} of {len(pages)}")
            back.state(["!disabled"] if i else ["disabled"])
            nxt.configure(text="Next" if i < len(pages) - 1 else "Finish")
            if i == 2:
                box.configure(state="normal")
                box.delete("1.0", "end")
                box.insert("1.0", opl_settings_text(cfg))
                box.configure(state="disabled")

        def close():
            cfg["guide_seen"] = True
            sync_cfg()
            win.destroy()

        back = ttk.Button(nav, text="Back", command=lambda: show(at["i"] - 1))
        back.pack(side="left")
        nxt = ttk.Button(nav, text="Next", style="Accent.TButton",
                         command=lambda: show(at["i"] + 1) if at["i"] < len(pages) - 1 else close())
        nxt.pack(side="right")
        ttk.Button(nav, text="Close", command=close).pack(side="right", padx=6)
        win.protocol("WM_DELETE_WINDOW", close)
        win.controls = {"show": show, "pages": pages}
        show(0)

    def start_server():
        sync_cfg()
        old, new = server["key"], server_key()
        if old and new[2:] != old[2:]:
            log("Login changed. Enter the same User and Password in OPL's Network Settings."
                if cfg["password"] else
                "Password is blank: the login check is OFF and any user name is accepted.")
        if old and new[1] != old[1]:
            log(f"Port changed to {cfg['port']}. Click 'Allow PS2 through firewall...' to update "
                "the firewall rule, and set the same port in OPL's Network Settings.")
        if server["obj"]:
            server["obj"].stop()
        server["obj"] = None
        server["key"] = new
        try:
            server["obj"] = make_server(cfg, server_event)
            server["obj"].start()
            v_server.set(f"Game server: RUNNING on port {cfg['port']}")
        except OSError as e:
            server["obj"] = None
            v_server.set("Game server: NOT running")
            if not os.path.isdir(cfg["library"]):
                log(f"The games folder {cfg['library']} cannot be found, so the game server is not "
                    "running. Is its drive or NAS switched on? Fix it (or Browse... to another folder), "
                    "then click 'Restart server'.")
            else:
                log(f"Could not start the game server on port {cfg['port']}: {e}\n"
                    "Is another copy of this program already open?")
        if old and new != old:
            redraw()

    # ---- layout ----
    pad = {"padx": 10, "pady": 4}

    def paint_tags():
        tree.tag_configure("badcopy", foreground=ps2look.now["warn"])
        try:
            tree_hdd.tag_configure("broken", foreground=ps2look.now["bad"])
        except NameError:                               # called before that table exists
            pass
        tree.tag_configure("noeng", foreground=ps2look.now["bad"])

    def on_dark():
        cfg["dark"] = v_dark.get()
        save_config(cfg)
        ps2look.apply(root, v_dark.get())
        paint_tags()

    head = ttk.Frame(root)
    head.pack(fill="x", padx=10, pady=(6, 0))
    ttk.Label(head, text="PS2 Games Network Loader", style="Title.TLabel").pack(side="left")
    gauges = ttk.Frame(head)
    gauges.pack(side="left", padx=28)
    ttk.Label(gauges, textvariable=v_pc_space, style="Muted.TLabel").grid(row=0, column=0, sticky="w")
    pc_bar = ttk.Progressbar(gauges, maximum=100, length=90, style="Gauge.Horizontal.TProgressbar")
    pc_bar.grid(row=0, column=1, padx=(8, 0))
    ttk.Label(gauges, textvariable=v_ps2_space, style="Muted.TLabel").grid(row=1, column=0, sticky="w")
    ps2_bar = ttk.Progressbar(gauges, maximum=100, length=90, style="Gauge.Horizontal.TProgressbar")
    ps2_bar.grid(row=1, column=1, padx=(8, 0))
    ttk.Checkbutton(head, text="Dark mode", variable=v_dark, command=on_dark).pack(side="right")
    ttk.Button(head, text="Setup guide", command=on_guide).pack(side="right", padx=(0, 12))
    ttk.Button(head, text="What's wrong?", command=on_whats_wrong).pack(side="right", padx=(0, 6))
    ps2_label = ttk.Label(head, textvariable=v_ps2, style="State.TLabel")
    ps2_label.pack(side="right", padx=16)

    # the four status lights: always visible, click one to see what to do about it
    strip = ttk.Frame(root)
    strip.pack(fill="x", padx=10)
    for key in LIGHT_ORDER:
        dot = tk.Canvas(strip, width=18, height=18, highlightthickness=0, cursor="hand2")
        dot.create_oval(2, 2, 16, 16, width=0, tags="dot")
        dot.pack(side="left")
        label = ttk.Label(strip, text="", cursor="hand2", font=("Segoe UI Semibold", 10))
        label.pack(side="left", padx=(5, 24))
        for w in (dot, label):
            w.bind("<Button-1>", lambda _e, k=key: on_whats_wrong(k))
        lamp["widgets"][key] = (dot, label)

    top = ttk.Frame(root)
    top.pack(fill="x", **pad)
    ttk.Label(top, text="Games folder:").pack(side="left")
    ttk.Entry(top, textvariable=v_lib).pack(side="left", fill="x", expand=True, padx=4)
    ttk.Button(top, text="Browse...", command=on_browse).pack(side="left")
    ttk.Button(top, text="NAS...", command=on_nas).pack(side="left", padx=(4, 0))
    ttk.Label(top, text="  PS2 IP:").pack(side="left")
    ttk.Entry(top, textvariable=v_ip, width=15).pack(side="left", padx=4)
    ttk.Button(top, text="Find", width=5, command=on_find_ps2).pack(side="left")
    ttk.Label(top, text=" Port:").pack(side="left")
    port_entry = ttk.Entry(top, textvariable=v_port, width=6)
    port_entry.pack(side="left", padx=4)
    port_entry.bind("<Return>", lambda _e: start_server())

    login = ttk.Frame(root)
    login.pack(fill="x", **pad)
    ttk.Label(login, text="PS2 login -  User:").pack(side="left")
    user_entry = ttk.Entry(login, textvariable=v_user, width=16)
    user_entry.pack(side="left", padx=4)
    ttk.Label(login, text="Password:").pack(side="left")
    pass_entry = ttk.Entry(login, textvariable=v_pass, width=16)
    pass_entry.pack(side="left", padx=4)
    for entry in (user_entry, pass_entry):
        entry.bind("<Return>", lambda _e: start_server())
    ttk.Button(login, text="Apply", command=lambda: start_server()).pack(side="left")
    ttk.Label(login, text="(must match OPL; blank password = no login check)", style="Muted.TLabel").pack(side="left", padx=6)

    btns = ttk.Frame(root)
    btns.pack(fill="x", **pad)
    ttk.Button(btns, text="Add ISO files...", command=on_add_files, style="Accent.TButton").pack(side="left")
    ttk.Button(btns, text="Add folder...", command=on_add_folder).pack(side="left", padx=4)
    ttk.Button(btns, text="Rename", command=on_rename).pack(side="left")
    ttk.Button(btns, text="Fix all names", command=on_fix_names).pack(side="left", padx=4)
    ttk.Button(btns, text="Remove", command=on_remove).pack(side="left")
    ttk.Button(btns, text="Refresh", command=on_refresh).pack(side="left", padx=4)
    ttk.Button(btns, text="Get cover art", command=on_get_art).pack(side="left")
    tools = ttk.Menubutton(btns, text="Game tools")
    tools_menu = tk.Menu(tools, tearoff=False)
    tools_menu.add_command(label="Game settings (compatibility, cheats, saves)...", command=on_game_settings)
    tools_menu.add_command(label="Cheats for this game...", command=on_cheats)
    tools_menu.add_command(label="Problems with this game (won't start, stutters)...", command=on_fixes)
    tools_menu.add_command(label="Notes for this game...", command=on_notes)
    tools_menu.add_command(label="Get widescreen patches...", command=on_widescreen)
    tools_menu.add_command(label="Get more artwork (backgrounds, screenshots, discs)", command=on_more_art)
    tools_menu.add_separator()
    tools_menu.add_command(label="Check game copies (good or damaged)...", command=on_check_copies)
    tools_menu.add_command(label="Find duplicate games...", command=on_duplicates)
    tools_menu.add_separator()
    tools_menu.add_command(label="Try this game on this PC (PCSX2 emulator)", command=on_try)
    tools_menu.add_command(label="PC emulator: download or install PCSX2...", command=on_emulator)
    tools_menu.add_command(label="Copy a game disc from this PC's DVD drive...", command=on_rip)
    tools_menu.add_command(label="Burn this game to a DVD...", command=on_burn)
    tools_menu.add_command(label="Put games on a USB drive...", command=on_usb)
    tools_menu.add_separator()
    tools_menu.add_command(label="Compress to save disk space (ZSO)...", command=lambda: on_convert(True))
    tools_menu.add_command(label="Decompress back to ISO...", command=lambda: on_convert(False))
    tools_menu.add_separator()
    tools_menu.add_command(label="Virtual memory card safety copies...", command=on_card_copies)
    tools_menu.add_command(label="Update OPL (the PS2 program)...", command=on_opl_update)
    tools_menu.add_command(label="Back up everything to another drive...", command=on_backup)
    tools_menu.add_command(label="Save a printable game list...", command=on_game_list)
    tools_menu.add_command(label="Network speed test (stutter, skipping videos, slow sends)...",
                           command=on_net_test)
    tools["menu"] = tools_menu
    tools.pack(side="left", padx=4)
    ttk.Button(btns, text="Cancel", command=cancel.set).pack(side="left")
    ttk.Label(btns, text="  Add by:").pack(side="left")
    ttk.Combobox(btns, textvariable=v_mode, values=("auto", "copy", "link"), width=6,
                 state="readonly").pack(side="left")

    hdd = ttk.Frame(root)
    hdd.pack(fill="x", **pad)
    ttk.Label(hdd, text="PS2 internal hard drive:").pack(side="left")
    ttk.Button(hdd, text="Send selected to PS2 HDD...", command=on_send_hdd, style="Accent.TButton").pack(side="left", padx=4)
    ttk.Checkbutton(hdd, text="Check each game after sending", variable=v_verify,
                    command=sync_cfg).pack(side="left", padx=4)
    ttk.Checkbutton(hdd, text="Skip blank filler", variable=v_skip, command=sync_cfg).pack(side="left", padx=4)
    ttk.Checkbutton(hdd, text="Cover follows each game", variable=v_autoart, command=sync_cfg).pack(side="left", padx=4)
    ttk.Label(hdd, text="  The drive is:").pack(side="left")
    hdd_mode = ttk.Combobox(hdd, textvariable=v_hddmode, values=(NET_CHOICE, PC_CHOICE), width=36,
                            state="readonly")
    hdd_mode.pack(side="left", padx=4)
    hdd_mode.bind("<<ComboboxSelected>>", on_hdd_mode)

    middle = ttk.Frame(root)
    middle.pack(fill="both", expand=True, **pad)
    side = ttk.LabelFrame(middle, text="Game details")
    side.pack(side="right", fill="y", padx=(6, 0))
    cover_label = ttk.Label(side, text="(select a game)", anchor="center")
    cover_label.pack(padx=8, pady=(6, 4))
    info_box = ps2look.flat(tk.Text(side, width=34, height=6, wrap="word", font=("Segoe UI", 9),
                                    state="disabled"))
    info_box.tag_configure("head", font=("Segoe UI", 10, "bold"))
    info_scroll = ttk.Scrollbar(side, orient="vertical", command=info_box.yview)
    info_box.configure(yscrollcommand=info_scroll.set)
    info_scroll.pack(side="right", fill="y", pady=(0, 6))
    info_box.pack(fill="both", expand=True, padx=(8, 0), pady=(0, 6))
    tabs = ttk.Notebook(middle)
    tabs.pack(side="left", fill="both", expand=True)

    ttk.Style().configure("Cover.Treeview", rowheight=44)

    def make_table(parent, columns, select, pictures=False):
        frame = ttk.Frame(parent)
        table = ttk.Treeview(frame, columns=[c[0] for c in columns], selectmode=select, height=4,
                             show="tree headings" if pictures else "headings")
        if pictures:
            table.heading("#0", text="")
            table.column("#0", width=44, minwidth=44, stretch=False, anchor="center")

        def sort_by(col, reverse=False):
            def key(item):
                v = table.set(item, col)
                if col == "size":                      # "1.15 GB" / "700 MB"
                    num, unit = v.split()
                    return float(num) * (1024 if unit == "GB" else 1)
                return v.lower()
            for pos, item in enumerate(sorted(table.get_children(), key=key, reverse=reverse)):
                table.move(item, "", pos)
            table.heading(col, command=lambda: sort_by(col, not reverse))

        for c, text, w, anchor in columns:
            table.heading(c, text=text, command=lambda c=c: sort_by(c))
            table.column(c, width=w, anchor=anchor, stretch=(c == "title"))
        scroll = ttk.Scrollbar(frame, orient="vertical", command=table.yview)
        table.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        table.pack(side="left", fill="both", expand=True)
        return frame, table

    tab_pc = ttk.Frame(tabs)
    tabs.add(tab_pc, text="  Games on this PC (network play)  ")
    find = ttk.Frame(tab_pc)
    find.pack(fill="x", padx=4, pady=4)
    ttk.Label(find, text="Search:").pack(side="left")
    find_entry = ttk.Entry(find, textvariable=v_filter, width=30)
    find_entry.pack(side="left", padx=4)
    ttk.Button(find, text="Clear", width=6, command=lambda: v_filter.set("")).pack(side="left")
    ttk.Button(find, text="\u2605 Favourite", command=on_favourite).pack(side="left", padx=(12, 4))
    ttk.Checkbutton(find, text="Favourites only", variable=v_favs, command=redraw).pack(side="left")
    ttk.Label(find, textvariable=v_found, style="Muted.TLabel").pack(side="left", padx=8)
    ttk.Checkbutton(find, text="Show covers", variable=v_covers,
                    command=lambda: (sync_cfg(), apply_cover_mode(), redraw())).pack(side="right")
    frame_pc, tree = make_table(tab_pc, (("fav", "\u2605", 30, "center"),
                                         ("title", "Title", 225, "w"), ("id", "Game ID", 95, "w"),
                                         ("media", "Media", 60, "center"), ("size", "Size", 70, "e"),
                                         ("region", "Region", 60, "w"), ("lang", "Language", 140, "w"),
                                         ("copy", "Copy", 85, "w"), ("played", "Played", 85, "w"),
                                         ("hdd", "On PS2 HDD", 95, "center")), "extended", pictures=True)
    frame_pc.pack(fill="both", expand=True)
    paint_tags()
    tree.bind("<<TreeviewSelect>>", on_pick_pc)

    # ---- right-click menu on the games list ----
    def show_in_folder():
        games = selected_games()
        if games:
            try:
                subprocess.Popen(["explorer", "/select,", os.path.normpath(games[0]["path"])])
            except OSError as e:
                log(f"could not open the folder: {e}")

    def copy_words(what):
        games = selected_games()
        if games:
            root.clipboard_clear()
            root.clipboard_append("\n".join(g[what] for g in games))
            log(f"copied to the clipboard: {', '.join(g[what] for g in games)}")

    pc_menu = tk.Menu(tree, tearoff=False)
    pc_menu.add_command(label="Send to PS2 hard drive...", command=on_send_hdd)
    pc_menu.add_command(label="\u2605 Favourite on / off", command=on_favourite)
    pc_menu.add_separator()
    pc_menu.add_command(label="Rename...", command=on_rename)
    pc_menu.add_command(label="Delete from this PC...", command=on_remove)
    pc_menu.add_separator()
    pc_menu.add_command(label="Game settings...", command=on_game_settings)
    pc_menu.add_command(label="Cheats...", command=on_cheats)
    pc_menu.add_command(label="Notes...", command=on_notes)
    pc_menu.add_command(label="Problems with this game...", command=on_fixes)
    pc_menu.add_separator()
    pc_menu.add_command(label="Get cover art", command=on_get_art)
    pc_menu.add_command(label="Check the copy (good or damaged)...", command=on_check_copies)
    pc_menu.add_command(label="Try on this PC (PCSX2 emulator)", command=on_try)
    pc_menu.add_separator()
    pc_menu.add_command(label="Show the file in its folder", command=show_in_folder)
    pc_menu.add_command(label="Copy name", command=lambda: copy_words("title"))
    pc_menu.add_command(label="Copy game ID", command=lambda: copy_words("id"))
    PC_ONE_ONLY = ("Rename...", "Game settings...", "Cheats...", "Notes...", "Problems with this game...",
                   "Try on this PC (PCSX2 emulator)", "Show the file in its folder")

    def on_pc_menu(event):
        row = tree.identify_row(event.y)
        if not row:
            return
        if row not in tree.selection():                 # right-click on another game picks it
            tree.selection_set(row)
            tree.focus(row)
        many = len(tree.selection()) > 1
        for label in PC_ONE_ONLY:                       # these work on one game at a time
            pc_menu.entryconfigure(label, state="disabled" if many else "normal")
        try:
            pc_menu.tk_popup(event.x_root, event.y_root)
        finally:
            pc_menu.grab_release()
    tree.bind("<Button-3>", on_pc_menu)
    v_filter.trace_add("write", lambda *_a: redraw())

    tab_hdd = ttk.Frame(tabs)
    tabs.add(tab_hdd, text="  Games on the PS2 hard drive  ")
    hdd_top = ttk.Frame(tab_hdd)
    hdd_top.pack(fill="x", padx=4, pady=4)
    ttk.Button(hdd_top, text="Read PS2 hard drive", command=on_list_hdd, style="Accent.TButton").pack(side="left")
    ttk.Button(hdd_top, text="Rename...", command=on_hdd_rename).pack(side="left", padx=4)
    ttk.Button(hdd_top, text="Delete...", command=on_hdd_delete).pack(side="left")
    ttk.Button(hdd_top, text="Check against PC copy", command=on_hdd_check).pack(side="left", padx=4)
    ttk.Button(hdd_top, text="Copy to this PC...", command=on_hdd_copy).pack(side="left")
    ttk.Button(hdd_top, text="Check the PS2 drive", command=on_drive_check).pack(side="left", padx=4)
    hdd_more = ttk.Frame(tab_hdd)
    hdd_more.pack(fill="x", padx=4, pady=(0, 4))
    ttk.Button(hdd_more, text="Game settings...", command=on_hdd_settings).pack(side="left")
    ttk.Button(hdd_more, text="Send artwork, settings and cheats to PS2 HDD...",
               command=on_hdd_covers).pack(side="left", padx=4)
    ttk.Button(hdd_more, text="Check covers...", command=on_art_check).pack(side="left")
    ttk.Button(hdd_more, text="Undo last change...", command=on_hdd_undo).pack(side="left", padx=4)
    ttk.Button(hdd_more, text="Explore the PS2 drive...", command=on_explore).pack(side="left", padx=4)
    hdd_card = ttk.Frame(tab_hdd)
    hdd_card.pack(fill="x", padx=4, pady=(0, 4))
    ttk.Label(hdd_card, text="Memory card:").pack(side="left")
    ttk.Button(hdd_card, text="Back up memory card...", command=on_memcard).pack(side="left", padx=4)
    ttk.Button(hdd_card, text="Restore memory card...", command=on_mem_restore).pack(side="left")
    ttk.Button(hdd_card, text="Saves on a card (look inside, copy, move)...",
               command=on_card_saves).pack(side="left", padx=4)
    ttk.Label(tab_hdd, textvariable=v_hdd).pack(anchor="w", padx=6)
    frame_hdd, tree_hdd = make_table(tab_hdd, (("title", "Title", 400, "w"), ("id", "Game ID", 110, "w"),
                                               ("media", "Media", 60, "center"), ("size", "Size", 170, "e")),
                                     "extended")
    paint_tags()
    frame_hdd.pack(fill="both", expand=True)
    tree_hdd.bind("<<TreeviewSelect>>", on_pick_hdd)

    # ---- right-click menu on the PS2 hard drive list ----
    def hdd_picked():
        return [tree_hdd.item(r, "values") for r in tree_hdd.selection()]

    def hdd_find_pc():
        """Show the picked game(s) in the games list on the first tab."""
        ids = {v[1] for v in hdd_picked()}
        paths = [g["path"] for g in list_library(cfg["library"]) if g["id"] in ids and tree.exists(g["path"])]
        if not paths:
            messagebox.showinfo("PS2 hard drive", "That game is not in the games list on this PC "
                                                  "(or the search box on the first tab is hiding it).")
            return
        tabs.select(tab_pc)
        tree.selection_set(paths)
        tree.see(paths[0])

    def hdd_copy_words(col):
        rows = hdd_picked()
        if rows:
            root.clipboard_clear()
            root.clipboard_append("\n".join(str(v[col]) for v in rows))

    hdd_menu = tk.Menu(tree_hdd, tearoff=False)
    hdd_menu.add_command(label="Rename...", command=on_hdd_rename)
    hdd_menu.add_command(label="Delete from the PS2...", command=on_hdd_delete)
    hdd_menu.add_separator()
    hdd_menu.add_command(label="Check against PC copy", command=on_hdd_check)
    hdd_menu.add_command(label="Copy to this PC...", command=on_hdd_copy)
    hdd_menu.add_command(label="Game settings...", command=on_hdd_settings)
    hdd_menu.add_separator()
    hdd_menu.add_command(label="Send artwork, settings and cheats to PS2 HDD...", command=on_hdd_covers)
    hdd_menu.add_command(label="Check covers...", command=on_art_check)
    hdd_menu.add_command(label="Explore the PS2 drive...", command=on_explore)
    hdd_menu.add_separator()
    hdd_menu.add_command(label="Show in the games list on this PC", command=hdd_find_pc)
    hdd_menu.add_command(label="Copy name", command=lambda: hdd_copy_words(0))
    hdd_menu.add_command(label="Copy game ID", command=lambda: hdd_copy_words(1))
    hdd_menu.add_separator()
    hdd_menu.add_command(label="Read PS2 hard drive again", command=on_list_hdd)
    HDD_ONE_ONLY = ("Rename...", "Delete from the PS2...", "Check against PC copy", "Game settings...")

    def on_hdd_menu(event):
        row = tree_hdd.identify_row(event.y)
        if row and row not in tree_hdd.selection():
            tree_hdd.selection_set(row)
            tree_hdd.focus(row)
        picked = len(tree_hdd.selection())
        for label in HDD_ONE_ONLY:                      # these work on one game at a time
            hdd_menu.entryconfigure(label, state="normal" if picked == 1 else "disabled")
        for label in ("Copy to this PC...", "Show in the games list on this PC", "Copy name", "Copy game ID"):
            hdd_menu.entryconfigure(label, state="normal" if picked else "disabled")
        try:
            hdd_menu.tk_popup(event.x_root, event.y_root)
        finally:
            hdd_menu.grab_release()
    tree_hdd.bind("<Button-3>", on_hdd_menu)

    tab_ps1 = ttk.Frame(tabs)
    tabs.add(tab_ps1, text="  PS1 games  ")
    ps1_top = ttk.Frame(tab_ps1)
    ps1_top.pack(fill="x", padx=4, pady=4)
    ttk.Button(ps1_top, text="Add PS1 games (.cue / .bin)...", command=on_ps1_add, style="Accent.TButton").pack(side="left")
    ttk.Button(ps1_top, text="Remove", command=on_ps1_remove).pack(side="left", padx=4)
    ttk.Button(ps1_top, text="PS1 setup...", command=on_ps1_setup).pack(side="left")
    ttk.Label(tab_ps1, textvariable=v_ps1).pack(anchor="w", padx=6)
    frame_ps1, tree_ps1 = make_table(tab_ps1, (("title", "Title", 330, "w"), ("size", "Size", 80, "e"),
                                               ("state", "Status", 300, "w")), "extended")
    frame_ps1.pack(fill="both", expand=True)
    tree_ps1.bind("<<TreeviewSelect>>", on_pick_ps1)

    tab_x = ttk.Frame(tabs)
    tabs.add(tab_x, text="  Apps and themes  ")
    x_bottom = ttk.Frame(tab_x)
    x_bottom.pack(side="bottom", fill="x", padx=4, pady=4)
    ttk.Button(x_bottom, text="Send apps and themes to PS2 HDD...", command=on_send_extras).pack(side="left")
    ttk.Label(x_bottom, text="(not needed for network play: OPL reads them from this PC)",
              style="Muted.TLabel").pack(side="left", padx=8)
    x_apps = ttk.LabelFrame(tab_x, text="Apps  (PS2 programs, listed in OPL under Apps)")
    x_apps.pack(side="left", fill="both", expand=True, padx=(4, 2), pady=4)
    row = ttk.Frame(x_apps)
    row.pack(fill="x", padx=4, pady=4)
    ttk.Button(row, text="Add app (.elf)...", command=on_app_add).pack(side="left")
    ttk.Button(row, text="Remove", command=on_app_remove).pack(side="left", padx=4)
    frame_apps, tree_apps = make_table(x_apps, (("title", "Name", 200, "w"), ("kb", "Size", 70, "e"),
                                                ("note", "", 110, "w")), "browse")
    frame_apps.pack(fill="both", expand=True)
    x_thm = ttk.LabelFrame(tab_x, text="Themes  (looks for the OPL menu)")
    x_thm.pack(side="left", fill="both", expand=True, padx=(2, 4), pady=4)
    row = ttk.Frame(x_thm)
    row.pack(fill="x", padx=4, pady=4)
    ttk.Button(row, text="Get themes...", command=on_theme_get, style="Accent.TButton").pack(side="left")
    ttk.Button(row, text="Add from .zip...", command=lambda: on_theme_from(False)).pack(side="left", padx=4)
    ttk.Button(row, text="Add from folder...", command=lambda: on_theme_from(True)).pack(side="left")
    ttk.Button(row, text="Remove", command=on_theme_remove).pack(side="left", padx=4)
    frame_thm, tree_thm = make_table(x_thm, (("title", "Theme", 220, "w"), ("kb", "Size", 80, "e")), "browse")
    frame_thm.pack(fill="both", expand=True)
    tree_thm.bind("<<TreeviewSelect>>", on_pick_theme)

    tab_q = ttk.Frame(tabs)
    tabs.add(tab_q, text="  Send queue  ")
    q_top = ttk.Frame(tab_q)
    q_top.pack(fill="x", padx=6, pady=(6, 0))
    ttk.Label(q_top, text="When everything has been sent:").pack(side="left")
    ttk.Combobox(q_top, textvariable=v_after, values=(AFTER_NOTHING, AFTER_OFF), width=20,
                 state="readonly").pack(side="left", padx=6)
    ttk.Button(q_top, text="Hide this window while it works", command=on_hide).pack(side="left", padx=6)
    ttk.Label(q_top, text="(an icon by the clock brings it back)", style="Muted.TLabel").pack(side="left")
    ttk.Button(q_top, text="Remove selected from queue", command=on_queue_remove).pack(side="right")
    ttk.Label(tab_q, textvariable=v_queue, wraplength=860, justify="left").pack(anchor="w", padx=6, pady=6)
    frame_q, tree_q = make_table(tab_q, (("title", "Title", 400, "w"), ("size", "Size", 90, "e"),
                                         ("status", "Status", 220, "w")), "extended", pictures=True)
    frame_q.pack(fill="both", expand=True)

    # ---- right-click menu on the send queue ----
    def queue_rows():
        return [send["games"][int(r)] for r in tree_q.selection() if int(r) < len(send["games"])]

    def queue_remove_waiting():
        rows = [r for r in tree_q.get_children()
                if send["state"].get(int(r), "Waiting") in ("Waiting", WAIT_PS2)]
        if not rows:
            messagebox.showinfo("Remove from the send queue", "No games are waiting in the queue.")
            return
        if messagebox.askyesno("Remove from the send queue",
                               f"Remove all {len(rows)} game(s) that are still waiting?\n\n"
                               "The game being sent now carries on."):
            tree_q.selection_set(rows)
            on_queue_remove()

    def queue_find():
        """Show the picked game in the games list on the first tab."""
        paths = [g["path"] for g in queue_rows() if g.get("path") and tree.exists(g["path"])]
        if not paths:
            messagebox.showinfo("Send queue", "That game is not showing in the games list "
                                              "(clear the search box on the first tab and try again).")
            return
        tabs.select(tab_pc)
        tree.selection_set(paths)
        tree.see(paths[0])

    def queue_folder():
        games = [g for g in queue_rows() if g.get("path")]
        if games:
            try:
                subprocess.Popen(["explorer", "/select,", os.path.normpath(games[0]["path"])])
            except OSError as e:
                log(f"could not open the folder: {e}")

    def queue_copy():
        games = queue_rows()
        if games:
            root.clipboard_clear()
            root.clipboard_append("\n".join(g["title"] for g in games))

    def queue_cancel():
        if busy["on"] and messagebox.askyesno(
                "Cancel", f"Stop '{busy['what']}'?\n\nA game that is being sent is finished first, so that "
                          "no broken copy is left on the PS2. Games still waiting are not sent."):
            cancel.set()

    def queue_skip_check():
        more = send.get("more")
        if not (more and send["live"] and any(v == "Checking" for v in send["state"].values())):
            messagebox.showinfo("Skip the check", "No game is being checked right now.")
            return
        if messagebox.askyesno(
                "Skip the check",
                "Stop checking this game and carry on with the queue?\n\n"
                "The game is already completely sent to the PS2. Skipping only means it is not compared "
                "with the copy on this PC. You can check it later with 'Check against PC copy' on the "
                "PS2 hard drive tab."):
            more["skip_check"].set()
            log("Skipping the check of the game being checked, as you asked.")

    def queue_no_checks():
        more = send.get("more")
        if not (more and send["live"]):
            return
        if more["no_check"]:
            more["no_check"] = False
            log("The games still to come in this queue will be checked again.")
        elif messagebox.askyesno(
                "Do not check the rest",
                "Send the rest of this queue without checking each game afterwards?\n\n"
                "It roughly halves the time per game. A check that is running now carries on (use "
                "'Skip the check of this game' to stop that one). You can check any game later with "
                "'Check against PC copy' on the PS2 hard drive tab."):
            more["no_check"] = True
            log("The games still to come in this queue will not be checked.")

    q_menu = tk.Menu(tree_q, tearoff=False)
    q_menu.add_command(label="Skip the check of this game", command=queue_skip_check)
    q_menu.add_command(label="Do not check the rest of the queue...", command=queue_no_checks)
    q_menu.add_separator()
    q_menu.add_command(label="Remove from queue", command=on_queue_remove)
    q_menu.add_command(label="Remove all that are waiting...", command=queue_remove_waiting)
    q_menu.add_separator()
    q_menu.add_command(label="Show in the games list", command=queue_find)
    q_menu.add_command(label="Show the file in its folder", command=queue_folder)
    q_menu.add_command(label="Copy name", command=queue_copy)
    q_menu.add_separator()
    q_menu.add_command(label="Cancel the whole send...", command=queue_cancel)

    def on_q_menu(event):
        row = tree_q.identify_row(event.y)
        if not row:
            return
        if row not in tree_q.selection():
            tree_q.selection_set(row)
        picked = [int(r) for r in tree_q.selection()]
        sending = bool(busy["on"] and busy["what"] == "Send to PS2 HDD" and send["live"])
        waiting = sending and any(send["state"].get(i, "Waiting") in ("Waiting", WAIT_PS2) for i in picked)
        any_waiting = sending and any(send["state"].get(int(r), "Waiting") in ("Waiting", WAIT_PS2)
                                          for r in tree_q.get_children())
        has_file = any(g.get("path") for g in queue_rows())
        more = send.get("more") or {}
        checking = sending and any(v == "Checking" for v in send["state"].values())
        q_menu.entryconfigure(1, label="Check the rest of the queue again" if more.get("no_check")
                              else "Do not check the rest of the queue...",
                              state="normal" if sending and send["verify"] else "disabled")
        q_menu.entryconfigure("Skip the check of this game", state="normal" if checking else "disabled")
        for label, on in (("Remove from queue", waiting), ("Remove all that are waiting...", any_waiting),
                          ("Show in the games list", has_file), ("Show the file in its folder", has_file),
                          ("Cancel the whole send...", bool(busy["on"]))):
            q_menu.entryconfigure(label, state="normal" if on else "disabled")
        try:
            q_menu.tk_popup(event.x_root, event.y_root)
        finally:
            q_menu.grab_release()
    tree_q.bind("<Button-3>", on_q_menu)

    bar = ttk.Progressbar(root, maximum=100)
    bar.pack(fill="x", **pad)

    lower = ttk.Frame(root)
    lower.pack(fill="x", **pad)
    net = ttk.LabelFrame(lower, text="Game server / OPL settings")
    net.pack(side="left", fill="y")
    opl = ps2look.flat(tk.Text(net, height=10, width=62, font=("Consolas", 9), state="disabled"))
    opl.pack(padx=6, pady=4)
    nb = ttk.Frame(net)
    nb.pack(fill="x", padx=6, pady=4)
    ttk.Label(net, textvariable=v_server, font=("Segoe UI", 9, "bold")).pack(anchor="w", padx=6, pady=(0, 6))
    ttk.Button(nb, text="Check", command=on_check).pack(side="left")
    ttk.Button(nb, text="Restart server", command=start_server).pack(side="left", padx=4)
    ttk.Button(nb, text="Allow PS2 through firewall...", command=on_setup).pack(side="left", padx=4)
    ttk.Button(nb, text="Undo firewall setup", command=on_undo).pack(side="left")
    txt = tk.Text(lower, height=11, font=("Consolas", 9), state="disabled", wrap="word")
    txt.pack(side="left", fill="both", expand=True, padx=(6, 0))

    ttk.Label(root, textvariable=v_status, style="Status.TLabel", anchor="w").pack(fill="x")

    unhook = lambda: None
    try:
        unhook = enable_file_drop(root, on_drop)
    except Exception as e:                              # drag and drop is a convenience only
        log(f"(drag and drop is not available: {e})")

    def force_close():
        drop_held()
        hdlbridge.close_all()                           # tell the PS2 we are going, whatever is running
        plays.save()
        if tray["obj"]:
            tray["obj"].close()
        unhook()
        root.destroy()

    def ask_close_sending(now):
        """Closing while a game is being written to the PS2: 'stay', 'finish' or 'now'."""
        i, phase, pct = now
        title = send["games"][i]["title"]
        win = tk.Toplevel(root)
        win.title("A game is being sent")
        win.transient(root)
        win.resizable(False, False)
        answer = {"is": "stay"}
        doing = "sent" if phase == "send" else "checked"
        ttk.Label(win, text=f"'{title}' is {pct}% {doing}.", style="Title.TLabel").pack(
            anchor="w", padx=20, pady=(18, 6))
        ttk.Label(win, wraplength=520, justify="left", text=(
            "Closing now throws away what has been sent so far: the game will not play and has to be "
            "sent again from the start. (The program will remember and offer to do that next time.)"
            if phase == "send" else
            "The game is on the PS2; closing now only skips the rest of the check.")).pack(
            anchor="w", padx=20, pady=(0, 14))
        row = ttk.Frame(win, padding=(20, 0, 20, 18))
        row.pack(fill="x")

        def pick(what):
            answer["is"] = what
            win.destroy()
        ttk.Button(row, text="Keep sending", command=lambda: pick("stay"), style="Accent.TButton").pack(side="left")
        ttk.Button(row, text="Finish this game, then close", command=lambda: pick("finish")).pack(
            side="left", padx=8)
        ttk.Button(row, text="Close now", command=lambda: pick("now")).pack(side="right")
        win.controls = {"pick": pick}
        win.grab_set()
        root.wait_window(win)
        return answer["is"]

    def on_close():
        if closing["after"]:
            closing["after"] = False                    # asked again: stop waiting, ask properly
        now = send["now"]                               # the sending thread may clear it at any moment
        if busy["on"] and busy["what"] == "Send to PS2 HDD" and now:
            choice = ask_close_sending(now)
            if choice == "stay":
                return
            if choice == "finish":
                stop_after.set()
                closing["after"] = True
                v_queue.set("Finishing this game, then the program closes by itself...")
                log("The program will close by itself when the game being sent is finished. "
                    "The rest of the queue is not sent.")
                return
            force_close()
            return
        if busy["on"] and not messagebox.askyesno(
                "Job in progress",
                f"'{busy['what']}' is still running. Closing now can leave "
                "a half-written game on the PS2's hard drive.\n\nClose anyway?"):
            return
        if hdlbridge.kept_open() and not busy["on"]:
            # closing gives up the connection, and the PS2's server only has five per start
            used = hdlbridge.slots_used()
            choice = messagebox.askyesnocancel(
                "Keep the PS2 connection?",
                f"The program has a connection open to the PS2's hard drive ({used} of {hdlbridge.SLOTS} used "
                "since the PS2's NBD server was started). Closing gives it up, and the next time you open "
                "the program it needs a new one"
                + (" - and there are none left, so you would have to stop and start the NBD server on the "
                   "PS2 first" if used >= hdlbridge.SLOTS else "") + ".\n\n"
                "Keep the program running, hidden by the clock, so the connection is kept?\n\n"
                "Yes = hide it (click the icon by the clock to bring it back)\n"
                "No = close the program\n"
                "Cancel = stay here")
            if choice is None:
                return
            if choice:
                on_hide()
                return
        srv = server["obj"]
        if srv and srv.active and not messagebox.askyesno(
                "PS2 is connected",
                "A PS2 is connected right now. Closing this window stops the game server "
                "and any game being played will freeze.\n\nClose anyway?"):
            return
        force_close()

    grip = ttk.Sizegrip(root)                          # drag handle: resize from the corner
    grip.place(relx=1.0, rely=1.0, anchor="se")
    grip.lift()
    root.protocol("WM_DELETE_WINDOW", on_close)
    apply_cover_mode()
    remembered = load_hddlist(cfg)
    if remembered:                                      # what was on the PS2 drive last time
        show_hdd(remembered["games"], remembered["totals"], remembered["when"])
    refresh()
    paint_space()
    if broken["games"]:
        root.after(1500, ask_broken)
    if cfg.pop("ask_drive", None):                      # restarted as administrator to use a plugged-in drive
        save_config(cfg)
        root.after(800, lambda: (v_hddmode.set(PC_CHOICE), pick_drive()))
    elif not cfg.get("guide_seen"):
        if list_library(cfg["library"]):                # already set up before the guide existed
            cfg["guide_seen"] = True
            save_config(cfg)
        else:
            root.after(600, on_guide)
    if not ps2info.load_discs()["serial"]:
        def fetch_lists():
            try:
                ps2info.load_discs(download=True)
                events.put(("redraw", None))
            except Exception as e:
                stamp(f"(the list of PS2 discs could not be downloaded, so the Language column "
                      f"is empty for now: {e})")
        threading.Thread(target=fetch_lists, daemon=True).start()
    start_server()
    if ps2paths.MOVED:
        log(f"Note: Windows will not let this program save files in its own folder, so its settings "
            f"are kept in {APP_DIR} instead. To avoid that, move PS2Loader.exe to a folder of its own, "
            "for example C:\\PS2Loader.")
    pump()
    tick()
    root.mainloop()
    return 0


def crash_report(error):
    """The program could not start: save what happened and tell the user where."""
    import traceback
    text = ("PS2 Games Network Loader could not start.\n\n"
            + "".join(traceback.format_exception(type(error), error, error.__traceback__))
            + f"\nWindows {sys.getwindowsversion().major}.{sys.getwindowsversion().build}, "
              f"Python {sys.version.split()[0]}\n")
    home = os.path.expanduser("~")                            # keep the user's name out of it
    for private in (home, home.replace("\\", "\\\\"), home.replace("\\", "/"), os.path.basename(home)):
        if len(private) > 2:
            text = text.replace(private, "~")
    saved = ""
    for folder in (APP_DIR, tempfile.gettempdir()):
        try:
            path = os.path.join(folder, "PS2Loader-crash.txt")
            with open(path, "w", encoding="utf-8") as f:
                f.write(text)
            saved = path
            break
        except OSError:
            continue
    try:
        ctypes.windll.user32.MessageBoxW(
            None, "PS2 Games Network Loader could not start.\n\n"
            f"{type(error).__name__}: {error}\n\n"
            + (f"The details were saved in:\n{saved}\n\n" if saved else "")
            + "Please report this at the project's GitHub page (Issues) and attach that file.",
            "PS2 Games Network Loader", 0x10)
    except Exception:
        pass


if __name__ == "__main__":
    use_cli = len(sys.argv) > 1 and sys.stdout is not None
    if use_cli:
        sys.exit(cli(sys.argv[1:]))
    try:
        sys.exit(gui())
    except Exception as error:
        crash_report(error)
        sys.exit(1)
