"""Check the PS2 drive: a read-only health check of a PS2 hard drive.

Nothing here ever writes. The drive is only reached through read(offset, length),
and only the small partition headers are read (1 KB each, plus 1 KB per game),
so it is quick even over the network link.

What is checked, and where the rules come from

  The PS2's partition table ("APA"): every partition starts with a 1 KB header
  (ps2sdk iop/hdd/libapa, hdl_dump ps2_hdd.h):
      0x00 checksum   sum of the other 255 32-bit words of the header
      0x04 "APA\0"
      0x08 next       sector of the next header (0 in the last one)
      0x0C prev       sector of the header before (the first one points at the last)
      0x10 name       e.g. __mbr, __system, +OPL, PP.HDL.<game>
      0x40 start, 0x44 length (sectors)    0x48 type    0x4A flags (1 = a sub-part)
      0x4C number of sub-parts             0x58 main (for a sub-part: its owner)
      0x200 list of (start, length) of the sub-parts, in the owner's header
  Sizes are whole multiples of 128 MB and a partition starts on a multiple of
  its own size. A game (type 0x1337, "HDLoader") is one main partition plus
  sub-parts.

  hdl_dump (apa.c: apa_slice_read, apa_check_slice) refuses the whole drive with
  "APA partition is broken; aborting." when any header has a bad checksum, lies
  past the end of the drive, has a size or start that breaks the 128 MB rules,
  when a game's sub-part list does not match the sub-parts really there, or when
  the next/prev links do not agree all the way round. The same things are
  checked here, one finding each, so the message can say WHICH one.

  A drive set up by the "PSBBN Definitive Project" uses "APA-Jail" (by Berion).
  From that project's own install scripts (scripts/PSBBN-Installer.sh and
  HOSDMenu-Installer.sh, "APA-Jail code by Berion"): the mark "APAJ-A2" is written
  at byte 0xE0 of the first sector, and a PC-style (MBR) partition table is put
  in the same sector: two entries of type 0x17 (the PS2 area, then a 32 MB
  "RECOVERY" area) and one of type 0x07 formatted exFAT with the label "OPL",
  which holds the games as files in CD and DVD folders. OPL's own source
  (src/hddsupport.c, hddDetectNonSonyFileSystem) looks for that PC-style
  signature FIRST and then does not start its PS2-format (APA) hard drive mode
  at all, so games put there in PS2 format do not show up in stock OPL.

  A drive that is not PS2 format has no "APA" mark: a PC partition table (MBR
  or GPT), a bare NTFS/exFAT/FAT file system, or nothing at all.

    result = check(dev)             # dev has read(offset, length) and size
    print(describe(result))
"""
import struct

import ps2hdd

SECTOR = ps2hdd.SECTOR
HEADER = ps2hdd.HEADER
UNIT = (128 << 20) // SECTOR            # partitions are handed out in 128 MB steps
MAX_PARTS = 4096
MAX_SUBS = 64
TYPE_EMPTY = 0x0000
JAIL_MARK_AT, JAIL_MARK = 0xE0, b"APAJ"
PC_TYPES = {0x07: "NTFS or exFAT", 0x0B: "FAT32", 0x0C: "FAT32", 0x0E: "FAT16", 0x06: "FAT16",
            0x17: "hidden (PS2 area)", 0x83: "Linux", 0x82: "Linux swap", 0xEE: "GPT", 0xEF: "EFI system",
            0x05: "extended", 0x0F: "extended"}
SYSTEM_NAMES = ("__mbr", "__net", "__system", "__sysconf", "__common", ps2hdd.OPL_PARTITION)
SHOW = 4                                # how many of the same kind of problem to spell out

LEAVE_ALONE = ("Do not send, delete or rename games on this drive until this is sorted out - "
               "changing a damaged drive can lose what is still readable.")
UNDO_TIP = ("If this started right after PS2 Loader changed the drive, use 'Undo last change...' on the PS2 hard drive tab first. "
            "Otherwise the games themselves are probably still there; get help repairing the list "
            "before anyone formats the drive.")


class CheckError(Exception):
    pass


def _gb(n):
    return f"{n / 2**30:,.1f} GB"


class _Reader:
    """Read-only window on the device: has no write at all, and remembers what it read."""

    def __init__(self, dev, cancel):
        self._dev, self._cancel, self.size, self._seen = dev, cancel, int(dev.size), {}

    def read(self, offset, length):
        key = (offset, length)
        if key in self._seen:
            return self._seen[key]
        c = self._cancel
        if c is not None and (c.is_set() if hasattr(c, "is_set") else c()):
            raise CheckError("cancelled")
        if offset < 0 or offset >= self.size:
            data = bytes(length)
        else:
            try:
                data = bytes(self._dev.read(offset, length))
            except CheckError:
                raise
            except Exception as e:                       # the link dropped, the drive gave an error...
                raise CheckError(f"the drive could not be read at {_gb(offset)} in ({e}). "
                                 "Check the connection to the PS2 drive and try again.") from e
            data = data.ljust(length, b"\0")
        self._seen[key] = data
        return data


def _parse(raw, lba):
    nsub = struct.unpack_from("<I", raw, 0x4C)[0]
    nxt, prev = struct.unpack_from("<II", raw, 8)
    start, length = struct.unpack_from("<II", raw, 0x40)
    ptype, flags = struct.unpack_from("<HH", raw, 0x48)
    return {
        "at": lba, "start": start, "length": length, "type": ptype, "flags": flags,
        "id": bytes(raw[0x10:0x30]).split(b"\0")[0].decode("latin-1"),
        "next": nxt, "prev": prev, "main": struct.unpack_from("<I", raw, 0x58)[0], "nsub": nsub,
        "subs": [struct.unpack_from("<II", raw, 0x200 + 8 * i) for i in range(min(nsub, MAX_SUBS))],
        "sum_ok": struct.unpack_from("<I", raw)[0] == ps2hdd.apa_checksum(raw),
    }


def _label(p, by_start=None):
    """A name a person can recognise for a partition."""
    name = p["id"]
    if not name and by_start and p["flags"] & ps2hdd.FLAG_SUB:
        owner = by_start.get(p["main"])
        if owner is not None and owner["id"] and owner is not p:
            return f"a piece of {_label(owner)} ({_gb(p['start'] * SECTOR)} in)"
    for prefix in ("PP.HDL.", "PP."):
        if name.startswith(prefix):
            return f"the game '{name[len(prefix):]}'"
    if name:
        return f"'{name}'"
    return f"an unnamed part at {_gb(p['start'] * SECTOR)} in"


def _pc_table(sector0):
    """The four PC-style (MBR) partition entries, when the sector carries that signature."""
    if sector0[0x1FE:0x200] != b"\x55\xAA":
        return None
    out = []
    for i in range(4):
        e = sector0[0x1BE + 16 * i:0x1CE + 16 * i]
        ptype = e[4]
        first, count = struct.unpack_from("<II", e, 8)
        if ptype and count:
            out.append({"type": ptype, "start": first, "count": count})
    return out


def _boot_fs(sector):
    """Which PC file system a boot sector belongs to, or ''."""
    if sector[3:11] == b"NTFS    ":
        return "NTFS"
    if sector[3:11] == b"EXFAT   ":
        return "exFAT"
    if sector[0x52:0x57] == b"FAT32":
        return "FAT32"
    if sector[0x36:0x39] == b"FAT":
        return "FAT"
    return ""


def _walk(rd, total, tick):
    """Follow the chain from sector 0 as far as it can be trusted.
    Returns (partitions, [(what, partition or None, detail)], reached the end?)."""
    parts, probs, lba, seen = [], [], 0, set()
    while True:
        if lba in seen:
            probs.append(("loop", parts[-1] if parts else None, lba))
            return parts, probs, False
        seen.add(lba)
        if len(parts) >= MAX_PARTS:
            probs.append(("toomany", None, lba))
            return parts, probs, False
        if lba >= total:
            probs.append(("nextpast", parts[-1] if parts else None, lba))
            return parts, probs, False
        tick(lba)
        raw = rd.read(lba * SECTOR, HEADER)
        if raw[4:8] != ps2hdd.APA_MAGIC:
            probs.append(("nomagic", parts[-1] if parts else None, lba))
            return parts, probs, False
        p = _parse(raw, lba)
        if not p["sum_ok"]:
            probs.append(("checksum", p, lba))
        if p["start"] != lba:
            probs.append(("wrongstart", p, lba))
            return parts, probs, False                   # its other numbers cannot be trusted
        parts.append(p)
        if p["next"] == 0:
            return parts, probs, True
        lba = p["next"]


def _several(items, text, start=False):
    """'a, b, c and 3 more' for a list of labels; start=True begins with a capital."""
    shown = [text(i) for i in items[:SHOW]]
    more = len(items) - len(shown)
    out = ", ".join(shown) + (f" and {more} more" if more > 0 else "")
    return out[:1].upper() + out[1:] if start else out


def check(dev, on_progress=None, cancel=None):
    """Look over a PS2 drive without changing it. `cancel` may be a function or a
    threading.Event; when it says stop, CheckError("cancelled") is raised.
    Returns {"ok", "kind", "findings": [(level, title, advice)], "partitions", "games",
    "size", "used", "free"} (+ "game_titles", "complete"). level: good / warn / bad."""
    rd = _Reader(dev, cancel)
    size = rd.size
    total = size // SECTOR
    findings = []
    add = lambda level, title, advice="": findings.append((level, title, advice))
    result = {"ok": False, "kind": "unknown", "findings": findings, "partitions": 0, "games": 0,
              "size": size, "used": 0, "free": 0, "game_titles": [], "complete": False}
    last = [-1]

    def progress(pct):
        pct = max(0, min(100, int(pct)))
        if on_progress and pct > last[0]:
            last[0] = pct
            on_progress(pct)

    def finish():
        result["ok"] = not any(level == "bad" for level, _t, _a in findings)
        progress(100)
        return result

    progress(0)
    if size < 2 * HEADER:
        raise CheckError("the drive reports no size - is it connected?")
    first = rd.read(0, HEADER)
    is_apa = first[4:8] == ps2hdd.APA_MAGIC
    table = _pc_table(first)
    gpt = first[0x200:0x208] == b"EFI PART"
    jail = first[JAIL_MARK_AT:JAIL_MARK_AT + 4] == JAIL_MARK

    # ---------------- not a PS2 drive ----------------
    if not is_apa:
        fs = _boot_fs(first)
        further = rd.read(UNIT * SECTOR, HEADER) if total > UNIT + 2 else b""
        if further[4:8] == ps2hdd.APA_MAGIC:
            # the second partition's header is where a PS2 drive has it: only the start is gone
            result["kind"] = "apa"
            add("bad", "The very first block of the PS2 drive is wiped or damaged",
                "PS2 partitions are still there further in, so the games are probably intact, but the PS2, "
                "OPL and this program cannot find them without the first block. " + LEAVE_ALONE + " "
                + UNDO_TIP + " Do NOT format the drive - that would really lose the games.")
            return finish()
        if not any(first):
            result["kind"] = "blank"
            add("bad", "This drive looks blank - it is not in PS2 format",
                "A new or wiped drive must be formatted on the PS2 first (for example with wLaunchELF's "
                "HddManager). After that OPL and 'Send to PS2 HDD' can use it. "
                "If this drive used to hold games, stop and get help - do not format it.")
            return finish()
        if fs or table is not None or gpt:
            result["kind"] = "pc"
            if fs:
                what = f"one {fs} file system with no partition table"
            elif gpt or any(e["type"] == 0xEE for e in table):
                what = "a GPT partition table (the modern PC kind)"
            elif table:
                what = "an MBR partition table: " + ", ".join(
                    f"{PC_TYPES.get(e['type'], 'type %02X' % e['type'])} {_gb(e['count'] * SECTOR)}"
                    for e in table)
            else:
                what = "an empty PC partition table"
            add("bad", "This drive is in PC format, not PS2 format",
                f"It holds {what}. 'Send to PS2 HDD' cannot use it and PS2 Loader will not change it. "
                "Either use it as it is - OPL can play games stored as files in CD and DVD folders on an "
                "exFAT drive (OPL > Settings > BDM Devices > HDD) - or format it on the PS2 to make it a "
                "PS2 drive, which wipes everything on it.")
            return finish()
        add("bad", "This drive is not in PS2 format, and not in a PC format this program knows",
            "It may be scrambled, encrypted, or the wrong drive. PS2 Loader will not change it. "
            "If it is meant to be the PS2's drive and used to work, get help before formatting it.")
        return finish()

    # ---------------- a PS2 (APA) drive ----------------
    hybrid = table is not None or gpt
    result["kind"] = "apa+gpt" if hybrid else "apa"
    limit = total                                        # where the PS2 area ends, in sectors
    pc_parts = table or []
    if hybrid and pc_parts and pc_parts[0]["type"] == 0x17:
        limit = min(total, pc_parts[0]["start"] + pc_parts[0]["count"])

    def tick(lba):
        progress(1 + 84 * min(lba, limit) / max(limit, 1))

    parts, probs, complete = _walk(rd, total, tick)
    result["complete"] = complete
    result["partitions"] = len(parts)
    by_start = {p["start"]: p for p in parts}
    _label = lambda p, _plain=globals()["_label"]: _plain(p, by_start)     # pieces are named by their owner
    where = lambda lba: f"{_gb(lba * SECTOR)} in"

    # ---- the chain itself ----
    chain_bad = False
    for what, p, lba in probs:
        chain_bad = True
        after = f" after {_label(p)}" if p else ""
        if what == "checksum":
            if lba == 0:
                add("bad", "The first block of the drive fails its own check (bad checksum)",
                    "The PS2's list of partitions starts here; hdl_dump and this program refuse a drive "
                    "like this ('APA partition is broken'). " + LEAVE_ALONE + " " + UNDO_TIP)
            else:
                add("bad", f"The header of {_label(p)} fails its own check (bad checksum)",
                    f"The header {where(lba)} has been altered or damaged. hdl_dump refuses the whole "
                    "drive when it sees this ('APA partition is broken'). " + LEAVE_ALONE + " " + UNDO_TIP)
        elif what == "loop":
            add("bad", "The drive's list of partitions goes round in a circle",
                f"The entry{after} points back to one already seen ({where(lba)}), so the list never ends. "
                + LEAVE_ALONE + " " + UNDO_TIP)
        elif what == "nextpast":
            add("bad", "The drive's list of partitions points past the end of the drive",
                f"The entry{after} says the next one is {where(lba)}, but the drive is only {_gb(size)}. "
                "This happens when a bigger drive was copied onto a smaller one, or the list is damaged. "
                + LEAVE_ALONE)
        elif what == "nomagic":
            add("bad", "The drive's list of partitions breaks off part-way",
                f"The entry{after} points to {where(lba)}, but there is no partition header there. "
                f"Everything after that point cannot be found ({len(parts)} partition(s) were read before it). "
                + LEAVE_ALONE + " " + UNDO_TIP)
        elif what == "wrongstart":
            add("bad", "A partition header is in the wrong place",
                f"The header {where(lba)} says it belongs somewhere else, so it and everything after it "
                "cannot be trusted. " + LEAVE_ALONE + " " + UNDO_TIP)
        elif what == "toomany":
            add("bad", "The drive's list of partitions is impossibly long",
                f"More than {MAX_PARTS} entries - the list is damaged. " + LEAVE_ALONE)

    if not parts:
        return finish()

    # back-links, all the way round
    broken = [p for i, p in enumerate(parts) if i and p["prev"] != parts[i - 1]["start"]]
    if broken:
        chain_bad = True
        add("bad", f"{len(broken)} backward link(s) in the partition list are wrong",
            "Each entry should point back to the one before it; this is not so for "
            + _several(broken, _label) + ". hdl_dump refuses the drive when it sees this "
            "('APA partition is broken'). " + LEAVE_ALONE + " " + UNDO_TIP)
    if complete and parts[0]["prev"] != parts[-1]["start"]:
        chain_bad = True
        add("bad", "The first entry does not point back to the last one",
            f"The list should close into a ring: the first entry should name {_label(parts[-1])} "
            f"({where(parts[-1]['start'])}) as the one before it. hdl_dump refuses the drive when it does "
            "not ('APA partition is broken'). " + LEAVE_ALONE + " " + UNDO_TIP)
    if parts[0]["type"] != ps2hdd.TYPE_MBR:
        chain_bad = True
        add("bad", "The first partition is not the PS2's '__mbr'",
            "A PS2 drive always starts with it. " + LEAVE_ALONE)
    backwards = [p for i, p in enumerate(parts) if i and p["start"] < parts[i - 1]["start"]]
    if backwards and not any(w == "loop" for w, _p, _l in probs):
        add("warn", "The partition list is not in order along the drive",
            f"{len(backwards)} entr(ies) come before the one that leads to them. It can still work, "
            "but it is unusual; be careful with changes.")

    # ---- each partition's place and size ----
    past = [p for p in parts if p["start"] + p["length"] > total]
    if past:
        chain_bad = True
        add("bad", f"{len(past)} partition(s) reach past the end of the drive",
            _several(past, _label, start=True) + f" would need a bigger drive than this one ({_gb(size)}). "
            "It usually means the contents were copied from a larger drive. Games stored there cannot work. "
            + LEAVE_ALONE)
    at_end = [p for p in parts if p["start"] + p["length"] == total]
    if at_end:
        add("warn", "The last partition ends exactly at the end of the drive",
            "The PS2 is fine with that, but hdl_dump (which sends games) treats it as a broken drive. "
            "If 'Send to PS2 HDD' reports 'APA partition is broken', this is why.")
    odd = [p for p in parts if p["length"] == 0 or p["length"] % UNIT or p["start"] % (p["length"] or 1)]
    if odd:
        chain_bad = True
        add("bad", f"{len(odd)} partition(s) have a size or position the PS2 does not allow",
            "Sizes must be whole steps of 128 MB and a partition must start on a multiple of its size; "
            "not so for " + _several(odd, _label) + ". hdl_dump refuses the drive ('APA partition is "
            "broken'). " + LEAVE_ALONE + " " + UNDO_TIP)
    in_order = sorted(parts, key=lambda p: p["start"])
    clash = [(a, b) for a, b in zip(in_order, in_order[1:]) if a["start"] + a["length"] > b["start"]]
    if clash:
        chain_bad = True
        add("bad", f"{len(clash)} pair(s) of partitions overlap",
            "Two things claim the same space: " + _several(clash, lambda ab: f"{_label(ab[0])} and {_label(ab[1])}")
            + ". Whatever was written last has damaged the other. " + LEAVE_ALONE)

    # ---- main partitions and their sub-parts ----
    wrong_subs, strays, orphans = [], [], []
    for p in parts:
        is_sub = bool(p["flags"] & ps2hdd.FLAG_SUB)
        if not is_sub and p["main"] == 0:
            if p["nsub"] > MAX_SUBS:
                wrong_subs.append(p)
                continue
            listed = dict(p["subs"])
            okay = True
            for start, length in p["subs"]:
                s = by_start.get(start)
                if (s is None or not s["flags"] & ps2hdd.FLAG_SUB or s["main"] != p["start"]
                        or s["length"] != length):
                    okay = False
            if len(listed) != len(p["subs"]):
                okay = False
            if not okay:
                wrong_subs.append(p)
        else:
            owner = by_start.get(p["main"])
            if owner is None or owner["flags"] & ps2hdd.FLAG_SUB or p["main"] == 0 and is_sub:
                orphans.append(p)
            elif p["start"] not in dict(owner["subs"]):
                strays.append((p, owner))
    if wrong_subs and complete:
        chain_bad = True
        add("bad", f"{len(wrong_subs)} item(s) have pieces missing or mismatched",
            "A big game is stored as a main part plus extra pieces. The list of pieces does not match what "
            "is on the drive for " + _several(wrong_subs, _label) + ". Those will not play properly, and "
            "hdl_dump refuses the drive ('APA partition is broken'). " + LEAVE_ALONE + " " + UNDO_TIP)
    elif wrong_subs:
        add("warn", f"{len(wrong_subs)} item(s) have pieces that could not be found",
            "Probably only because the list breaks off (see above): " + _several(wrong_subs, _label) + ".")
    if strays:
        chain_bad = True
        add("bad", f"{len(strays)} piece(s) say they belong to something that does not list them",
            _several(strays, lambda so: f"a piece {where(so[0]['start'])} claims {_label(so[1])}", start=True)
            + ". hdl_dump refuses the drive when it sees this ('APA partition is broken'). "
            + LEAVE_ALONE + " " + UNDO_TIP)
    if orphans:
        lost = sum(p["length"] for p in orphans) * SECTOR
        add("warn", f"{len(orphans)} left-over piece(s) belong to nothing ({_gb(lost)})",
            "Pieces of something that is no longer on the drive. They only waste space; nothing is "
            "at risk. Leave them unless you need the room.")

    # ---- games ----
    mains = [p for p in parts if p["type"] == ps2hdd.TYPE_HDL and not p["flags"] & ps2hdd.FLAG_SUB]
    games, empties = [], []
    for n, p in enumerate(mains):
        progress(85 + 13 * n / max(len(mains), 1))
        info = ps2hdd.hdl_game_info(rd, p) if p["start"] + p["length"] <= total else None
        if info:
            games.append((info[0], info[1], p))
        else:
            empties.append(p)
    result["games"] = len(games)
    result["game_titles"] = [(gid, title) for gid, title, _p in games]
    if empties:
        add("warn", f"{len(empties)} game area(s) hold no readable game",
            _several(empties, _label, start=True) + ". Usually left behind when sending a game was cut off. "
            "They will not play and only take up room; send the game again, then remove the left-over one.")
    names = {}
    for p in parts:
        if p["id"] and not p["flags"] & ps2hdd.FLAG_SUB and p["type"] != TYPE_EMPTY:
            names.setdefault(p["id"], []).append(p)
    twice = [ps[0] for ps in names.values() if len(ps) > 1]
    if twice:
        add("warn", f"{len(twice)} name(s) are used by more than one partition",
            _several(twice, _label, start=True) + ". The PS2 only finds the first of each. "
            "A game sent twice is the usual cause; delete one copy.")

    # ---- space ----
    used_units = sum(p["length"] for p in parts if p["type"] != TYPE_EMPTY) // UNIT
    total_units = limit // UNIT
    result["used"] = used_units * UNIT * SECTOR
    result["free"] = max(0, total_units - used_units) * UNIT * SECTOR
    beyond = [p for p in parts if p["start"] + p["length"] > limit] if limit < total else []

    # ---- summary lines ----
    if not chain_bad and complete:
        add("good", f"The partition list is sound: {len(parts)} entries, every check passed",
            "Checksums, forward and backward links, sizes and positions all agree - the same checks "
            "hdl_dump makes before it will send a game.")
    if games:
        add("good", f"{len(games)} game(s) found in PS2 hard drive format")
    elif not hybrid:
        add("warn", "No games on this drive yet", "Use 'Send to PS2 HDD' to put games on it.")
    note = "" if complete else " (the list breaks off, so these figures are not complete)"
    if chain_bad and complete:
        note = " (not reliable while the list is damaged)"
    full = not result["free"] and complete and not chain_bad and not hybrid
    add("warn" if full else "good",
        f"{_gb(result['used'])} used, {_gb(result['free'])} free of {_gb(limit * SECTOR)}{note}",
        "The drive is full. Delete a game from the PS2 drive to make room." if full else "")

    have = [n for n in SYSTEM_NAMES if n in names]
    lack = [n for n in SYSTEM_NAMES if n not in names and n not in ("__mbr", ps2hdd.OPL_PARTITION)]
    if complete or have:
        add("good", "PS2 system areas found: " + (", ".join(have) or "none"),
            ("Not on this drive: " + ", ".join(lack) + ". Only other PS2 software uses those; "
             "OPL games do not need them.") if lack and complete else "")
    if complete and ps2hdd.OPL_PARTITION not in names:
        add("warn", "OPL's own area (+OPL) is not on the drive yet",
            "Nothing is wrong: it holds cover art and OPL's settings, and is made the first time OPL "
            "saves its settings to the hard drive or this program sends artwork.")

    # ---- PSBBN / APA-Jail and other mixed drives ----
    if hybrid:
        ex = None
        for e in pc_parts:
            if e["type"] == 0x07 and e["start"] < total:
                if _boot_fs(rd.read(e["start"] * SECTOR, SECTOR)) == "exFAT":
                    ex = e
        maker = ("This drive was set up by the PSBBN Definitive Project (APA-Jail)" if jail else
                 "This drive has a PC-style partition table on top of the PS2 format")
        layout = (f"The first {_gb(limit * SECTOR)} is the PS2 area; " if limit < total else "")
        layout += (f"after it is a {_gb(ex['count'] * SECTOR)} exFAT area where the games live as "
                   "ordinary files in CD and DVD folders. " if ex else
                   "the rest is in PC format. " if pc_parts or gpt else "")
        add("warn", maker,
            layout + "On the PS2 they show in OPL's HDD Games list once 'BDM Devices > HDD' is switched "
            "on in OPL's settings (PSBBN sets that up itself). "
            "Do NOT use 'Send to PS2 HDD' on this drive: OPL does not show PS2-format games on a drive "
            "like this, and the extra partitions it makes can run into the exFAT area and wreck it. "
            "PS2 Loader has not been tested with these drives. Add games with the PSBBN installer, or "
            "copy them into the CD/DVD folders of the exFAT area.")
        if games:
            add("warn", f"{len(games)} game(s) on this drive are in PS2 format, where OPL will not look",
                "On a mixed drive, current OPL skips the PS2-format game list altogether. "
                "Those games take up room but will not appear.")
        if beyond:
            add("bad", f"{len(beyond)} PS2 partition(s) run past the PS2 area into the PC-format part",
                _several(beyond, _label, start=True) + ". Files in the exFAT area may already be damaged. "
                "Stop using the drive for new games and copy off anything you want to keep.")
    return finish()


def describe(result):
    """A few plain lines that sum up check()'s result."""
    kind = result["kind"]
    bad = [t for level, t, _a in result["findings"] if level == "bad"]
    warn = [t for level, t, _a in result["findings"] if level == "warn"]
    lines = []
    if kind == "blank":
        lines.append("This drive is blank - it has not been formatted for the PS2.")
    elif kind == "pc":
        lines.append("This drive is in PC format, not PS2 format. Nothing was changed.")
    elif kind == "unknown":
        lines.append("This drive is not in PS2 format. Nothing was changed.")
    else:
        if kind == "apa+gpt":
            lines.append("PS2 drive with a PC-style part as well (PSBBN / APA-Jail style), "
                         f"{_gb(result['size'])}.")
        else:
            lines.append(f"PS2-format drive, {_gb(result['size'])}.")
        if result["partitions"]:
            lines.append(f"{result['games']} game(s), {result['partitions']} partitions. "
                         f"{_gb(result['used'])} used, {_gb(result['free'])} free"
                         + ("." if result.get("complete", True) else " (incomplete - the list breaks off)."))
    if bad:
        lines.append(f"{len(bad)} problem(s) found:")
        lines += [f"  - {t}" for t in bad]
        if kind in ("apa", "apa+gpt"):
            lines.append("Do not send or delete games on this drive until that is fixed.")
    elif kind in ("apa", "apa+gpt"):
        lines.append("No damage found. The drive is healthy.")
    if warn:
        lines.append(f"{len(warn)} thing(s) to know:")
        lines += [f"  - {t}" for t in warn]
    return "\n".join(lines)


if __name__ == "__main__":
    import sys
    import hdlbridge
    if len(sys.argv) != 2:
        sys.exit("usage: python ps2drivecheck.py <disk image file>     (opened read-only)")
    backend = hdlbridge.FileBackend(sys.argv[1], True)
    try:
        res = check(backend)
    finally:
        backend.close()
    print(describe(res))
    print()
    for lvl, head, tip in res["findings"]:
        print(f"[{lvl:4}] {head}" + (f"\n         {tip}" if tip else ""))
