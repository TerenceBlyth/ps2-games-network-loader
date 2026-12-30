"""Find the blank filler in a PS2 game image.

Many PS2 discs are padded with empty space so the real data sits where the
laser reads fastest. On a hard drive that padding is useless, and sending it
over the network wastes time. skip_map() works out which parts of an ISO are
filler that can be left out:

  * empty space that belongs to no file on the disc, and
  * whole files that contain nothing but zeros (the classic DUMMY.DAT).

Zeros inside a real file are never skipped.
"""
import os
import struct

SECTOR = 2048
STEP = 64 * 1024                    # the filler is measured in pieces this big
MIN_GAP = 1024 * 1024               # ignore empty stretches smaller than this
MIN_FILE = 8 * 1024 * 1024          # an all-zero file must be at least this big to count
ZEROS = bytes(STEP)


class FillError(Exception):
    pass


def disc_files(f):
    """Every file and folder of an ISO9660 disc: [(first byte, length, name, is_folder)]."""
    f.seek(16 * SECTOR)
    pvd = f.read(SECTOR)
    if len(pvd) < SECTOR or pvd[:6] != b"\x01CD001":
        raise FillError("not a readable disc image")
    out, seen = [], set()
    root_lba, root_size = struct.unpack_from("<I", pvd, 158)[0], struct.unpack_from("<I", pvd, 166)[0]
    todo = [(root_lba, root_size, "")]
    out.append((root_lba * SECTOR, root_size, "\\", True))
    for at, size in ((struct.unpack_from("<I", pvd, 140)[0], struct.unpack_from("<I", pvd, 132)[0]),
                     (struct.unpack_from("<I", pvd, 144)[0], struct.unpack_from("<I", pvd, 132)[0]),
                     (struct.unpack_from(">I", pvd, 148)[0], struct.unpack_from("<I", pvd, 132)[0]),
                     (struct.unpack_from(">I", pvd, 152)[0], struct.unpack_from("<I", pvd, 132)[0])):
        if at:
            out.append((at * SECTOR, size, "(path table)", True))
    while todo:
        lba, size, where = todo.pop()
        if lba in seen or size > 64 * 1024 * 1024:
            continue
        seen.add(lba)
        f.seek(lba * SECTOR)
        data = f.read(size)
        pos = 0
        while pos < len(data):
            n = data[pos]
            if n == 0:                                   # records never cross a sector
                pos = (pos // SECTOR + 1) * SECTOR
                continue
            rec = data[pos:pos + n]
            pos += n
            if len(rec) < 34:
                break
            name_len = rec[32]
            name = rec[33:33 + name_len]
            if name in (b"\x00", b"\x01"):
                continue
            ext, length = struct.unpack_from("<I", rec, 2)[0], struct.unpack_from("<I", rec, 10)[0]
            text = where + "\\" + name.decode("latin-1").split(";")[0]
            if rec[25] & 2:
                out.append((ext * SECTOR, length, text, True))
                todo.append((ext, length, text))
            else:
                out.append((ext * SECTOR, length, text, False))
    return out


def _zero_runs(f, start, end, cancel, tick):
    """Stretches of zeros inside [start, end), on a STEP grid."""
    runs = []
    pos = -(-start // STEP) * STEP
    run = None
    f.seek(pos)
    while pos + STEP <= end:
        if cancel is not None and cancel.is_set():
            raise FillError("cancelled")
        block = f.read(STEP)
        tick(len(block))
        if block == ZEROS:
            run = pos if run is None else run
        elif run is not None:
            runs.append((run, pos))
            run = None
        pos += STEP
    if run is not None:
        runs.append((run, pos))
    return runs


def skip_map(path, on_progress=None, cancel=None):
    """The filler in an ISO: a sorted list of (first byte, end byte) that need not be sent."""
    size = os.path.getsize(path)
    seen = [0]

    def tick(n):
        seen[0] += n
        if on_progress and seen[0] % (64 * STEP) < n:
            on_progress(min(99.0, 100.0 * seen[0] / max(size, 1)))

    with open(path, "rb", buffering=0) as f:
        files = disc_files(f)
        # an entry that starts at or past the end of the image (damaged or fake) is left out
        used = sorted((a, a + -(-n // SECTOR) * SECTOR, name, folder) for a, n, name, folder in files
                      if n and a < size)
        skips = []
        # 1. whole files that hold nothing but zeros
        real = []
        for a, b, name, folder in used:
            b = min(b, size)
            if not folder and b - a >= MIN_FILE:
                f.seek(a)
                if f.read(STEP) == ZEROS:                # quick look before reading it all
                    runs = _zero_runs(f, a, b, cancel, tick)
                    first, last = -(-a // STEP) * STEP, b // STEP * STEP
                    if runs == [(first, last)]:
                        skips.append((first, last))
                        continue
            real.append((a, b))
        # 2. empty space between (and after) the files
        gaps, at = [], 17 * SECTOR
        for a, b in sorted(real + skips):
            if a - at >= MIN_GAP:
                gaps.append((at, a))
            at = max(at, b)
        if size - at >= MIN_GAP:
            gaps.append((at, size))
        for a, b in gaps:
            b = min(b, size)
            skips += [r for r in _zero_runs(f, a, b, cancel, tick) if r[1] - r[0] >= MIN_GAP]
    skips.sort()
    merged = []
    for a, b in skips:
        if merged and a <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], b))
        else:
            merged.append((a, b))
    return merged


def skipped_bytes(skips):
    return sum(b - a for a, b in skips)


def inside(skips, start, end):
    """True when [start, end) lies wholly within one piece of filler."""
    lo, hi = 0, len(skips)
    while lo < hi:
        mid = (lo + hi) // 2
        if skips[mid][1] <= start:
            lo = mid + 1
        else:
            hi = mid
    return lo < len(skips) and skips[lo][0] <= start and end <= skips[lo][1]


if __name__ == "__main__":
    import sys
    total = saved = 0
    for name in sys.argv[1:]:
        try:
            m = skip_map(name)
        except (FillError, OSError) as e:
            print(f"{os.path.basename(name)[:50]:50}  {e}")
            continue
        n, s = os.path.getsize(name), skipped_bytes(m)
        total, saved = total + n, saved + s
        print(f"{os.path.basename(name)[:50]:50} {n / 2**20:7.0f} MB  filler {s / 2**20:7.0f} MB  {100 * s / n:4.0f}%", flush=True)
    if total:
        print(f"TOTAL {total / 2**30:.1f} GB, filler {saved / 2**30:.1f} GB, {100 * saved / total:.0f}%")
