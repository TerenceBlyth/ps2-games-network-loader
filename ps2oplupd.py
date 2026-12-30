"""Open PS2 Loader itself: see what the newest build is, download it, get its program file out.

How OPL is published (github.com/ps2homebrew/Open-PS2-Loader, .github/workflows/compilation.yml)
    Every change to the project rebuilds one rolling pre-release whose tag is
    always "latest". Its files:
        OPNPS2LD-v1.2.0-Beta-NNNN-xxxxxxx.7z            the normal build (used here)
        OPNPS2LD.7z / OPNPS2LD.ELF                      the same build under a fixed name
        OPNPS2LD-VARIANTS-<version>.7z                  builds with extra features switched
                                                        on or off (PADEMU, EXTRA_FEATURES)
        OPNPS2LD-LANGS-<version>.7z                     translations and fonts
    NNNN is the build number, xxxxxxx the source revision. The normal .7z holds
    one program, OPNPS2LD-<version>.ELF, plus CREDITS, LICENSE, README.md and
    DETAILED_CHANGELOG. GitHub's "latest release" link is no use: it points at
    the old v1.1.0 from 2021, because pre-releases are skipped.

Downloads come only from the project's official GitHub releases address.
Nothing downloaded is ever run on this PC.
"""
import hashlib
import http.client
import json
import os
import re
import shutil
import subprocess
import urllib.error
import urllib.request
import zipfile

RELEASE_API = "https://api.github.com/repos/ps2homebrew/Open-PS2-Loader/releases/tags/latest"
ASSETS_PAGE = "https://github.com/ps2homebrew/Open-PS2-Loader/releases/expanded_assets/latest"
TRUSTED = "https://github.com/ps2homebrew/Open-PS2-Loader/releases/download/"
AGENT = {"User-Agent": "ps2-games-loader", "Accept": "application/vnd.github+json"}
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
ELF_NAME = "OPNPS2LD.ELF"
MAX_ARCHIVE = 64 << 20                 # the real one is about 1.4 MB
MAX_ELF = 32 << 20

_ASSET_RE = re.compile(r"^OPNPS2LD-(v\d+\.\d+\.\d+(?:-[A-Za-z0-9]+)*?-(\d+)-[0-9a-f]{7,40})\.(7z|zip)$")
_FOLDER_RE = re.compile(r"^(?:OPL|OPNPS2LD)[-_ ]?(v\d+\.\d+\.\d+(?:-[A-Za-z0-9]+)*?-(\d+)(?:-[0-9a-f]{7,40})?)$",
                        re.I)
_ELF_RE = re.compile(r"^OPNPS2LD(-v[^/\\]*)?\.ELF$", re.I)


class OplError(Exception):
    pass


def _found(name, url, size=0, published="", sha256=""):
    m = _ASSET_RE.match(name)
    if not m or url != TRUSTED + "latest/" + name:
        return None
    return {"version": m.group(1), "number": int(m.group(2)), "url": url, "size": int(size),
            "published": published, "name": name, "sha256": sha256}


def _latest_from_page():
    """The same answer read from the release's web page, for when GitHub's list is refusing."""
    try:
        with urllib.request.urlopen(urllib.request.Request(ASSETS_PAGE, headers={"User-Agent": AGENT["User-Agent"]}),
                                    timeout=20) as r:
            page = r.read(2 << 20).decode("utf-8", "replace")
    except (OSError, http.client.HTTPException) as e:
        raise OplError(f"could not reach Open PS2 Loader's download page ({e})") from e
    best = None
    for m in re.finditer(r'href="/ps2homebrew/Open-PS2-Loader/releases/download/latest/([^"/]+)"', page):
        name = m.group(1)
        when = re.search(r'datetime="([^"]+)"', page[m.end():m.end() + 3000])
        info = _found(name, TRUSTED + "latest/" + name, 0, when.group(1) if when else "")
        if info and (best is None or info["number"] > best["number"]):
            best = info
    if not best:
        raise OplError("Open PS2 Loader's download page could not be understood")
    return best


def latest():
    """The newest official build:
    {"version": "v1.2.0-Beta-NNNN-xxxxxxx", "number": NNNN, "url", "size", "published", "name", "sha256"}.
    "size" is 0 and "sha256" empty when GitHub would only show its web page."""
    try:
        with urllib.request.urlopen(urllib.request.Request(RELEASE_API, headers=AGENT), timeout=20) as r:
            release = json.load(r)
        assets = release.get("assets", [])
    except (OSError, ValueError, AttributeError, http.client.HTTPException):
        return _latest_from_page()                       # GitHub limits how often the list can be asked for
    best = None
    for asset in assets if isinstance(assets, list) else []:
        if not isinstance(asset, dict):
            continue
        digest = str(asset.get("digest") or "")
        info = _found(str(asset.get("name", "")), str(asset.get("browser_download_url", "")),
                      asset.get("size") or 0, str(asset.get("updated_at") or release.get("published_at") or ""),
                      digest[7:].lower() if digest.startswith("sha256:") else "")
        if info and (best is None or info["number"] > best["number"]):
            best = info
    return best or _latest_from_page()


def current(app_dir):
    """Best guess of the build the user already has, from the folder it was unpacked into
    earlier (named like OPL-v1.2.0-Beta-2271): {"version", "number", "folder"} for the
    highest build number found in app_dir, or None when there is no such folder."""
    best = None
    try:
        names = os.listdir(app_dir)
    except OSError:
        return None
    for name in names:
        m = _FOLDER_RE.match(name)
        full = os.path.join(app_dir, name)
        if m and os.path.isdir(full) and (best is None or int(m.group(2)) > best["number"]):
            best = {"version": m.group(1), "number": int(m.group(2)), "folder": full}
    return best


def is_newer(info, have):
    """True when latest()'s answer is a later build than current()'s (or nothing is installed)."""
    return have is None or info["number"] > have["number"]


def download(info, dest_folder, on_progress=None, cancel=None):
    """Fetch the build latest() described into dest_folder. Returns the archive's path."""
    url, size = info["url"], int(info.get("size") or 0)
    if not url.startswith(TRUSTED) or "/" in url[len(TRUSTED):].partition("/")[2] or ".." in url:
        raise OplError("that is not an official Open PS2 Loader download address")
    os.makedirs(dest_folder, exist_ok=True)
    dest = os.path.join(dest_folder, os.path.basename(url))
    part = dest + ".part"
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": AGENT["User-Agent"]}),
                                    timeout=30) as r, open(part, "wb") as f:
            if not r.geturl().startswith("https://"):
                raise OplError("the download was sent somewhere unexpected")
            total = int(r.headers.get("Content-Length") or size or 0)
            if total > MAX_ARCHIVE:
                raise OplError("the download is far bigger than Open PS2 Loader should be")
            got, shown = 0, -1
            sha = hashlib.sha256()
            while True:
                if cancel is not None and cancel.is_set():
                    raise OplError("download cancelled")
                block = r.read(64 * 1024)
                if not block:
                    break
                f.write(block)
                sha.update(block)
                got += len(block)
                if got > MAX_ARCHIVE:
                    raise OplError("the download is far bigger than Open PS2 Loader should be")
                if on_progress and total and got * 100 // total != shown:
                    shown = got * 100 // total
                    on_progress(int(min(100, shown)))
        if (size or total) and got != (size or total):
            raise OplError("the download was cut short - please try again")
        if info.get("sha256") and sha.hexdigest() != info["sha256"]:
            raise OplError("the download does not match what GitHub says it should be - please try again")
        os.replace(part, dest)
    except (OSError, http.client.HTTPException) as e:   # HTTPException: cut off mid-way
        raise OplError(f"the download failed ({e})") from e
    finally:
        if os.path.exists(part):
            os.remove(part)
    return dest


def _list_7z(archive, seven_zip):
    """Names and sizes of the files in a .7z: [(name, size)]."""
    done = subprocess.run([seven_zip, "l", "-slt", "-sccUTF-8", archive], capture_output=True,
                          creationflags=NO_WINDOW)
    if done.returncode != 0:
        raise OplError("the Open PS2 Loader download could not be opened")
    text = done.stdout.decode("utf-8", "replace").replace("\r", "")
    entries = []
    for block in text.split("----------", 1)[-1].split("\n\n"):
        fields = dict(line.split(" = ", 1) for line in block.split("\n") if " = " in line)
        if "Path" in fields and fields.get("Attributes", "")[:1] != "D" and fields.get("Folder") != "+":
            entries.append((fields["Path"], int(fields.get("Size") or 0)))
    return entries


def check_elf(path):
    """Raise OplError unless the file looks like a PS2 program (it is only read, never run)."""
    try:
        with open(path, "rb") as f:
            head = f.read(20)
        size = os.path.getsize(path)
    except OSError as e:
        raise OplError(f"the program file cannot be read ({e})") from e
    # 32-bit, little-endian ELF for a MIPS processor - what the PS2 runs
    if len(head) < 20 or head[:6] != b"\x7fELF\x01\x01" or head[18:20] != b"\x08\x00" or size < 200 * 1024:
        raise OplError("the file is not an Open PS2 Loader program")


def extract_elf(archive, dest_folder, seven_zip=None):
    """Take the OPL program out of a downloaded archive.
    Returns (path of the .ELF now in dest_folder, [names of the other files in the package]).
    .7z needs tools\\7zr.exe (seven_zip); .zip is opened directly. Only the one program
    file is unpacked, and it is checked to be a PS2 program before being handed back."""
    is_zip = zipfile.is_zipfile(archive)
    try:
        if is_zip:
            with zipfile.ZipFile(archive) as z:
                entries = [(i.filename, i.file_size) for i in z.infolist() if not i.is_dir()]
        else:
            if not seven_zip or not os.path.isfile(seven_zip):
                raise OplError("tools\\7zr.exe is missing next to the program")
            entries = _list_7z(archive, seven_zip)
    except (OSError, zipfile.BadZipFile) as e:
        raise OplError(f"the Open PS2 Loader download could not be opened ({e})") from e
    elfs = [(n, s) for n, s in entries if _ELF_RE.match(n.replace("\\", "/").rsplit("/", 1)[-1])]
    if not elfs:
        raise OplError("the download does not contain the Open PS2 Loader program")
    elfs.sort(key=lambda e: (e[0].count("/") + e[0].count("\\"), len(e[0])))   # the plain one first
    name, size = elfs[0]
    if size > MAX_ELF or ".." in name.replace("\\", "/").split("/") or os.path.isabs(name) or ":" in name:
        raise OplError("the download does not look like Open PS2 Loader")
    others = [n for n, _ in entries if n != name]
    os.makedirs(dest_folder, exist_ok=True)
    dest = os.path.join(dest_folder, name.replace("\\", "/").rsplit("/", 1)[-1])
    fresh = os.path.join(dest_folder, "unpack.tmp")
    shutil.rmtree(fresh, ignore_errors=True)
    os.makedirs(fresh)
    try:
        out = os.path.join(fresh, "elf")
        if is_zip:
            with zipfile.ZipFile(archive) as z, z.open(name) as src, open(out, "wb") as f:
                shutil.copyfileobj(src, f)
        else:
            done = subprocess.run([seven_zip, "e", "-y", "-o" + fresh, archive, name], capture_output=True,
                                  creationflags=NO_WINDOW)
            made = [n for n in os.listdir(fresh)]
            if done.returncode != 0 or len(made) != 1:
                raise OplError("the Open PS2 Loader download could not be unpacked")
            out = os.path.join(fresh, made[0])
        check_elf(out)
        os.replace(out, dest)
    except (OSError, zipfile.BadZipFile) as e:
        raise OplError(f"the Open PS2 Loader download could not be unpacked ({e})") from e
    finally:
        shutil.rmtree(fresh, ignore_errors=True)
    return dest, others


def put_on(folder, elf_path, name=ELF_NAME):
    """Copy the program into a folder (say, the top of a USB stick) under the name the PS2
    expects. The program that was there before is kept as OPNPS2LD.OLD - once: if an .OLD
    is already there it is left alone, so the oldest known-good copy is never lost.
    Returns the new file's path."""
    check_elf(elf_path)
    if not os.path.isdir(folder):
        raise OplError(f"'{folder}' cannot be opened - is the drive still plugged in?")
    dest = os.path.join(folder, name)
    backup = os.path.splitext(dest)[0] + ".OLD"
    part = dest + ".part"
    try:
        if os.path.isfile(dest):
            with open(dest, "rb") as a, open(elf_path, "rb") as b:
                if a.read() == b.read():
                    return dest                          # already the same build
        with open(elf_path, "rb") as src, open(part, "wb") as out:
            shutil.copyfileobj(src, out)
            out.flush()
            os.fsync(out.fileno())
        if os.path.isfile(dest) and not os.path.exists(backup):
            os.replace(dest, backup)
        os.replace(part, dest)
    except OSError as e:
        raise OplError(f"Open PS2 Loader could not be copied to '{folder}' ({e})") from e
    finally:
        if os.path.exists(part):
            os.remove(part)
    return dest
