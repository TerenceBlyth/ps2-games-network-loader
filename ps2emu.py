"""PCSX2, the free PS2 emulator: find it, download it, install it, start a game in it.

Downloads come only from PCSX2's official GitHub releases page.
"""
import hashlib
import http.client
import json
import os
import shutil
import subprocess
import sys
import urllib.error
import urllib.request

APP_DIR = os.path.dirname(os.path.abspath(sys.executable if getattr(sys, "frozen", False) else __file__))
EMU_DIR = os.path.join(APP_DIR, "emulator")             # the copy kept just for this program
RELEASE_API = "https://api.github.com/repos/PCSX2/pcsx2/releases/latest"
RELEASE_PAGE = "https://github.com/PCSX2/pcsx2/releases/latest"
TRUSTED = "https://github.com/PCSX2/pcsx2/releases/download/"
AGENT = {"User-Agent": "ps2-games-loader", "Accept": "application/vnd.github+json"}
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
EXE_NAMES = ("pcsx2-qt.exe", "pcsx2-qtx64.exe", "pcsx2-qtx64-avx2.exe", "pcsx2.exe")
# folders inside a self-contained PCSX2 that hold the user's own files; on an update the
# user's copy always wins over whatever the new download brings
USER_FOLDERS = ("bios", "memcards", "sstates", "inis", "snaps", "covers", "gamesettings", "inputprofiles",
                "cheats", "patches", "textures", "videos", "logs")
NET_ERRORS = (OSError, http.client.HTTPException)        # HTTPException: a download cut off mid-way
_digests = {}                                           # download address -> sha256 GitHub gave for it
BIOS_NOTE = ("PCSX2 needs a copy of your own PS2's system software (its 'BIOS') before it can "
             "start a game. That file belongs to Sony, so it cannot be downloaded here. "
             "PCSX2's own first-run guide explains how to copy it from your PS2.")


class EmuError(Exception):
    pass


def _exe_in(folder):
    for name in EXE_NAMES:
        path = os.path.join(folder, name)
        if os.path.isfile(path):
            return path
    return None


def _registry_folders():
    try:
        import winreg
    except ImportError:
        return
    for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        for base in (r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall",
                     r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"):
            try:
                key = winreg.OpenKey(hive, base)
            except OSError:
                continue
            with key:
                for i in range(winreg.QueryInfoKey(key)[0]):
                    try:
                        with winreg.OpenKey(key, winreg.EnumKey(key, i)) as sub:
                            name = str(winreg.QueryValueEx(sub, "DisplayName")[0])
                            if not name.upper().startswith("PCSX2"):
                                continue
                            for value in ("InstallLocation", "DisplayIcon", "UninstallString"):
                                try:
                                    text = str(winreg.QueryValueEx(sub, value)[0]).strip('"').split(",")[0]
                                except OSError:
                                    continue
                                if text:
                                    yield text if os.path.isdir(text) else os.path.dirname(text)
                    except OSError:
                        continue


def find(saved=None):
    """Path of PCSX2's program file, or None. `saved` is a path the user picked earlier."""
    if saved and os.path.isfile(saved):
        return saved
    folders = [os.path.join(EMU_DIR, "PCSX2")]
    for var in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        base = os.environ.get(var)
        if base:
            folders += [os.path.join(base, "PCSX2"), os.path.join(base, "Programs", "PCSX2")]
    folders += list(_registry_folders())
    for folder in folders:
        exe = _exe_in(folder)
        if exe:
            return exe
    return None


def has_bios(exe):
    """True when a BIOS file seems to be in one of the places PCSX2 looks."""
    places = [os.path.join(os.path.dirname(exe), "bios"),
              os.path.join(os.path.expanduser("~"), "Documents", "PCSX2", "bios")]
    for folder in places:
        try:
            for name in os.listdir(folder):
                path = os.path.join(folder, name)
                if os.path.isfile(path) and 3 * 2**20 <= os.path.getsize(path) <= 9 * 2**20:
                    return True
        except OSError:
            continue
    return False


def _latest_from_page():
    """The same answer worked out from where the 'latest release' web page leads."""
    try:
        with urllib.request.urlopen(urllib.request.Request(RELEASE_PAGE, headers={"User-Agent": AGENT["User-Agent"]}),
                                    timeout=20) as r:
            tag = r.geturl().rstrip("/").rsplit("/", 1)[-1]
    except NET_ERRORS as e:
        raise EmuError(f"could not reach PCSX2's download page ({e})") from e
    if not tag.startswith("v") or not tag[1:2].isdigit():
        raise EmuError("PCSX2's download page could not be understood")
    base = f"{TRUSTED}{tag}/pcsx2-{tag}-windows-x64-"
    return {"version": tag, "installer": (base + "installer.exe", 0), "portable": (base + "Qt.7z", 0)}


def latest():
    """The newest official release: {"version", "installer": (url, size), "portable": (url, size)}."""
    try:
        with urllib.request.urlopen(urllib.request.Request(RELEASE_API, headers=AGENT), timeout=20) as r:
            info = json.load(r)
        if not isinstance(info, dict) or not isinstance(info.get("assets"), list) or not info.get("tag_name"):
            raise ValueError("not a release")
        found = {"version": str(info["tag_name"]), "installer": None, "portable": None}
        for asset in info["assets"]:
            name, url = str(asset.get("name", "")), str(asset.get("browser_download_url", ""))
            if not url.startswith(TRUSTED) or "windows-x64" not in name or "symbols" in name:
                continue
            kind = "installer" if name.endswith("installer.exe") else "portable" if name.endswith("Qt.7z") else None
            if kind:
                found[kind] = (url, int(asset.get("size") or 0))
                digest = str(asset.get("digest") or "")
                if digest.startswith("sha256:"):
                    _digests[url] = digest[7:].lower()
    except NET_ERRORS + (ValueError, TypeError, AttributeError):
        return _latest_from_page()                       # GitHub limits how often the list can be asked for
    if not found["installer"] and not found["portable"]:
        raise EmuError("PCSX2's download page has no Windows download right now")
    return found


def _sha256(path):
    sha = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            block = f.read(1 << 20)
            if not block:
                return sha.hexdigest()
            sha.update(block)


def download(url, size, on_progress=None, cancel=None, sha256=None):
    """Fetch one release file into the emulator folder. Returns its path.
    When GitHub gave a fingerprint (sha256) for the file - latest() remembers it, or pass
    it here - the download must match it."""
    if not url.startswith(TRUSTED):
        raise EmuError("that is not an official PCSX2 download address")
    want = (sha256 or _digests.get(url) or "").lower()
    folder = os.path.join(EMU_DIR, "download")
    os.makedirs(folder, exist_ok=True)
    dest = os.path.join(folder, os.path.basename(url))
    part = dest + ".part"
    try:
        if os.path.isfile(dest) and (os.path.getsize(dest) == size or not size and os.path.getsize(dest) > 2**20) \
                and (not want or _sha256(dest) == want):
            return dest                                  # downloaded earlier
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": AGENT["User-Agent"]}),
                                    timeout=30) as r, open(part, "wb") as f:
            total = int(r.headers.get("Content-Length") or size or 0)
            got = 0
            sha = hashlib.sha256()
            while True:
                if cancel is not None and cancel.is_set():
                    raise EmuError("download cancelled")
                block = r.read(256 * 1024)
                if not block:
                    break
                f.write(block)
                sha.update(block)
                got += len(block)
                if on_progress and total:
                    on_progress(100.0 * got / total)
        if (size or total) and os.path.getsize(part) != (size or total):
            raise EmuError("the download was cut short - please try again")
        if want and sha.hexdigest() != want:
            raise EmuError("the download does not match what GitHub says it should be - please try again")
        os.replace(part, dest)
    except NET_ERRORS as e:
        raise EmuError(f"the download failed ({e})") from e
    finally:
        if os.path.exists(part):
            os.remove(part)
    return dest


def _merge(src, dest, overwrite):
    """Move everything in folder src into folder dest. A file already in dest is replaced
    only with overwrite; otherwise it is kept and the one in src stays where it is."""
    os.makedirs(dest, exist_ok=True)
    for name in os.listdir(src):
        a, b = os.path.join(src, name), os.path.join(dest, name)
        if os.path.isdir(a) and os.path.isdir(b):
            _merge(a, b, overwrite)
        elif not os.path.lexists(b):
            shutil.move(a, b)
        elif overwrite and os.path.isfile(a) and os.path.isfile(b):
            os.replace(a, b)
    try:
        os.rmdir(src)                                    # only goes when nothing was left behind
    except OSError:
        pass


def _carry(old, target):
    """Bring the user's things from an earlier copy (folder old) into the copy now in target:
    everything the new copy does not have, and the user's folders (BIOS, memory cards, saved
    states, settings ...) even when it does. Then the earlier copy is deleted."""
    for name in os.listdir(old):
        src, dest = os.path.join(old, name), os.path.join(target, name)
        if name.lower() in USER_FOLDERS and os.path.isdir(src) and os.path.isdir(dest):
            _merge(src, dest, True)                      # the user's files win
        elif not os.path.lexists(dest):
            shutil.move(src, dest)
    if any(os.path.isdir(os.path.join(old, name)) for name in USER_FOLDERS):
        raise OSError("some files could not be moved")   # keep the folder: it still holds user files
    shutil.rmtree(old, ignore_errors=True)


def _rescue(leftover, target):
    """A folder left by an update that stopped half-way may hold the user's files:
    put them back into target (without replacing anything there) before it is deleted."""
    if not os.path.isdir(leftover):
        return
    subs = [os.path.join(leftover, d) for d in os.listdir(leftover)]
    for folder in [leftover] + [d for d in subs if os.path.isdir(d) and _exe_in(d)]:
        for name in os.listdir(folder):
            src = os.path.join(folder, name)
            if name.lower() in USER_FOLDERS and os.path.isdir(src) and any(files for _r, _d, files in os.walk(src)):
                _merge(src, os.path.join(target, name), False)
                if os.path.isdir(src):
                    raise OSError(f"'{src}' could not be moved back")
    shutil.rmtree(leftover, ignore_errors=True)


def install_portable(archive, seven_zip):
    """Unpack the self-contained copy into the emulator folder. Returns the program's path.
    The user's own files in an earlier copy (BIOS, memory cards, saved states, settings and
    anything else the new download does not bring) are carried over, never deleted."""
    if not seven_zip or not os.path.isfile(seven_zip):
        raise EmuError("tools\\7zr.exe is missing next to the program")
    target = os.path.join(EMU_DIR, "PCSX2")
    fresh, old = target + ".new", target + ".old"
    try:                                                 # first tidy up after an update that stopped half-way
        if os.path.isdir(old) and not os.path.exists(target):
            os.rename(old, target)                       # the earlier copy had only been moved aside
        _rescue(fresh, target)
        if os.path.isdir(old):
            _carry(old, target)
    except OSError as e:
        raise EmuError(f"an earlier PCSX2 update was left half-done and could not be tidied up ({e}). "
                       "Close PCSX2 and try again.") from e
    done = subprocess.run([seven_zip, "x", "-y", "-o" + fresh, archive], capture_output=True,
                          creationflags=NO_WINDOW)
    if done.returncode != 0:
        shutil.rmtree(fresh, ignore_errors=True)
        raise EmuError("the PCSX2 download could not be unpacked")
    inner = fresh
    if not _exe_in(inner):                               # some releases unpack into one sub-folder
        subs = [os.path.join(fresh, d) for d in os.listdir(fresh)]
        inner = next((d for d in subs if os.path.isdir(d) and _exe_in(d)), None)
        if not inner:
            shutil.rmtree(fresh, ignore_errors=True)
            raise EmuError("the PCSX2 download does not contain the program")
    had = os.path.isdir(target)
    if had:
        try:
            os.rename(target, old)                       # fails while PCSX2 is running; nothing is changed then
        except OSError as e:
            shutil.rmtree(fresh, ignore_errors=True)     # only the new download is in there
            raise EmuError("the copy of PCSX2 in the 'emulator' folder is in use. Close PCSX2 "
                           f"and try again. ({e})") from e
    try:
        os.rename(inner, target)
    except OSError as e:
        if had:
            os.rename(old, target)                       # put the earlier copy back as it was
        shutil.rmtree(fresh, ignore_errors=True)
        raise EmuError(f"the new PCSX2 could not be put in place ({e})") from e
    shutil.rmtree(fresh, ignore_errors=True)
    if had:
        try:
            _carry(old, target)
        except OSError as e:
            raise EmuError(f"PCSX2 was updated, but some of your own files are still in '{old}' ({e}). "
                           "Close PCSX2 and download it again to have them moved back.") from e
    with open(os.path.join(target, "portable.txt"), "a"):   # keeps its settings inside this folder
        pass
    os.makedirs(os.path.join(target, "bios"), exist_ok=True)
    return _exe_in(target)


def run_installer(path):
    """Start PCSX2's own installer; it asks its own questions."""
    try:
        os.startfile(path)
    except OSError as e:
        raise EmuError(f"the installer could not be started ({e})") from e


def launch(exe, game_path=None):
    """Open PCSX2, with a game if one is given."""
    args = [exe] + (["--", game_path] if game_path else [])
    try:
        return subprocess.Popen(args, cwd=os.path.dirname(exe))
    except OSError as e:
        raise EmuError(f"PCSX2 could not be started ({e})") from e
