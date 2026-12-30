"""A PS2 hard drive plugged straight into this PC (USB adapter or dock).

Only drives that carry the PS2's own format (APA) are ever listed or opened,
so a Windows drive can never be picked by mistake. Raw access to a drive
needs administrator rights.
"""
import ctypes
import msvcrt
import os
import struct
import sys

SECTOR = 512
APA_MAGIC = b"APA\0"
IOCTL_DISK_GET_LENGTH_INFO = 0x0007405C
IOCTL_STORAGE_QUERY_PROPERTY = 0x002D1400
BUS = {1: "SCSI", 3: "ATA", 7: "USB", 8: "RAID", 11: "SATA", 14: "disk image", 15: "disk image",
       17: "NVMe"}


class DriveError(Exception):
    pass


def is_admin():
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def restart_as_admin():
    """Start this program again with administrator rights. True when Windows accepted."""
    if getattr(sys, "frozen", False):
        exe, args = sys.executable, ""
    else:
        exe, args = sys.executable, f'"{os.path.abspath(sys.argv[0])}"'
    return ctypes.windll.shell32.ShellExecuteW(None, "runas", exe, args, None, 1) > 32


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


def _path(number):
    return rf"\\.\PhysicalDrive{int(number)}"


def _describe(fd):
    """(size in bytes, model text, connection type)"""
    size = struct.unpack("<Q", _ioctl(fd, IOCTL_DISK_GET_LENGTH_INFO, None, 8))[0]
    model, bus = "", ""
    try:
        raw = _ioctl(fd, IOCTL_STORAGE_QUERY_PROPERTY, bytes(12), 1024)
        vendor_at, product_at = struct.unpack_from("<II", raw, 12)
        bus = BUS.get(struct.unpack_from("<I", raw, 28)[0], "")

        def text(at):
            return raw[at:raw.index(b"\0", at)].decode("latin-1").strip() if 0 < at < len(raw) else ""
        model = " ".join(t for t in (text(vendor_at), text(product_at)) if t)
    except (OSError, ValueError, struct.error):
        pass
    return size, model, bus


def list_ps2_drives():
    """Drives on this PC that are in PS2 format: [{"number", "size", "model", "bus"}]."""
    if not is_admin():
        raise DriveError("administrator rights are needed to look at the drives")
    found = []
    for number in range(32):
        try:
            fd = os.open(_path(number), os.O_RDONLY | os.O_BINARY)
        except OSError:
            continue
        try:
            first = os.read(fd, 1024)
            if first[4:8] != APA_MAGIC:
                continue
            size, model, bus = _describe(fd)
            found.append({"number": number, "size": size, "model": model, "bus": bus})
        except OSError:
            continue
        finally:
            os.close(fd)
    return found


def label(drive):
    gb = drive["size"] / 1000 ** 3
    name = drive["model"] or "drive"
    via = f", {drive['bus']}" if drive["bus"] else ""
    return f"Disk {drive['number']}: {name}  ({gb:.0f} GB{via})"


class DriveBackend:
    """Reads and writes a plugged-in PS2 drive; same interface as the network backend."""

    def __init__(self, number, read_only=False):
        if not is_admin():
            raise DriveError("administrator rights are needed to use a drive plugged into this PC")
        self.number = number
        try:
            self.fd = os.open(_path(number), (os.O_RDONLY if read_only else os.O_RDWR) | os.O_BINARY)
        except OSError as e:
            raise DriveError(f"disk {number} cannot be opened - is it still plugged in? ({e})") from e
        try:
            self.size = _describe(self.fd)[0]
            if self.read(0, 1024)[4:8] != APA_MAGIC:
                raise DriveError(f"disk {number} is not a PS2-format drive; nothing was touched")
        except OSError as e:
            os.close(self.fd)
            raise DriveError(f"disk {number} cannot be read ({e})") from e
        except DriveError:
            os.close(self.fd)
            raise

    def read(self, offset, length):
        first = offset // SECTOR * SECTOR
        last = -(-(offset + length) // SECTOR) * SECTOR
        os.lseek(self.fd, first, os.SEEK_SET)
        parts, want = [], last - first
        while want:
            piece = os.read(self.fd, min(want, 4 << 20))
            if not piece:
                break
            parts.append(piece)
            want -= len(piece)
        data = b"".join(parts).ljust(last - first, b"\0")
        return data[offset - first:offset - first + length]

    def write(self, offset, data):
        first = offset // SECTOR * SECTOR
        last = -(-(offset + len(data)) // SECTOR) * SECTOR
        if first != offset or last != offset + len(data):       # keep the bytes around it
            whole = bytearray(self.read(first, last - first))
            whole[offset - first:offset - first + len(data)] = data
            data = bytes(whole)
        os.lseek(self.fd, first, os.SEEK_SET)
        view = memoryview(data)
        while view:
            n = os.write(self.fd, view[:4 << 20])
            view = view[n:]

    def flush(self):
        try:
            os.fsync(self.fd)
        except OSError:
            pass

    def close(self):
        try:
            self.flush()
        finally:
            os.close(self.fd)
