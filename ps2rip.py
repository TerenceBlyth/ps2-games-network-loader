"""Copy a game disc in this PC's CD/DVD drive to a file.

PS2 discs become a plain .iso (2048 bytes a sector). PS1 discs are read
"raw" (2352 bytes a sector, with any music tracks) into a .bin + .cue pair,
which the PS1 tab can then convert.
"""
import ctypes
import msvcrt
import os
import re
import string
import struct

import ps2fill

SECTOR = 2048
RAW = 2352
IOCTL_DISK_GET_LENGTH_INFO = 0x0007405C
IOCTL_CDROM_READ_TOC = 0x00024000
IOCTL_CDROM_RAW_READ = 0x0002403E
MODE_XA, MODE_CDDA, MODE_YELLOW2 = 1, 2, 0
DRIVE_CDROM = 5
ID_RE = re.compile(rb"cdrom0?:\\*([A-Z]{4})_(\d{3})\.(\d{2})", re.I)


class RipError(Exception):
    pass


def _cancelled(cancel):
    if cancel is not None and cancel.is_set():
        raise RipError("cancelled")


def _ioctl(fd, code, in_buf, out_size):
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.DeviceIoControl.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_uint32,
                                         ctypes.c_void_p, ctypes.c_uint32,
                                         ctypes.POINTER(ctypes.c_uint32), ctypes.c_void_p]
    out = ctypes.create_string_buffer(out_size)
    got = ctypes.c_uint32(0)
    ok = kernel32.DeviceIoControl(msvcrt.get_osfhandle(fd), code, in_buf, len(in_buf or b""),
                                  out, out_size, ctypes.byref(got), None)
    if not ok:
        raise OSError(ctypes.get_last_error(), "drive request failed")
    return out.raw[:got.value]


def list_drives():
    """Letters of the CD/DVD drives on this PC, e.g. ['E']."""
    kernel32 = ctypes.windll.kernel32
    return [c for c in string.ascii_uppercase if kernel32.GetDriveTypeW(f"{c}:\\") == DRIVE_CDROM]


class _Disc:
    """Sector-aligned reading from \\\\.\\X: with a file-like seek/read for the directory reader."""

    def __init__(self, letter):
        try:
            self.fd = os.open(rf"\\.\{letter}:", os.O_RDONLY | os.O_BINARY)
        except OSError as e:
            raise RipError(f"drive {letter}: cannot be opened ({e})") from e
        self.pos = 0

    def seek(self, pos):
        self.pos = pos

    def read(self, length):
        first = self.pos // SECTOR * SECTOR
        last = -(-(self.pos + length) // SECTOR) * SECTOR
        os.lseek(self.fd, first, os.SEEK_SET)
        data = os.read(self.fd, last - first)
        out = data[self.pos - first:self.pos - first + length]
        self.pos += len(out)
        return out

    def close(self):
        os.close(self.fd)


def disc_info(letter):
    """What is in the drive: {"kind": "PS2"|"PS1"|"other", "id", "label", "size", "media"}.
    Raises RipError when there is no readable disc."""
    disc = _Disc(letter)
    try:
        try:
            disc.seek(16 * SECTOR)
            pvd = disc.read(SECTOR)
        except OSError as e:
            raise RipError(f"there is no readable disc in drive {letter}: ({e})") from e
        if pvd[:6] != b"\x01CD001":
            raise RipError(f"the disc in drive {letter}: is not a game disc this program can read")
        label = pvd[40:72].decode("latin-1").strip()
        size = struct.unpack_from("<I", pvd, 80)[0] * SECTOR
        try:
            whole = struct.unpack("<Q", _ioctl(disc.fd, IOCTL_DISK_GET_LENGTH_INFO, None, 8))[0]
            if whole >= size and whole % SECTOR == 0:
                size = whole
        except OSError:
            pass
        kind, game_id = "other", ""
        try:
            files = {name.upper(): (at, length) for at, length, name, folder in ps2fill.disc_files(disc)
                     if not folder}
            if "\\SYSTEM.CNF" in files:
                at, length = files["\\SYSTEM.CNF"]
                disc.seek(at)
                cnf = disc.read(min(length, 4096))
                m = ID_RE.search(cnf)
                if m:
                    game_id = f"{m.group(1).decode().upper()}_{m.group(2).decode()}.{m.group(3).decode()}"
                kind = "PS2" if re.search(rb"BOOT2\s*=", cnf, re.I) else "PS1"
        except (ps2fill.FillError, OSError):
            pass
        return {"kind": kind, "id": game_id, "label": label, "size": size,
                "media": "CD" if size < 800 * 2**20 else "DVD"}
    finally:
        disc.close()


def rip_iso(letter, dest, on_progress=None, cancel=None):
    """Copy a PS2 disc to dest (.iso). Returns the number of bytes written."""
    info = disc_info(letter)
    total = info["size"]
    disc = _Disc(letter)
    part = dest + ".part"
    try:
        with open(part, "wb") as out:
            pos = 0
            while pos < total:
                _cancelled(cancel)
                want = min(1 << 20, total - pos)
                data = b""
                for attempt in range(3):
                    try:
                        os.lseek(disc.fd, pos, os.SEEK_SET)
                        data = os.read(disc.fd, want)
                        if data:
                            break
                    except OSError as e:
                        error = e
                else:
                    raise RipError(f"the disc could not be read at {pos // 2**20} MB - it may be "
                                   "scratched or dirty. Clean it and try again.")
                out.write(data)
                pos += len(data)
                if on_progress:
                    on_progress(100.0 * pos / total)
        os.replace(part, dest)
        return total
    finally:
        disc.close()
        if os.path.exists(part):
            os.remove(part)


def read_toc(fd):
    """Tracks of a CD: [(number, is_data, first sector)], then the sector after the last track."""
    raw = _ioctl(fd, IOCTL_CDROM_READ_TOC, None, 4 + 8 * 100)
    if len(raw) < 12:
        raise RipError("the drive did not report the disc's track list")
    first, last = raw[2], raw[3]
    tracks, end = [], None
    for i in range(last - first + 2):
        e = raw[4 + 8 * i:12 + 8 * i]
        if len(e) < 8:
            break
        lba = (e[5] * 60 + e[6]) * 75 + e[7] - 150
        if e[2] == 0xAA:
            end = lba
        else:
            tracks.append((e[2], bool(e[1] & 0x04), lba))
    if not tracks or end is None:
        raise RipError("the drive did not report the disc's track list")
    return tracks, end


def _msf(sectors):
    return f"{sectors // 4500:02d}:{sectors // 75 % 60:02d}:{sectors % 75:02d}"


def rip_ps1(letter, dest_bin, on_progress=None, cancel=None):
    """Copy a PS1 disc to dest_bin (.bin) plus a .cue beside it. Returns the .cue path."""
    disc = _Disc(letter)
    part = dest_bin + ".part"
    cue_path = os.path.splitext(dest_bin)[0] + ".cue"
    try:
        tracks, end = read_toc(disc.fd)
        if not tracks[0][1]:
            raise RipError("this is a music CD, not a PS1 game")
        starts = [t[2] for t in tracks[1:]] + [end]
        # a data track followed by music ends in a gap of about 2 seconds that drives cannot read
        gaps = [is_data and not nxt[1] for (_n, is_data, _s), nxt in zip(tracks, tracks[1:])] + [False]

        def raw_read(lba, count, mode):
            ask = struct.pack("<qII", lba * SECTOR, count, mode)
            data = _ioctl(disc.fd, IOCTL_CDROM_RAW_READ, ask, count * RAW)
            if len(data) != count * RAW:
                raise OSError("short read")
            return data

        with open(part, "wb") as out:
            for (number, is_data, start), stop, gap in zip(tracks, starts, gaps):
                modes = (MODE_XA, MODE_YELLOW2, MODE_CDDA) if is_data else (MODE_CDDA,)
                lba = start
                while lba < stop:
                    _cancelled(cancel)
                    count = min(20, stop - lba)
                    data = None
                    for mode in modes:
                        try:
                            data = raw_read(lba, count, mode)
                            break
                        except OSError:
                            continue
                    if data is None and count > 1:      # go one sector at a time near a bad spot
                        count = 1
                        for mode in modes:
                            try:
                                data = raw_read(lba, 1, mode)
                                break
                            except OSError:
                                continue
                    if data is None:
                        if gap and stop - lba <= 152 or stop == end and stop - lba <= 2:
                            data = bytes(RAW)             # the unreadable gap after the data track / disc end
                        else:
                            raise RipError(f"the disc could not be read at track {number} - it may be "
                                           "scratched or dirty. Clean it and try again.")
                    out.write(data)
                    lba += count
                    if on_progress:
                        on_progress(100.0 * lba / end)
        lines = [f'FILE "{os.path.basename(dest_bin)}" BINARY']
        for number, is_data, start in tracks:
            lines.append(f"  TRACK {number:02d} {'MODE2/2352' if is_data else 'AUDIO'}")
            if number != tracks[0][0] and not is_data and start >= 150:
                lines.append(f"    INDEX 00 {_msf(start - 150)}")
            lines.append(f"    INDEX 01 {_msf(start)}")
        os.replace(part, dest_bin)
        with open(cue_path, "w", encoding="ascii", errors="replace") as f:
            f.write("\n".join(lines) + "\n")
        return cue_path
    finally:
        disc.close()
        if os.path.exists(part):
            os.remove(part)
