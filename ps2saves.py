"""PS2 save files as they are usually downloaded, turned into what ps2mc accepts.

Reads the common save formats and gives back the same shape ps2mc.parse_psu
does - (folder Entry, [(file Entry, bytes), ...]) - ready for Card.add_save:

  .psu          EMS adapter / uLaunchELF   (plain, handled by ps2mc itself)
  .max          Action Replay MAX          (LZARI compressed, CRC checked)
  .cbs          CodeBreaker                (scrambled + zlib)
  .sps / .xps   SharkPort / X-Port         (plain)
  .psv          PS3 "PS2 Classics" export  (plain; the PS3 signature is ignored)

The kind of file is worked out from its contents first, its name second.
"""
import os
import struct
import zlib
from bisect import bisect_left
from binascii import crc32

import ps2mc
from ps2mc import CardError

FORMATS = (".psu", ".max", ".cbs", ".sps", ".xps", ".psv")

FILE_MODE = 0x8497          # exists, file, read/write/execute - what a PS2 writes for a normal save file
DIR_MODE = 0x8427           # exists, folder, read/write/execute
MAX_INPUT = 256 * 1024 * 1024
MAX_SAVE = 128 * 1024 * 1024    # far bigger than any memory card; stops nonsense sizes early
MAX_FILES = 2000

_MAX_MAGIC = b"Ps2PowerSave"
_CBS_MAGIC = b"CFU\0"
_SPS_MAGIC = b"\x0d\0\0\0SharkPortSave"
_PSV_MAGIC = b"\0VSP"

_NAMES = {
    "psu": "PS2 save (.psu, EMS / uLaunchELF)",
    "max": "Action Replay MAX save",
    "cbs": "CodeBreaker save",
    "sps": "SharkPort / X-Port save",
    "psv": "PS3 'PS2 Classics' save (.psv)",
}


class ChecksumError(CardError):
    """The file is all there but its built-in check value is wrong or missing.

    Usually damage - but saves that someone has edited by hand often have a stale
    check value and still work, so the caller may offer load_save(path, check=False)."""


# ---------------------------------------------------------------- helpers
def _text(raw):
    return bytes(raw).split(b"\0", 1)[0].decode("ascii", "replace")


def _stamp(raw):
    """An 8-byte PS2 date if it is a believable one, else None (= now)."""
    raw = bytes(raw)
    if len(raw) != 8:
        return None
    _z, sec, minute, hour, day, month, year = struct.unpack("<BBBBBBH", raw)
    if 1 <= month <= 12 and 1 <= day <= 31 and hour < 24 and minute < 60 and sec < 60 \
            and 1970 <= year <= 2200:
        return raw
    return None


def _check_name(name, what):
    if what == "file" and ("/" in name or "\\" in name):
        raise CardError("this save has folders inside folders, which this program cannot handle")
    if (not name or name in (".", "..") or len(name) > 31 or "\ufffd" in name
            or any(c in "/\\" or ord(c) < 32 or ord(c) > 126 for c in name)):
        raise CardError(f"the save file is damaged or not a PS2 save (it has an unusable {what} name)")
    return name


def _build(name, dirmode, created, modified, items, attr=0):
    """items: [(name, mode, created, modified, bytes)] -> the (folder, files) result, checked."""
    _check_name(name, "folder")
    if len(items) > MAX_FILES:
        raise CardError("the save file is damaged (it claims to hold far too many files)")
    now = ps2mc._stamp()
    seen, files = set(), []
    for fname, mode, fcreated, fmodified, data in items:
        _check_name(fname, "file")
        if fname in seen:
            raise CardError(f"the save file is damaged (the file '{fname}' is in it twice)")
        seen.add(fname)
        if mode & ps2mc.DF_DIR:
            raise CardError("this save has folders inside folders, which this program cannot handle")
        if not mode & ps2mc.DF_FILE:
            mode = FILE_MODE
        mode |= ps2mc.DF_EXISTS
        c = _stamp(fcreated) if fcreated else None
        m = _stamp(fmodified) if fmodified else None
        c = c or m or now
        files.append((ps2mc.new_entry(mode, len(data), fname, c, m or c), bytes(data)))
    if not dirmode & ps2mc.DF_DIR or dirmode & ps2mc.DF_FILE:
        dirmode = DIR_MODE
    dirmode |= ps2mc.DF_EXISTS
    c = _stamp(created) if created else None
    m = _stamp(modified) if modified else None
    c = c or m or now
    folder = ps2mc.new_entry(dirmode, len(files) + 2, name, c, m or c, attr)
    return folder, files


class _Reader:
    """Sequential reads that complain, instead of coming up short."""

    def __init__(self, data, what):
        self.data, self.pos, self.what = data, 0, what

    def take(self, n):
        if n < 0 or self.pos + n > len(self.data):
            raise CardError(f"the {self.what} file is cut short (part of it is missing)")
        out = self.data[self.pos:self.pos + n]
        self.pos += n
        return out

    def unpack(self, fmt):
        return struct.unpack(fmt, self.take(struct.calcsize(fmt)))

    def long_string(self):
        return self.take(self.unpack("<I")[0])

    @property
    def left(self):
        return len(self.data) - self.pos


# ---------------------------------------------------------------- LZARI (Okumura, 1989) decoder
_N, _F, _THRESHOLD = 4096, 60, 2
_N_CHAR = 256 - _THRESHOLD + _F                  # 314 symbols: 256 bytes + 58 match lengths
_Q1 = 1 << 15
_Q2, _Q3, _Q4 = 2 * _Q1, 3 * _Q1, 4 * _Q1
_MAX_CUM = _Q1 - 1
_POS_CUM = None                                   # fixed table for match positions, made on first use
_POS_NEG = None


def _position_tables():
    global _POS_CUM, _POS_NEG
    if _POS_CUM is None:
        cum = [0] * (_N + 1)
        for i in range(_N, 0, -1):
            cum[i - 1] = cum[i] + 10000 // (i + 200)
        _POS_CUM, _POS_NEG = cum, [-c for c in cum]
    return _POS_CUM, _POS_NEG


def _fenwick(neg_freq):
    """Fenwick (running-total) tree over the counts held negated in neg_freq[1:]."""
    tree = [-f for f in neg_freq]
    for i in range(1, len(tree)):
        j = i + (i & -i)
        if j < len(tree):
            tree[j] += tree[i]
    return tree


def lzari_decode(src, out_len):
    """Decompress classic LZARI data (no length prefix) to exactly out_len bytes."""
    pos_cum, pos_neg = _position_tables()
    pos_total = pos_cum[0]
    n_char = _N_CHAR
    sym_to_char = list(range(-1, n_char))         # sym_to_char[sym] = sym - 1
    # How often each symbol has come up, most frequent first. Kept negated (so the
    # list rises and bisect can search it) and also summed in a Fenwick tree, which
    # gives the running totals the arithmetic decoder needs without re-adding them.
    neg_freq = [0] + [-1] * n_char
    tree = _fenwick(neg_freq)
    total = n_char
    steps = (256, 128, 64, 32, 16, 8, 4, 2, 1)

    src = bytes(src)
    total_bits = len(src) * 8
    slack = total_bits + 64                       # the decoder reads a little past the end; no more
    # all the bits as one string of '0'/'1' is the quickest thing to step through in pure Python
    bits = bin(int.from_bytes(b"\x01" + src, "big"))[3:] + "0" * 200 if src else "0" * 200
    bitpos = 17
    value = int(bits[:17], 2)
    low, high = 0, _Q4

    prefix = _N - _F
    out = bytearray(b" " * prefix)
    want = prefix + out_len
    while len(out) < want:
        # ---- next symbol
        rng = high - low
        # the symbol is the first one whose running total reaches 'need'
        need = total - ((value - low + 1) * total - 1) // rng
        if need > total:
            need = total
        elif need < 1:
            need = 1
        sym, left = 0, need
        for step in steps:
            k = sym + step
            if k <= n_char and tree[k] < left:
                sym = k
                left -= tree[k]
        sym += 1
        above = total - need + left               # how many counts belong to the symbols from here on
        high = low + rng * above // total
        low += rng * (above + neg_freq[sym]) // total
        # Renormalise. The classic code does this a bit at a time; this is the same
        # thing in one go: drop the leading bits low and high-1 share, then the
        # "underflow" bits just below the top (low 01.., high-1 10..).
        top = high - 1
        n = 17 - (low ^ top).bit_length()
        new_low = (low << n) & 0x1FFFF
        top = ((top << n) | ((1 << n) - 1)) & 0x1FFFF
        k = 16 - ((~new_low | top) & 0xFFFF).bit_length()
        if k:
            new_low = (new_low << k) & 0xFFFF
            top = 0x10000 | (((top << k) | ((1 << k) - 1)) & 0xFFFF)
            n += k
        if n:
            value = ((value - low) << n) + new_low + int(bits[bitpos:bitpos + n], 2)
            bitpos += n
            low = new_low
            high = top + 1
        if bitpos > slack:
            raise CardError("the Action Replay MAX save is cut short or damaged (it would not unpack)")
        ch = sym_to_char[sym]
        # ---- update the model
        if total >= _MAX_CUM:
            neg_freq = [0] + [-((1 - f) >> 1) for f in neg_freq[1:]]      # halve, rounding up
            tree = _fenwick(neg_freq)
            total = -sum(neg_freq)
        f = neg_freq[sym]
        i = bisect_left(neg_freq, f, 1, sym)      # first symbol with the same count: move up to there
        if i < sym:
            other = sym_to_char[i]
            sym_to_char[i] = ch
            sym_to_char[sym] = other
        neg_freq[i] = f - 1
        total += 1
        while i <= n_char:
            tree[i] += 1
            i += i & -i
        # ---- use it
        if ch < 256:
            out.append(ch)
            continue
        rng = high - low
        x = ((value - low + 1) * pos_total - 1) // rng
        position = bisect_left(pos_neg, -x, 1, _N) - 1
        high = low + rng * pos_cum[position] // pos_total
        low += rng * pos_cum[position + 1] // pos_total
        # Renormalise. The classic code does this a bit at a time; this is the same
        # thing in one go: drop the leading bits low and high-1 share, then the
        # "underflow" bits just below the top (low 01.., high-1 10..).
        top = high - 1
        n = 17 - (low ^ top).bit_length()
        new_low = (low << n) & 0x1FFFF
        top = ((top << n) | ((1 << n) - 1)) & 0x1FFFF
        k = 16 - ((~new_low | top) & 0xFFFF).bit_length()
        if k:
            new_low = (new_low << k) & 0xFFFF
            top = 0x10000 | (((top << k) | ((1 << k) - 1)) & 0xFFFF)
            n += k
        if n:
            value = ((value - low) << n) + new_low + int(bits[bitpos:bitpos + n], 2)
            bitpos += n
            low = new_low
            high = top + 1
        if bitpos > slack:
            raise CardError("the Action Replay MAX save is cut short or damaged (it would not unpack)")
        length = ch - 255 + _THRESHOLD
        start = len(out) - position - 1
        if start >= 0 and position + 1 >= length:
            out += out[start:start + length]
        else:
            for k in range(start, start + length):
                out.append(out[k] if k >= 0 else 0)
    return bytes(out[prefix:want])


# ---------------------------------------------------------------- .max  (Action Replay MAX)
def _load_max(data, check=True):
    if len(data) < 0x5C:
        raise CardError("the Action Replay MAX save is cut short (part of it is missing)")
    magic, crc, dirname, _title, clen, count, length = struct.unpack_from("<12sI32s32sIII", data, 0)
    if magic != _MAX_MAGIC:
        raise CardError("that file is not an Action Replay MAX save")
    if count > MAX_FILES or length > MAX_SAVE:
        raise CardError("the Action Replay MAX save is damaged (its sizes make no sense)")
    blank = data[:12] + b"\0\0\0\0" + data[16:0x5C]
    end = 0x5C + clen - 4
    body = None
    if 0x5C <= end <= len(data) and crc32(data[0x5C:end], crc32(blank)) == crc:
        body = data[0x5C:end]
    elif crc32(data[0x5C:], crc32(blank)) == crc:     # some files give a wrong packed size
        body = data[0x5C:]
    if body is None:
        if end > len(data) and clen != length:
            raise CardError("the Action Replay MAX save is cut short (part of it is missing)")
        if check:
            raise ChecksumError("the Action Replay MAX save is damaged (its checksum does not match)")
        body = data[0x5C:end] if 0x5C <= end <= len(data) else data[0x5C:]
    raw = lzari_decode(body, length)
    items, off = [], 0
    for _ in range(count):
        if off + 36 > len(raw):
            raise CardError("the Action Replay MAX save is damaged (its file list runs off the end)")
        size, name = struct.unpack_from("<I32s", raw, off)
        off += 36
        if off + size > len(raw):
            raise CardError("the Action Replay MAX save is damaged (a file in it runs off the end)")
        items.append((_text(name), FILE_MODE, None, None, raw[off:off + size]))
        off += size
        off = ((off + 8 + 15) & ~15) - 8          # entries sit on 16-byte lines, less 8
    return _build(_text(dirname), DIR_MODE, None, None, items)


# ---------------------------------------------------------------- .cbs  (CodeBreaker)
# The starting state of CodeBreaker's RC4-style cipher (a fixed fact of the format).
_CBS_KEY = bytes.fromhex(
    "5f1f856f31aa3b1821b9ce1c074c9cb481b8ef9859aef926e380a3292d735162"
    "7c6446f4341af6e1ba3a0d82790a5c1671498eac8c9f351945943f560c91000b"
    "d7b0dd3966a176521357f3bb4ee5dcf06584b2d6df153c631d8914bdd236feb1"
    "ca8ba4c69e674737426d6a039270057d962f4090c4f13e3d01f7681ec3fc72b5"
    "54cfe741e44d8355122209 78fadea7060823bf0fccc19761c54ae6a011c2ea74"
    "0287d5d19db77e386053958d2577105e9b7fd86edaa22e204fcd8fcbbe5ae0ed"
    "2c9ad4e2afd0a9e8ad7abca8f2eeebf5a69928246c2b755df8d38617fbc07bb3"
    "58dbc74bff0450e98869c92aabfd5b1b8ad9ec27440e33c86b933248b63043a5")


def cbs_crypt(data):
    """CodeBreaker's stream cipher; the same call scrambles and unscrambles."""
    s = bytearray(_CBS_KEY)
    out = bytearray(data)
    j = 0
    for n in range(len(out)):
        i = (n + 1) & 255
        a = s[i]
        j = (j + a) & 255
        b = s[j]
        s[i], s[j] = b, a
        out[n] ^= s[(a + b) & 255]
    return bytes(out)


def _load_cbs(data, check=True):
    r = _Reader(data, "CodeBreaker save")
    if r.take(4) != _CBS_MAGIC:
        raise CardError("that file is not a CodeBreaker save")
    _d04, hlen = r.unpack("<II")
    if hlen < 92 + 32 or hlen > len(data):
        raise CardError("the CodeBreaker save is damaged or cut short (its header is wrong)")
    dlen, flen, dirname, created, modified, _d44, dirmode, mode2 = r.unpack("<II32s8s8sIII")
    if not dirmode & ps2mc.DF_DIR:                 # real files keep the folder's flags in either place, or neither
        dirmode = mode2
    if dlen > MAX_SAVE:
        raise CardError("the CodeBreaker save is damaged (its sizes make no sense)")
    # flen is either the whole file's length or just the packed part's
    body = data[hlen:hlen + flen]
    if len(body) != flen and len(body) != flen - hlen:
        raise CardError("the CodeBreaker save is cut short (part of it is missing)")
    unpacker = zlib.decompressobj()
    try:
        raw = unpacker.decompress(cbs_crypt(body), MAX_SAVE + 1)
    except zlib.error:
        raise CardError("the CodeBreaker save is damaged (it would not unpack)") from None
    if not unpacker.eof:
        if len(raw) > MAX_SAVE:
            raise CardError("the CodeBreaker save is damaged (its sizes make no sense)")
        raise CardError("the CodeBreaker save is cut short or damaged (it would not unpack fully)")
    items, off = [], 0
    while off < len(raw):
        if off + 64 > len(raw):
            raise CardError("the CodeBreaker save is damaged (its file list runs off the end)")
        fcreated, fmodified, size, mode, _h06, _h08, _h0c, name = struct.unpack_from("<8s8sIHHII32s", raw, off)
        off += 64
        if off + size > len(raw):
            raise CardError("the CodeBreaker save is damaged (a file in it runs off the end)")
        if mode & ps2mc.DF_DIR:
            raise CardError("this save has folders inside folders, which this program cannot handle")
        items.append((_text(name), mode, fcreated, fmodified, raw[off:off + size]))
        off += size
    return _build(_text(dirname), dirmode & 0xFFFF, created, modified, items)


# ---------------------------------------------------------------- .sps / .xps  (SharkPort, X-Port)
def _swap16(n):
    return ((n & 0xFF) << 8) | (n >> 8)


def sps_checksum(data):
    """SharkPort / X-Port check value over the save's folder and file records."""
    h = 0
    for c in data:
        h = (h + (c << (h % 24))) & 0xFFFFFFFF
    return h


def _load_sps(data, check=True):
    r = _Reader(data, "SharkPort / X-Port save")
    if r.take(17) != _SPS_MAGIC:
        raise CardError("that file is not a SharkPort / X-Port save")
    if r.unpack("<I")[0] == 0x000F0000:            # save type: 0 on every PS2 file seen
        raise CardError("that SharkPort save is for a Game Boy Advance, not a PS2")
    r.long_string()                                # title
    r.long_string()                                # date, as text
    r.long_string()                                # comment
    r.unpack("<I")                                 # length of what follows
    start = r.pos
    head = "<H64sI8xH2x8s8s"                       # 98 bytes; the mode is stored high byte first
    hlen, dirname, count, dirmode, created, modified = r.unpack(head)
    if hlen < 98:
        raise CardError("the SharkPort / X-Port save is damaged (its header is wrong)")
    r.take(hlen - 98)
    dirmode = _swap16(dirmode) or DIR_MODE         # some converters leave every mode and date blank
    count -= 2                                     # it counts '.' and '..' too
    if not dirmode & ps2mc.DF_DIR or dirmode & ps2mc.DF_FILE or not 0 <= count <= MAX_FILES:
        raise CardError("the SharkPort / X-Port save is damaged (its folder details are wrong)")
    items = []
    for _ in range(count):
        hlen, name, size, mode, fcreated, fmodified = r.unpack(head)
        if hlen < 98:
            raise CardError("the SharkPort / X-Port save is damaged (a file's details are wrong)")
        r.take(hlen - 98)
        mode = _swap16(mode)
        if mode & ps2mc.DF_DIR:
            raise CardError("this save has folders inside folders, which this program cannot handle")
        items.append((_text(name), mode, fcreated, fmodified, r.take(size)))
    if 0 < r.left < 4:                             # the file ends with a 4-byte check value
        raise CardError("the SharkPort / X-Port save file is cut short (part of it is missing)")
    if check:
        if not r.left:
            raise ChecksumError("the SharkPort / X-Port save has no checksum at its end (it may be cut short)")
        if sps_checksum(data[start:r.pos]) != struct.unpack_from("<I", data, r.pos)[0]:
            raise ChecksumError("the SharkPort / X-Port save is damaged (its checksum does not match)")
    return _build(_text(dirname), dirmode, created, modified, items)


# ---------------------------------------------------------------- .psv  (PS3 export of a PS2 save)
def _load_psv(data, check=True):
    r = _Reader(data, "PS3 save (.psv)")
    magic, version, _signature, _size, kind = r.unpack("<4sI40s8xII")
    if magic != _PSV_MAGIC or version != 0:
        raise CardError("that file is not a PS3 save export (.psv) of a kind this program knows")
    if kind == 1:
        raise CardError("that .psv file holds a PlayStation 1 save, not a PS2 save")
    if kind != 2:
        raise CardError("that .psv file is not a PS2 save")
    count = r.unpack("<10I")[9]
    if count > MAX_FILES:
        raise CardError("the .psv save is damaged (it claims to hold far too many files)")
    info = "<8s8sII32s"
    created, modified, _n, dirmode, dirname = r.unpack(info)
    if not dirmode & ps2mc.DF_DIR:
        raise CardError("the .psv save is damaged (its folder details are wrong)")
    heads = [r.unpack(info) + r.unpack("<I") for _ in range(count)]
    items = []
    for fcreated, fmodified, size, mode, name, offset in heads:
        if mode & ps2mc.DF_DIR:
            raise CardError("this save has folders inside folders, which this program cannot handle")
        if offset < r.pos or offset + size > len(data):
            raise CardError("the .psv save file is cut short or damaged (part of it is missing)")
        items.append((_text(name), mode & 0xFFFF, fcreated, fmodified, data[offset:offset + size]))
    return _build(_text(dirname), dirmode & 0xFFFF, created, modified, items)


# ---------------------------------------------------------------- .psu
def _load_psu(data, check=True):
    folder, files = ps2mc.parse_psu(data)
    _check_name(folder.name, "folder")
    seen = set()
    for f, _d in files:
        _check_name(f.name, "file")
        if f.name in seen:
            raise CardError(f"the save file is damaged (the file '{f.name}' is in it twice)")
        seen.add(f.name)
    return folder, files


_LOADERS = {"psu": _load_psu, "max": _load_max, "cbs": _load_cbs, "sps": _load_sps, "psv": _load_psv}
_BY_EXT = {".psu": "psu", ".max": "max", ".cbs": "cbs", ".sps": "sps", ".xps": "sps", ".psv": "psv"}


def _kind(data, path):
    """Which format: by the file's first bytes, else by its name, else None."""
    if data.startswith(_MAX_MAGIC):
        return "max"
    if data.startswith(_CBS_MAGIC):
        return "cbs"
    if data.startswith(_SPS_MAGIC):
        return "sps"
    if data.startswith(_PSV_MAGIC):
        return "psv"
    if len(data) >= 3 * ps2mc.ENTRY:               # a .psu has no signature: three folder entries first
        e = [ps2mc.Entry(data[i * 512:(i + 1) * 512]) for i in range(3)]
        if e[0].is_dir and e[0].name and e[1].is_dir and e[1].name == "." and e[2].is_dir and e[2].name == "..":
            return "psu"
    return _BY_EXT.get(os.path.splitext(str(path))[1].lower())


def _read(path):
    try:
        if os.path.getsize(path) > MAX_INPUT:
            raise CardError("that file is far too big to be a PS2 save")
        with open(path, "rb") as f:
            return f.read()
    except OSError as e:
        raise CardError(f"the save file could not be read ({e.strerror or e})") from None


def load_save(path, check=True):
    """Read a PS2 save file of any supported format.

    Returns (folder Entry, [(file Entry, bytes), ...]) - what Card.add_save takes.
    Raises ps2mc.CardError, in plain words, if the file is unknown or damaged.

    A file that is complete but fails its own checksum (.max, .sps, .xps) raises
    ChecksumError, a kind of CardError. Hand-edited saves are often like that, so
    the caller may ask the user and try again with check=False to take it anyway."""
    data = _read(path)
    kind = _kind(data, path)
    if kind is None:
        raise CardError("that file is not a PS2 save this program knows "
                        "(it reads .psu, .max, .cbs, .sps, .xps and .psv saves)")
    try:
        return _LOADERS[kind](data, check)
    except CardError:
        raise
    except (struct.error, ArithmeticError, ValueError, MemoryError, zlib.error, LookupError):
        raise CardError(f"that file looks like a {_NAMES[kind]} but it is damaged") from None


def describe(path):
    """A short name for the kind of save file, for showing to the user. Never raises."""
    try:
        with open(path, "rb") as f:
            data = f.read(3 * ps2mc.ENTRY)
    except OSError:
        return "Unreadable file"
    kind = _kind(data, path)
    return _NAMES[kind] if kind else "Not a known PS2 save file"
