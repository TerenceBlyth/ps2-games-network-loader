"""Burn a PS2 DVD game to a blank DVD that the "ESR" app can start.

A PS2 will not start a home-burned game disc, but it will accept a DVD
movie. The "ESR disc patch" makes a copy of a game image look like a DVD
movie; the free ESR app (started from Free McBoot) then loads the game.

The patch is small and is a port of ESRPATCH 0.24 by bootsector, as kept in
https://github.com/ali-raheem/esrtool-legacy (Patcher.cpp):

  * sectors 34 and 50 (the disc's two "partition descriptors") are saved
    in the empty sectors 14 and 15,
  * both are changed to say the files start at sector 128,
  * a tiny empty DVD-movie folder is written at sectors 128-139.

The game's own files are not touched. Only DVD games can be patched; CD
games have none of this structure.

Burning uses Windows' own Disc Image Burner (isoburn.exe).
"""
import base64
import ctypes
import hashlib
import http.client
import json
import os
import shutil
import string
import struct
import subprocess
import urllib.error
import urllib.request
import zlib

import ps2fill

SECTOR = 2048
HEAD = 140 * SECTOR                 # everything the patch reads or writes is in here
MAIN, RESERVE = 34, 50              # the two partition descriptors
KEEP_MAIN, KEEP_RESERVE = 14, 15    # where the originals are kept
VIDEO_AT, VIDEO_SECTORS = 128, 12   # where the DVD-movie folder goes
START_AT = 188                      # "files start at sector ..." inside a partition descriptor
COPY_BLOCK = 4 * 1024 * 1024
DVD_MINUS_R = 4_707_319_808         # bytes on a single-layer DVD-R
DVD_PLUS_R = 4_700_372_992          # bytes on a single-layer DVD+R
DRIVE_CDROM = 5
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# ESR r10f ("direct" version) by ffgriever, as shipped in the Free McBoot installer.
# The address names one exact commit, and the file is checked after the download.
ESR_URL = ("https://raw.githubusercontent.com/israpps/FreeMcBoot-Installer/"
           "11f5b6b1e9dee96ced87a92a4635aa7979010fe2/MASS/APPS/ESR/ESR.ELF")
ESR_SIZE = 14921
ESR_SHA256 = "dccbaaee464ced9bbd62f25db7c4e02b549be6f4e7705fddb5ff970ba1403fa4"
ESR_NAME = "ESR.ELF"

# The 12 sectors of DVD-movie data from the reference patcher (packed; mostly zeros).
_VIDEO_PACKED = (
    "eNrtnLFvElEcx3/v4OCg0dbEBEocbnBoCBqHmhg35AoyVEworBXpNTZRqLSDi6aDg6Obk2PVxcH4B9g4mRjd2P0DGoPR0ajvvXuX"
    "9vB6UqRcaL8fht/j3e9dfndc+N73lwNiGt0iou6zHuOBHsx048a56YzBxxH+EpNyg0ulupQ3C+176x17Y8NeMWuttWZ7xaYBMay6"
    "VS9bCxUKhcQR15/47wr5idf2v8/KgmtWURZ9d63R2hTTGosQAAAAMLzcaPRTjnqM4XQAAAAAJwKd+/9lHrde5ZjrO6OO54867y5p"
    "vxXbZ0VPwOGJiu49w/6+wUFj3/uLbP76Qt4yb9iddlCdjx1rTDFe5VceX84b0ien1TaxUex/XtVPWWGZix3bXshX1xtN1+BrqoiG"
    "vrfmitq3s4YbfLNQWqya5dZq27OmrO8dO9w3AACASYZxPf3AY+l2Wmoao+TfPWiV95rH7htT5WkJkRf1dhNka3x5qSrzP/GZZsGb"
    "r3vz8zWrLPMBAAAAMF7//5zH7Xc5Fh3A/7se/qmv/z+TuhwwHsb/p3z8f0/5/2hI/l8cewyXDgAAgAnX/wyPL67mmH4I/Z8bk/5n"
    "fPT/m9J/PST9nxvJg34AAAAAhdr//0hO/z/2j/6/6Ofvvj2v8uiUyIuTb///YrlYkWse8tkvbe8a44A112o38YEAAAAAY/L/qzze"
    "eZ9jca//14P8fy/u6/9nTweMh/H/aR///135/3hI/l8cexKXDgAAgAnXf6HN1Uc5ZoxA/1MB42H0f9ZH/38o/TdC1P8pXDoAAABo"
    "svv/n8np/ycC+v8AAAAAOD64f2d3ob5Y4uq/2bc5STP0S94W+P870Ageg9cj/b8iPCRTqrWg9dWUoAHa9IUjuanCdQUmih22dYyP"
    "bldF5xsidZ9ompq8sxnjMzv48AH0H/oP/QfQf+g/ACeHP+JN/kc="
)


class BurnError(Exception):
    pass


def _cancelled(cancel):
    if cancel is not None and cancel.is_set():
        raise BurnError("cancelled")


# ---------------------------------------------------------------- the patch

def _video_data():
    return zlib.decompress(base64.b64decode(_VIDEO_PACKED))


def _crc(data):
    """The CRC-16 that UDF descriptors carry (CCITT, polynomial 0x1021, start 0)."""
    crc = 0
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            crc = (crc << 1) ^ 0x1021 if crc & 0x8000 else crc << 1
        crc &= 0xFFFF
    return crc


def _tag_sum(sec):
    """The one-byte checksum of a descriptor's first 16 bytes (byte 4 itself left out)."""
    return (sum(sec[0:4]) + sum(sec[5:16])) & 0xFF


def _sector(head, n):
    return head[n * SECTOR:(n + 1) * SECTOR]


def _moved(sec):
    """A partition descriptor changed to start at the DVD-movie folder, checksums redone."""
    buf = bytearray(sec)
    buf[START_AT] = VIDEO_AT
    buf[START_AT + 1] = 0
    crc_len = struct.unpack_from("<H", buf, 10)[0]
    if crc_len > SECTOR - 16:
        raise BurnError("this disc image looks damaged, so it was not patched")
    struct.pack_into("<H", buf, 8, _crc(buf[16:16 + crc_len]))
    buf[4] = _tag_sum(buf)
    return bytes(buf)


def _read_head(path):
    try:
        with open(path, "rb") as f:
            return f.read(HEAD)
    except OSError as e:
        raise BurnError(f"the file could not be read ({e.strerror or e})") from e


def _has_udf(head):
    """True when the disc has the DVD ("UDF") structure. Same test as the reference patcher."""
    return any(head[(16 + i) * SECTOR + 1:(16 + i) * SECTOR + 4] == b"NSR" for i in range(1, 64))


def _kept(head, n):
    """The original partition descriptor the patch saved in sector n (14 or 15), or None."""
    sec = _sector(head, n)
    if len(sec) == SECTOR and sec[25:29] == b"+NSR" and struct.unpack_from("<H", sec)[0] == 5 \
            and sec[4] == _tag_sum(sec):
        return sec
    return None


def _head_patched(head):
    """True only for a whole patch: both originals saved, both descriptors moved and the
    DVD-movie folder in place. A patch that was cut short does not count."""
    return (len(head) >= HEAD and _kept(head, KEEP_MAIN) is not None and _kept(head, KEEP_RESERVE) is not None
            and all(struct.unpack_from("<I", _sector(head, n), START_AT)[0] == VIDEO_AT for n in (MAIN, RESERVE))
            and any(head[VIDEO_AT * SECTOR:(VIDEO_AT + VIDEO_SECTORS) * SECTOR]))


def _is_ps2_game(path):
    """True when the disc has a SYSTEM.CNF that names a PS2 program."""
    try:
        with open(path, "rb") as f:
            for start, length, name, is_folder in ps2fill.disc_files(f):
                if not is_folder and name.upper() == "\\SYSTEM.CNF":
                    f.seek(start)
                    return b"BOOT2" in f.read(min(length, SECTOR)).upper()
    except (OSError, ps2fill.FillError, struct.error):
        pass
    return False


def why_not(path):
    """Why this file cannot be ESR patched, in plain words - or None when it can."""
    if not os.path.isfile(path):
        return "the file was not found"
    head = _read_head(path)
    if len(head) < HEAD or head[16 * SECTOR:16 * SECTOR + 6] != b"\x01CD001":
        return "this is not a PS2 disc image (.iso)"
    if not _has_udf(head):
        return "this is a CD game - ESR only works with DVD games"
    if not _is_ps2_game(path):
        return "this disc image is not a PS2 game"
    if _head_patched(head):
        return None
    for n in (MAIN, RESERVE):
        sec = _sector(head, n)
        if struct.unpack_from("<H", sec)[0] != 5 or sec[4] != _tag_sum(sec):
            return "this disc is laid out in an unusual way that the ESR patch cannot handle"
    # (a patch that was cut short has left its own data there: patch() finishes it)
    half = _kept(head, KEEP_MAIN) is not None
    if (not half and any(_sector(head, KEEP_MAIN))) \
            or (_kept(head, KEEP_RESERVE) is None and any(_sector(head, KEEP_RESERVE))) \
            or (not half and any(head[VIDEO_AT * SECTOR:(VIDEO_AT + VIDEO_SECTORS) * SECTOR])):
        return "this disc keeps data in the places the ESR patch needs, so it cannot be patched safely"
    return None


def is_dvd_game(path):
    """True for a PS2 DVD game image that ESR can be used with. See why_not() for the reason."""
    try:
        return why_not(path) is None
    except BurnError:
        return False


def is_patched(path):
    """True when the image already carries the ESR patch."""
    try:
        return _head_patched(_read_head(path))
    except BurnError:
        return False


def patch(path):
    """ESR patch an image where it is. Use patch_copy() to keep the original."""
    reason = why_not(path)
    if reason:
        raise BurnError(reason)
    head = _read_head(path)
    if _head_patched(head):
        raise BurnError("this image is already ESR patched")
    # the originals: already saved if an earlier patch was cut short, else still in place
    main = _kept(head, KEEP_MAIN) or _sector(head, MAIN)
    reserve = _kept(head, KEEP_RESERVE) or _sector(head, RESERVE)
    # the originals are saved first and the descriptors changed last, so a patch that is
    # cut short can always be finished (patch again) or taken out (unpatch)
    writes = [(KEEP_MAIN, main), (KEEP_RESERVE, reserve), (VIDEO_AT, _video_data()),
              (MAIN, _moved(main)), (RESERVE, _moved(reserve))]
    _write_sectors(path, writes)


def unpatch(path):
    """Take the ESR patch out again, where the file is."""
    head = _read_head(path)
    if len(head) < HEAD or not _has_udf(head):
        raise BurnError("this is not a PS2 DVD game image")
    main, reserve = _kept(head, KEEP_MAIN), _kept(head, KEEP_RESERVE)
    if main is None:                                    # (a patch that was cut short still has this one)
        raise BurnError("this image is not ESR patched")
    # put the originals back first; their saved copies are wiped last, so this too can be run again
    writes = [(MAIN, main)] + ([(RESERVE, reserve)] if reserve is not None else []) + \
             [(VIDEO_AT, bytes(VIDEO_SECTORS * SECTOR)), (KEEP_RESERVE, bytes(SECTOR)), (KEEP_MAIN, bytes(SECTOR))]
    _write_sectors(path, writes)


def _write_sectors(path, writes):
    try:
        with open(path, "r+b") as f:
            for n, data in writes:
                f.seek(n * SECTOR)
                f.write(data)
                f.flush()
                os.fsync(f.fileno())                    # on the disk before the next step
    except OSError as e:
        raise BurnError(f"the file could not be changed ({e.strerror or e})") from e


def _same_file(a, b):
    try:
        return os.path.samefile(a, b)
    except OSError:
        return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


def patch_copy(src_iso, dest_iso, on_progress=None, cancel=None):
    """Copy a game image to dest_iso and ESR patch the copy. The original is only read.

    on_progress gets whole numbers 0-100. Returns dest_iso.
    """
    reason = why_not(src_iso)
    if reason:
        raise BurnError(reason)
    if is_patched(src_iso):
        raise BurnError("this image is already ESR patched - it can be burned as it is")
    if _same_file(src_iso, dest_iso):
        raise BurnError("the patched copy needs a different name from the original")
    total = os.path.getsize(src_iso)
    folder = os.path.dirname(os.path.abspath(dest_iso))
    part = dest_iso + ".part"
    try:
        os.makedirs(folder, exist_ok=True)
        if shutil.disk_usage(folder).free < total:
            raise BurnError(f"not enough room for the copy - it needs {total / 2**30:.1f} GB free")
        shown = -1
        with open(src_iso, "rb") as src, open(part, "wb") as out:
            done = 0
            while done < total:
                _cancelled(cancel)
                block = src.read(min(COPY_BLOCK, total - done))
                if not block:
                    raise BurnError("the original image could not be read to the end")
                out.write(block)
                done += len(block)
                percent = min(99, 100 * done // total)       # 100 is kept for "patched too"
                if on_progress and percent != shown:
                    shown = percent
                    on_progress(percent)
        _cancelled(cancel)
        patch(part)
        os.replace(part, dest_iso)
    except OSError as e:
        raise BurnError(f"the copy could not be made ({e.strerror or e})") from e
    finally:
        if os.path.exists(part):
            try:
                os.remove(part)
            except OSError:
                pass
    if on_progress:
        on_progress(100)
    return dest_iso


def disc_needed(path):
    """The kind of blank disc this image needs, in plain words."""
    size = os.path.getsize(path)
    if size <= DVD_PLUS_R:
        return "a blank DVD-R (4.7 GB)"
    if size <= DVD_MINUS_R:
        return "a blank DVD-R (4.7 GB) - it is too big for a DVD+R"
    return "a blank dual-layer disc (8.5 GB) - this game is too big for a normal DVD-R"


# ---------------------------------------------------------------- disc drives

def _cd_letters():
    kernel32 = ctypes.windll.kernel32
    return [c for c in string.ascii_uppercase if kernel32.GetDriveTypeW(f"{c}:\\") == DRIVE_CDROM]


def _powershell(script):
    """Run a short PowerShell script and return what it printed as JSON, or None."""
    exe = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"),
                       "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
    try:
        done = subprocess.run([exe, "-NoProfile", "-NonInteractive", "-Command", script],
                              capture_output=True, text=True, timeout=40,
                              stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)
        return json.loads(done.stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


# Windows' own disc-burning service (IMAPI2) knows what each drive can write.
_PS_EACH = """
$ErrorActionPreference = 'Stop'
$out = @()
try { $all = New-Object -ComObject IMAPI2.MsftDiscMaster2 } catch { $all = @() }
foreach ($id in $all) {
  try {
    $r = New-Object -ComObject IMAPI2.MsftDiscRecorder2
    $r.InitializeDiscRecorder($id)
    $letter = ([string]@($r.VolumePathNames)[0]).Substring(0, 1).ToUpper()
    %s
  } catch { }
}
ConvertTo-Json -InputObject @($out) -Compress
"""
_PS_LIST = _PS_EACH % """
    $out += [pscustomobject]@{ letter = $letter; name = ("$($r.VendorId) $($r.ProductId)").Trim();
                               profiles = @($r.SupportedProfiles); features = @($r.SupportedFeaturePages) }
"""
_PS_DISC = _PS_EACH % """
    if ($letter -eq '%s') {
      $f = New-Object -ComObject IMAPI2.MsftDiscFormat2Data
      $f.Recorder = $r
      $f.ClientName = 'PS2Loader'
      $out += [pscustomobject]@{ kind = [int]$f.CurrentPhysicalMediaType; blank = [bool]$f.MediaHeuristicallyBlank;
                                 free = [long]$f.FreeSectorsOnMedia }
    }
"""
DVD_R_WRITE = 0x2F                              # drive feature "can write DVD-R"
CD_WRITE = (0x2D, 0x2E)                         # drive features "can write CDs"
PLUS_R, MINUS_R_DL, PLUS_R_DL = 0x1B, 0x15, 0x2B    # drive profiles
MEDIA = {2: "CD-R", 3: "CD-RW", 5: "DVD-RAM", 6: "DVD+R", 7: "DVD+RW", 8: "dual-layer DVD+R",
         9: "DVD-R", 10: "DVD-RW", 11: "dual-layer DVD-R", 13: "dual-layer DVD+RW"}


def burners():
    """Disc drives that can burn: [{"letter", "name", "can_write_dvd", "can_write_dual_layer"}].

    Drives that can only read are left out; a CD-only burner is listed with can_write_dvd False.
    """
    if not _cd_letters():                       # no disc drive at all: nothing to ask
        return []
    found = []
    for row in _powershell(_PS_LIST) or []:
        try:
            profiles, features = set(row.get("profiles") or []), set(row.get("features") or [])
            dvd = DVD_R_WRITE in features or PLUS_R in profiles
            if not dvd and not features.intersection(CD_WRITE):
                continue                        # a read-only drive (or a mounted .iso file)
            found.append({"letter": str(row["letter"])[:1].upper(),
                          "name": " ".join(str(row.get("name") or "disc drive").split()),
                          "can_write_dvd": dvd,
                          "can_write_dual_layer": dvd and (MINUS_R_DL in profiles or PLUS_R_DL in profiles)})
        except (AttributeError, KeyError, TypeError):
            continue
    return sorted(found, key=lambda d: d["letter"])


def _letter(letter):
    letter = str(letter).strip().rstrip(":\\").upper()
    if len(letter) != 1 or letter not in string.ascii_uppercase:
        raise BurnError("that is not a drive letter")
    return letter


def disc_in(letter):
    """A few words about the recordable disc in a drive, e.g. 'blank DVD-R, 4.4 GB free'. None if unknown."""
    letter = _letter(letter)
    if letter not in _cd_letters():
        return None
    rows = _powershell(_PS_DISC % letter) or []
    try:
        row = rows[0]
        kind = MEDIA.get(int(row["kind"]))
        if not kind:
            return None
        free = int(row["free"]) * SECTOR / 2**30
        return f"{'blank ' if row['blank'] else 'used '}{kind}, {free:.1f} GB free"
    except (IndexError, KeyError, TypeError, ValueError):
        return None


def burn(iso_path, letter, start_now=False):
    """Open Windows Disc Image Burner for an ESR patched image. Returns at once.

    The user ticks "Verify disc after burning" and presses Burn in Windows'
    own window. With start_now=True the burning starts by itself (and there
    is no chance to tick the box). The value returned is the running program:
    .poll() is None while its window is still open.
    """
    letter = _letter(letter)
    if not os.path.isfile(iso_path):
        raise BurnError("the disc image was not found")
    if not is_patched(iso_path):
        raise BurnError("this image has not been ESR patched yet, so a PS2 would not start the disc")
    if letter not in _cd_letters():
        raise BurnError(f"drive {letter}: is not a disc drive")
    exe = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "isoburn.exe")
    if not os.path.isfile(exe):
        raise BurnError("Windows Disc Image Burner is missing from this PC")
    args = [exe] + (["/Q"] if start_now else []) + [f"{letter}:", os.path.abspath(iso_path)]
    try:
        return subprocess.Popen(args)
    except OSError as e:
        raise BurnError(f"Windows Disc Image Burner could not be started ({e.strerror or e})") from e


# ---------------------------------------------------------------- the ESR app

def _sha256(path):
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def get_esr(dest_folder, on_progress=None, cancel=None):
    """Download the ESR app into dest_folder. Returns the path of ESR.ELF.

    The file comes from one fixed address and must match a known fingerprint.
    """
    dest = os.path.join(dest_folder, ESR_NAME)
    part = dest + ".part"
    try:
        os.makedirs(dest_folder, exist_ok=True)
        if os.path.isfile(dest) and os.path.getsize(dest) == ESR_SIZE and _sha256(dest) == ESR_SHA256:
            if on_progress:
                on_progress(100)
            return dest
        with urllib.request.urlopen(ESR_URL, timeout=30) as r, open(part, "wb") as out:
            got = 0
            while True:
                _cancelled(cancel)
                block = r.read(4096)
                if not block:
                    break
                got += len(block)
                if got > ESR_SIZE:
                    raise BurnError("the downloaded file is not the expected ESR app, so it was not kept")
                out.write(block)
                if on_progress:
                    on_progress(100 * got // ESR_SIZE)
        if _sha256(part) != ESR_SHA256:
            raise BurnError("the downloaded file is not the expected ESR app, so it was not kept")
        os.replace(part, dest)
    except urllib.error.HTTPError as e:
        raise BurnError(f"ESR could not be downloaded - the download site answered '{e.reason}'") from e
    except (urllib.error.URLError, http.client.HTTPException) as e:
        raise BurnError("ESR could not be downloaded - check the internet connection") from e
    except OSError as e:
        raise BurnError(f"ESR could not be saved ({e.strerror or e})") from e
    finally:
        if os.path.exists(part):
            try:
                os.remove(part)
            except OSError:
                pass
    return dest
