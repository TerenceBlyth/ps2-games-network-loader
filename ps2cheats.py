"""Ready-made cheat codes for PS2 games, written as Open PS2 Loader cheat files.

Where the cheats come from
    The CheatDevicePS2 cheat database by root670 (GPL-3.0 project):
    https://raw.githubusercontent.com/root670/CheatDevicePS2/master/CheatDatabase.txt
    One 6 MB text file, about 1,480 games, raw (unencrypted) codes. It lists
    American (NTSC-U) releases by TITLE only, so a game ID is matched through
    its title, and only SLUS/SCUS games are matched unless asked otherwise.

What OPL reads (src/cheatman.c parse_buf, OPL 1.2.0 beta, checked at rev 2271)
    <library>/CHT/<GAMEID>.cht, split on LF, at most 255 characters a line.
    Everything from the first '//' or '#' on a line is a comment.
    A line holding exactly 16 hex digits (spaces anywhere) is a code line.
    Any other non-empty line is a cheat NAME (at most 128 characters); the
    code lines after it belong to that cheat. Code lines with no name before
    them are ignored. "00000000 00000000" is ignored, and a code line whose
    first half is 00000000 ends its cheat early.
    Limits: 250 cheats, 5 hook lines (9xxxxxxx), 250 other code lines.
    The codes only run when a 9-type hook ("Mastercode") matches the game.
    Supported code types: 0 1 2 3 4 5 6 7 C D E, and 9 for the hook.

Cheats that are switched off are kept in the file behind '//OFF: ', which OPL
skips as a comment and read_file() reads back as "on": False.
"""
import http.client
import json
import os
import re
import sys
import urllib.error
import urllib.request

APP_DIR = os.path.dirname(os.path.abspath(sys.executable if getattr(sys, "frozen", False) else __file__))
CACHE_DIR = os.path.join(APP_DIR, "cheatcache")

DB_URL = "https://raw.githubusercontent.com/root670/CheatDevicePS2/master/CheatDatabase.txt"
DB_FILE = "CheatDatabase.txt"
INDEX_FILE = "cheatindex.json"
MASTERS_FILE = "mastercodes.json"
WIDE_URL = "https://raw.githubusercontent.com/PS2-Widescreen/OPL-Widescreen-Cheats/HEAD/CHT/{id}.cht"

# OPL's limits (include/cheatman.h, ee_core/src/cheat_engine.S)
MAX_CHEATS = 250
MAX_HOOKS = 5
MAX_CODE_LINES = 250
MAX_PAIRS = 254            # (5 + 250) pairs in gCheatList, one kept for the end marker
NAME_MAX = 128

MASTER_NAME = "Mastercode"
OFF_MARK = "//OFF:"
HEADER_NOTE = "// Lines starting with //OFF: are cheats that are switched off."
USA_PREFIXES = ("SLUS", "SCUS")
SUPPORTED_TYPES = "01234567CDE"

_GAME_ID_RE = re.compile(r"^[A-Z]{4}_\d{3}\.\d{2}$")
_HEX8_RE = re.compile(r"^[0-9A-Fa-f]{8}$")
_DB_CODE_RE = re.compile(r"^([0-9A-Fa-f]{8})\s+([0-9A-Fa-f]{8})$")
_ALMOST_CODE_RE = re.compile(r"^[0-9A-Fa-f?]{8}\s+[0-9A-Fa-f?]{1,8}$|^[0-9A-Fa-f?]{9,}$")
_VERSION_TAG_RE = re.compile(r"^v(?:ersion)?\s*(\d+)\.(\d+)$")
_OPL_MASTER_NAMES = ("mastercode", "master code", "enable code (must be on)")
_BRANDS = {"nickelodeon", "disney", "disneys", "pixar", "disneypixar", "marvel", "dreamworks",
           "tom", "clancys", "sid", "meiers", "ea", "sports", "midway", "presents", "capcom",
           "namco", "sega", "hasbro", "mattel", "lego"}
_ROMAN = {"ii": "2", "iii": "3", "iv": "4", "v": "5", "vi": "6", "vii": "7", "viii": "8",
          "ix": "9", "x": "10", "xi": "11", "xii": "12", "xiii": "13"}

_mem = {}                  # what has been read this run: index, lookups


class CheatError(Exception):
    pass


# --------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------
def _fetch(url, timeout=30):
    """Download one URL. Uses the main program's downloader when it is there."""
    try:
        import ps2info
        return ps2info._get(url, timeout)
    except ImportError:
        req = urllib.request.Request(url, headers={"User-Agent": "PS2Loader"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except http.client.HTTPException as e:         # e.g. the download was cut off mid-way
            raise OSError(f"the download did not finish ({e})") from e


def cheat_path(root, game_id):
    return os.path.join(root, "CHT", f"{game_id}.cht")


def _check_id(game_id):
    if not isinstance(game_id, str) or not _GAME_ID_RE.match(game_id):
        raise CheatError(f"'{game_id}' is not a PS2 game ID (expected something like SLUS_203.12).")


def _load_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _save_json(path, data):
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(tmp, path)
    except OSError:
        pass


def _plain_name(text):
    """A cheat name OPL reads back unchanged: plain ASCII, one line, no comment marks."""
    text = "".join(c if " " <= c <= "~" else " " for c in str(text))
    text = text.replace("#", "No.").replace("{", "").replace("}", "")
    while "//" in text:
        text = text.replace("//", "/")
    text = " ".join(text.split()).strip('"').strip()[:NAME_MAX].strip()
    if not text:
        text = "Cheat"
    if _as_code(text):                     # would be taken for a code line
        text = ("Cheat " + text)[:NAME_MAX]
    return text


def _name_key(name):
    return " ".join(str(name).lower().split())


def _is_master_name(name):
    key = _name_key(name)
    return key in _OPL_MASTER_NAMES or key.startswith(("enable code", "master code", "mastercode"))


def _as_code(text):
    """OPL's is_cheat_code/make_code: exactly 16 hex digits, white space anywhere."""
    digits = "".join(text.split())
    if len(digits) == 16 and all(c in "0123456789abcdefABCDEF" for c in digits):
        return digits[:8].upper(), digits[8:].upper()
    return None


def _hook_flags(codes):
    """For each code line, whether OPL would take it as a hook (ee_core SetupCheats)."""
    flags, can_hook = [], True
    for addr, _val in codes:
        first = int(addr, 16)
        flags.append((first & 0xFE000000) == 0x90000000 and can_hook)
        can_hook = (first >> 28) not in (3, 4)
    return flags


def _starts(codes):
    """For each code line, whether it starts a code (False: second line of a 2-line code)."""
    out, follow = [], False
    for addr, _val in codes:
        out.append(not follow)
        if follow:
            follow = False
        else:
            kind = addr[0]
            follow = kind in "456" or (kind == "3" and addr[2] in "456")
    return out


def _clean_codes(codes):
    out = []
    for pair in codes or ():
        try:
            addr, val = pair
        except (TypeError, ValueError):
            raise CheatError("A cheat has a code line that is not an address and a value.") from None
        if not (isinstance(addr, str) and isinstance(val, str) and _HEX8_RE.match(addr) and _HEX8_RE.match(val)):
            raise CheatError(f"'{addr} {val}' is not a valid cheat code line (two groups of 8 hex digits).")
        out.append((addr.upper(), val.upper()))
    return out


# --------------------------------------------------------------------------
# the database: download once, index once
# --------------------------------------------------------------------------
def _db_path():
    return os.path.join(CACHE_DIR, DB_FILE)


def _looks_like_db(data):
    return len(data) > 500_000 and data.count(b'\n"') > 300


def _download_db():
    try:
        data = _fetch(DB_URL, 120)
    except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException) as e:
        raise CheatError("Could not download the cheat list - check the internet connection "
                         f"and try again. ({e})") from None
    if not _looks_like_db(data):
        raise CheatError("The cheat list that was downloaded is not in the expected form - "
                         "the web site may have changed.")
    try:
        os.makedirs(CACHE_DIR, exist_ok=True)
        tmp = _db_path() + ".tmp"
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, _db_path())
    except OSError as e:
        raise CheatError(f"Could not save the cheat list in {CACHE_DIR}. ({e})") from None
    return data


def _build_index(data):
    games, start, title, pos = [], None, None, 0
    for line in data.split(b"\n"):
        if line.startswith(b'"'):
            if title is not None:
                games.append([title, start, pos - start])
            title = line.strip().strip(b'"').decode("latin-1").strip()
            start = pos + len(line) + 1
        pos += len(line) + 1
    if title is not None:
        games.append([title, start, len(data) - start])
    return {"size": len(data), "games": games}


def _index(refresh=False):
    """{"size": bytes, "games": [[title, offset, length], ...]} for the cached database."""
    key = ("index", CACHE_DIR)
    if refresh:
        _mem.clear()
    elif key in _mem:
        return _mem[key]
    path, ipath = _db_path(), os.path.join(CACHE_DIR, INDEX_FILE)
    data = None
    if not refresh:
        try:
            size = os.path.getsize(path)
        except OSError:
            size = -1
        index = _load_json(ipath, None)
        if (size > 0 and isinstance(index, dict) and index.get("size") == size
                and isinstance(index.get("games"), list) and len(index["games"]) > 300
                and all(isinstance(g, list) and len(g) == 3 and isinstance(g[0], str)
                        and isinstance(g[1], int) and isinstance(g[2], int) for g in index["games"])):
            _mem[key] = index
            return index
        if size > 0:                       # database is there, index missing or damaged
            try:
                with open(path, "rb") as f:
                    data = f.read()
            except OSError:
                data = None
            if data is not None and not _looks_like_db(data):
                data = None                # damaged copy: fetch it again
    if data is None:
        data = _download_db()
    index = _build_index(data)
    _save_json(ipath, index)
    _mem.clear()
    _mem[key] = index
    return index


def _game_block(entry):
    """One game's lines, or None when the index does not fit the saved database."""
    title, offset, length = entry
    lead = len(title) + 8
    try:
        with open(_db_path(), "rb") as f:
            f.seek(max(0, offset - lead))
            head = f.read(min(lead, offset))
            if title.encode("latin-1", "replace") not in head:
                return None
            return f.read(length).decode("latin-1")
    except (OSError, ValueError) as e:
        raise CheatError(f"Could not read the saved cheat list. ({e})") from None


def _parse_block(text):
    """One game's lines from the database -> (cheats, skipped).
    Cheats OPL cannot run (unsupported code type, damaged line, a line OPL would
    drop) are left out and counted."""
    found, group, name, cur = [], "", None, None
    for raw in text.split("\n"):
        line = raw.strip()
        if not line or line.startswith("//") or line.startswith("#"):
            continue
        m = _DB_CODE_RE.match(line)
        if m:
            if cur is None:
                if name is None:
                    continue
                cur = {"name": name, "group": group, "codes": [], "bad": False}
                found.append(cur)
                name = None
            cur["codes"].append((m.group(1).upper(), m.group(2).upper()))
        elif cur is not None and (_ALMOST_CODE_RE.match(line) or re.match(r"^[0-9A-Fa-f]*\$\w+$", line)):
            cur["bad"] = True              # a damaged code line, or a CheatDevice value list
        else:
            if name is not None and cur is None:
                group = name               # a name with no codes is a section heading
            name, cur = line, None

    cheats, skipped, master = [], 0, None
    for c in found:
        codes, starts = c["codes"], _starts(c["codes"])
        hooks = [s and a[0] == "9" for (a, _v), s in zip(codes, starts)]
        if any(hooks) and (_is_master_name(c["name"]) or all(hooks)):
            # the enable code: keep the 9-type hooks and whatever else OPL can run
            keep = [p for p, s in zip(codes, starts) if not (s and p[0][0] not in SUPPORTED_TYPES + "9")]
            if master is None:
                master = {"name": MASTER_NAME, "codes": [], "master": True}
            for p in keep:
                if p not in master["codes"]:
                    master["codes"].append(p)
            continue
        if _is_master_name(c["name"]) and not any(hooks):
            continue                       # F-type enable code only: no use to OPL
        if (c["bad"] or any(hooks) or any(a == "00000000" for a, _v in codes)
                or any(s and a[0] not in SUPPORTED_TYPES for (a, _v), s in zip(codes, starts))):
            skipped += 1
            continue
        cheats.append({"name": _plain_name(c["name"]), "codes": codes, "master": False,
                       "group": _plain_name(c["group"]) if c["group"] else ""})
    seen = {}
    for c in cheats:
        seen[_name_key(c["name"])] = seen.get(_name_key(c["name"]), 0) + 1
    used = set()
    for c in cheats:
        name = c["name"]
        if seen[_name_key(name)] > 1 and c["group"] and not _is_master_name(c["group"]):
            name = f"{name} [{c['group']}]"[:NAME_MAX]
        c["name"] = _unique(name, used)
    if master is not None:
        cheats.insert(0, master)
    return cheats, skipped


def _unique(name, used):
    """The name, changed if needed so no two cheats in a file share one (OPL saves ticks by name)."""
    base, n, out = name, 1, name
    while _name_key(out) in used:
        n += 1
        tail = f" ({n})"
        out = base[:NAME_MAX - len(tail)] + tail
    used.add(_name_key(out))
    return out


# --------------------------------------------------------------------------
# matching a game ID to a database title
# --------------------------------------------------------------------------
def _words(title):
    text = re.sub(r"\([^)]*\)|\[[^\]]*\]", " ", str(title)).lower()
    text = text.replace("&", " and ").replace("'", "").replace("\u2019", "")
    return [_ROMAN.get(w, w) for w in re.split(r"[^a-z0-9]+", text) if w and w not in ("the", "a")]


def _no_brand(words):
    i = 0
    while i < len(words) - 1 and words[i] in _BRANDS:
        i += 1
    return words[i:]


def _disc_names(game_id):
    """The names the main program's disc list has for this game ID (one for each version), or []."""
    try:
        import ps2info
        rows = ps2info.load_discs().get("serial", {}).get(game_id)
        return [str(row[0]) for row in rows or []]
    except Exception:
        return []


def _title_of(game_id):
    """The game's name from the main program's disc list, or ''."""
    names = _disc_names(game_id)
    return names[0] if names else ""


def _disc_titles():
    """The titles of every American disc in the main program's disc list (the database only
    has American games), as words; None without the list."""
    key = ("discs",)
    if key not in _mem:
        try:
            import ps2info
            serial = ps2info.load_discs().get("serial", {})
            _mem[key] = {tuple(_no_brand(_words(row[0]))) for gid, rows in serial.items()
                         if gid[:4] in USA_PREFIXES for row in rows} or None
        except Exception:
            _mem[key] = None
    return _mem[key]


def _tags(title):
    """The notes in brackets of a title, tidied: 'Game (USA) (v1.01) (Collector's Edition)'
    -> ['usa', 'v1.01', 'collectors edition']."""
    found = re.findall(r"\(([^)]*)\)|\[([^\]]*)\]", str(title))
    return [t for t in (" ".join((a or b).lower().replace("'", "").split()) for a, b in found) if t]


def _version(tags):
    """(1, 1) from a 'v1.01' or 'version 1.1' tag, or None."""
    for t in tags:
        m = _VERSION_TAG_RE.match(t)
        if m:
            return int(m.group(1)), int(m.group(2))
    return None


def _pick_variant(game_id, title, entries):
    """Which of several database entries with the same title fits this disc: (entry, sure).
    Goes by the disc's own notes - '(Collector's Edition)', '(v1.01)' - and is only sure
    when those settle it."""
    if len(entries) == 1:
        return entries[0], True
    names = _disc_names(game_id)
    tags, known = _tags(title or ""), True
    if not tags and names:                              # a bare title: the disc list knows more
        tags, known = _tags(names[0]), len(names) == 1  # several versions share this ID: which one is it?
    version = _version(tags) or ((1, 0) if tags else None)

    def score(entry):
        n = 0
        for t in _tags(entry[0]):
            if _VERSION_TAG_RE.match(t):
                n += 2 if version is not None and _version([t]) == version else 0
            else:
                n += 2 if t in tags else -1             # an edition this disc is not
        return n
    scores = [score(g) for g in entries]
    best = [g for g, n in zip(entries, scores) if n == max(scores)]
    if len(best) == 1:
        return best[0], known
    # no tag settles it. "Version 1.0, 1.1 ..." in the database count the releases in order,
    # so take the one in the same place as this disc among the versions the disc list knows.
    mine = sorted({_version(_tags(n)) or (1, 0) for n in names})
    theirs = sorted((g for g in best if _version(_tags(g[0]))), key=lambda g: _version(_tags(g[0])))
    if version in mine and mine.index(version) < len(theirs):
        return theirs[mine.index(version)], False
    return best[0], False


def _candidates(title, index):
    """Database entries for this title: (entries, exact)."""
    key = ("titles", CACHE_DIR)
    table = _mem.get(key)
    if table is None:
        table = [(tuple(_words(g[0])), g) for g in index["games"]]
        _mem[key] = table
    want = tuple(_words(title))
    if not want or re.search(r"\([^)]*(demo|bonus disc)[^)]*\)", str(title), re.I):
        return [], False
    hits = [g for w, g in table if w == want]
    if hits:
        return hits, True
    bare = tuple(_no_brand(list(want)))
    hits = [g for w, g in table if tuple(_no_brand(list(w))) == bare]
    if hits:
        return hits, True
    if len(bare) < 2:
        return [], False
    # "Burnout Revenge" against "Burnout-Revenge-Battle Racing Ignited": the database
    # title starts with the disc's title, and what follows is not a sequel number.
    # (The other way round is not accepted: "Guitar Hero - Van Halen" is not "Guitar Hero".)
    # The longer title must not be a disc of its own: "The Incredible Hulk" is not
    # "The Incredible Hulk - Ultimate Destruction", which the disc list has as another game.
    # Without the disc list that cannot be told, so nothing is accepted then.
    discs = _disc_titles()
    if discs is None:
        return [], False
    loose = []
    for w, g in table:
        w = tuple(_no_brand(list(w)))
        if len(w) > len(bare) and w[:len(bare)] == bare:
            rest = w[len(bare)]
            if not re.match(r"^(v?\d|zero$)", rest) and w not in discs:
                loose.append((w, g))
    if len({w for w, _g in loose}) == 1:
        return [g for _w, g in loose], False
    return [], False


def _wide_master(game_id):
    """9-type hook lines for exactly this game ID, from the widescreen patch collection."""
    path = os.path.join(CACHE_DIR, MASTERS_FILE)
    saved = _load_json(path, {})
    if not isinstance(saved, dict):
        saved = {}
    got = saved.get(game_id)
    if isinstance(got, list):
        try:
            return _clean_codes([tuple(p) for p in got])
        except CheatError:
            pass
    missing = False
    try:
        data = _fetch(WIDE_URL.format(id=game_id))
    except urllib.error.HTTPError as e:
        if e.code != 404:
            return []
        data, missing = b"", True
    except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException):
        return []                          # no network: try again another time
    hooks = []
    for c in _parse_text(data.decode("latin-1"))[0]:
        if c["master"] and c["on"]:
            hooks += [p for p in c["codes"] if p not in hooks]
    if hooks or missing:                   # "none" is only remembered when the site said so itself (404)
        saved[game_id] = [list(p) for p in hooks]
        _save_json(path, saved)
    return hooks


def lookup(game_id, refresh=False, title=None, any_region=False, variant=None):
    """Everything known about a game's cheats in the database:
    {"cheats": [...], "game": database title or '', "exact": bool, "variants": [titles],
     "variant": the title used, "variant_sure": bool, "skipped": int, "master": bool,
     "note": plain-English summary}.
    "variants" has more than one title when the database holds several versions of the
    game (their codes differ). The one that fits the disc's own notes - (v1.01),
    (Collector's Edition) - is used; "variant_sure" is False when that was a guess.
    Pass variant=<one of the titles> to choose.
    Raises CheatError when the database cannot be downloaded or read."""
    _check_id(game_id)
    key = ("look", CACHE_DIR, game_id, title, any_region, variant)
    if not refresh and key in _mem:
        return _mem[key]
    index = _index(refresh)
    out = {"cheats": [], "game": "", "exact": False, "variants": [], "variant": "", "variant_sure": True,
           "skipped": 0, "master": False, "note": ""}
    name = title or _title_of(game_id)
    if game_id[:4] not in USA_PREFIXES and not any_region:
        out["note"] = ("The cheat list only covers the American (SLUS/SCUS) versions of games; "
                       "their codes do not work on other versions.")
    elif not name:
        out["note"] = "The name of this game is not known, so it cannot be looked up in the cheat list."
    else:
        entries, exact = _candidates(name, index)
        if not entries:
            out["note"] = f"No cheats for '{name}' in the cheat list."
        else:
            out["variants"] = [g[0] for g in entries]
            entry, sure = next(((g, True) for g in entries if g[0] == variant), (None, False))
            if entry is None:
                entry, sure = _pick_variant(game_id, title, entries)
            block = _game_block(entry)
            if block is None:              # index and database disagree: index again and retry
                try:
                    os.remove(os.path.join(CACHE_DIR, INDEX_FILE))
                except OSError:
                    pass
                _mem.clear()
                index = _index()
                entry = next((g for g in index["games"] if g[0] == entry[0]), None)
                block = _game_block(entry) if entry else None
                if block is None:
                    raise CheatError("The saved cheat list is damaged - download it again.")
            cheats, skipped = _parse_block(block)
            if cheats and not cheats[0]["master"]:
                hooks = _wide_master(game_id)
                if hooks:
                    cheats.insert(0, {"name": MASTER_NAME, "codes": hooks, "master": True})
            for c in cheats:
                c.pop("group", None)
            has_master = bool(cheats) and cheats[0]["master"]
            count = len(cheats) - has_master
            note = f"{count} cheat(s) from '{entry[0]}'"
            if not exact:
                note += " (closest title - check it is the same game)"
            if len(entries) > 1:
                note += f"; the list has {len(entries)} versions of this game and the codes only work on the matching one"
                if not sure:
                    note += " - this one is a guess, so try another version if the cheats do nothing"
            if skipped:
                note += f"; {skipped} left out because OPL cannot run that kind of code"
            if count and not has_master:
                note += "; no master code was found, and without one OPL will not apply the cheats"
            out.update(cheats=cheats, game=entry[0], exact=exact, skipped=skipped, variant=entry[0],
                       variant_sure=sure, master=has_master, note=note + ".")
    _mem[key] = out
    return out


def available(game_id, refresh=False, title=None, any_region=False, variant=None):
    """The ready-made cheats for a game: [{"name", "codes": [(addr, value), ...], "master"}, ...].
    Empty when the game is not in the database. The master code, when there is one, is first.
    title: the game's name if the caller knows it (otherwise the disc list is asked).
    any_region: also offer the American codes for a non-American disc (they seldom work).
    variant: which database title to use when lookup() reports several versions."""
    found = lookup(game_id, refresh, title, any_region, variant)
    return [{"name": c["name"], "codes": list(c["codes"]), "master": c["master"]} for c in found["cheats"]]


def available_info(game_id, title=None, any_region=False, variant=None, refresh=False):
    """available() with the words that go with it:
    {"cheats": [{"name", "codes", "master"}, ...]   the same list available() gives
     "note": plain-English summary to show the user (also says why there are no cheats)
     "game": the database title the cheats came from, '' when none
     "exact": False when that title is only the closest one - may be another game
     "variants": database titles to choose from when it holds several versions of the game
     "variant": the one used;  "variant_sure": False when it was a guess
     "master": True when a master code was found;  "skipped": cheats left out (OPL cannot run them)}.
    Call again with variant=<one of "variants"> to get another version's cheats."""
    found = lookup(game_id, refresh, title, any_region, variant)
    out = {k: found[k] for k in ("note", "game", "exact", "variant", "variant_sure", "master", "skipped")}
    out["variants"] = list(found["variants"])
    out["cheats"] = [{"name": c["name"], "codes": list(c["codes"]), "master": c["master"]} for c in found["cheats"]]
    return out


# --------------------------------------------------------------------------
# cheat files
# --------------------------------------------------------------------------
def _comment_text(line):
    return " ".join(line.lstrip("/#").split())


def _parse_text(text):
    """A .cht file -> (cheats, header comment lines), read the way OPL reads it."""
    cheats, header = [], []
    wide = re.search(r"wide ?screen|16:9", text, re.I)
    state = {True: {"name": None, "cur": None}, False: {"name": None, "cur": None}}
    hint, seen_code = None, False
    for raw in text.replace("\x00", "").split("\n"):
        line = raw.strip()
        if not line:
            continue
        on = not line.startswith(OFF_MARK)
        if on:
            cut = min([i for i in (line.find("//"), line.find("#")) if i >= 0], default=-1)
            body = line if cut < 0 else line[:cut].strip()
            if not body:
                note = _comment_text(line)
                if not seen_code:
                    if line != HEADER_NOTE:
                        header.append(line)
                elif note and hint is None and not _as_code(note.split("//")[0].split("#")[0]):
                    hint = note
                continue
        else:
            body = line[len(OFF_MARK):].strip()
            if not body:
                continue
        st = state[on]
        code = _as_code(body)
        if code is None:
            st["name"] = body
            if on:
                hint = None
            continue
        seen_code = True
        if code == ("00000000", "00000000"):
            continue
        cur = st["cur"]
        if st["name"] is not None:
            cur = None
        elif (on and cur is not None and hint and _is_master_name(cur["name"]) and cur["codes"]
              and all(_hook_flags(cur["codes"])) and not _hook_flags(cur["codes"] + [code])[-1]):
            # patch codes under the master code, after a comment: a cheat of their own
            st["name"] = hint if not wide or wide.re.search(hint) else f"Widescreen patch ({hint})"
            cur = None
        if cur is None:
            name = st["name"] if st["name"] is not None else "Cheat codes"
            cur = {"name": name.strip('"').strip() or "Cheat codes", "codes": [], "master": False, "on": on}
            cheats.append(cur)
            st["cur"], st["name"] = cur, None
        cur["codes"].append(code)
        if on:
            hint = None
    for c in cheats:
        flags = _hook_flags(c["codes"])
        c["master"] = bool(c["on"] and any(flags) and (_is_master_name(c["name"]) or all(flags)))
    return cheats, header


def read_file(root, game_id):
    """The cheats now in CHT\\<ID>.cht: [{"name", "codes", "master", "on"}, ...]; [] if there is no file."""
    _check_id(game_id)
    try:
        with open(cheat_path(root, game_id), "rb") as f:
            data = f.read()
    except FileNotFoundError:
        return []
    except OSError as e:
        raise CheatError(f"Could not read the cheat file for {game_id}. ({e})") from None
    return _parse_text(data.decode("latin-1"))[0]


def _plural(n, word):
    return f"{n} {word}" + ("" if n == 1 else "s")


def write_file(root, game_id, title, cheats):
    """Write CHT\\<ID>.cht for OPL. Returns a note for the user ('' when there is nothing to say).
    Cheats with "on": False stay in the file, switched off. The master code is written first
    and always on. A previous, different file is kept as <ID>.cht.old. Cheats that would take
    the file past OPL's limits are written switched off and named in the note."""
    _check_id(game_id)
    notes, master, rest = [], [], []
    try:
        items = [dict(c) for c in cheats]
    except (TypeError, ValueError):
        raise CheatError("The list of cheats is not in the expected form.") from None
    for c in items:
        codes = [p for p in _clean_codes(c.get("codes")) if p != ("00000000", "00000000")]
        if not codes:
            continue
        if c.get("master"):
            master += [p for p in codes if p not in master]
        else:
            rest.append({"name": c.get("name", ""), "codes": codes, "on": bool(c.get("on", True))})

    hooks = pairs = count = 0
    if master:
        flags = _hook_flags(master)
        if sum(flags) > MAX_HOOKS:
            kept, n = [], 0
            for p, hook in zip(master, flags):
                n += hook
                if not (hook and n > MAX_HOOKS):
                    kept.append(p)
            notes.append(f"OPL takes at most {MAX_HOOKS} master code lines; "
                         f"{_plural(sum(flags) - MAX_HOOKS, 'extra line')} left out.")
            master = kept
        hooks, pairs, count = sum(_hook_flags(master)), len(master), 1

    used, over, odd = {_name_key(MASTER_NAME)}, [], []
    for c in rest:
        name = _plain_name(c["name"])
        if _is_master_name(name):
            name = "Extra " + name
        c["name"] = _unique(name[:NAME_MAX], used)
        if not c["on"]:
            continue
        h = sum(_hook_flags(c["codes"]))
        n = len(c["codes"])
        if (count + 1 > MAX_CHEATS or hooks + h > MAX_HOOKS or pairs + n > MAX_PAIRS
                or (pairs - hooks) + (n - h) > MAX_CODE_LINES):
            c["on"] = False
            over.append(c["name"])
            continue
        count, hooks, pairs = count + 1, hooks + h, pairs + n
        if h or any(a == "00000000" for a, _v in c["codes"]):
            odd.append(c["name"])
    if over:
        shown = ", ".join(over[:5]) + (f" and {len(over) - 5} more" if len(over) > 5 else "")
        notes.append(f"OPL can load at most {MAX_CHEATS} cheats and {MAX_CODE_LINES} code lines for one game. "
                     f"{_plural(len(over), 'cheat')} left switched off to stay within that: {shown}.")
    if odd:
        notes.append("May not work in OPL (code lines it reads differently): " + ", ".join(odd[:5]) + ".")
    if any(c["on"] for c in rest) and not hooks:
        notes.append("There is no master code in this file; OPL will not apply the cheats without one.")

    path = cheat_path(root, game_id)
    try:
        with open(path, "rb") as f:
            old = f.read()
    except FileNotFoundError:
        old = None
    except OSError as e:
        raise CheatError(f"Could not read the cheat file for {game_id}. ({e})") from None

    if not master and not rest:
        new = None
    else:
        shown = _plain_name(title or game_id)
        lines = [f'"{shown[:NAME_MAX]} /ID {game_id}"']
        if old is not None:
            lines += [h[:250] for h in _parse_text(old.decode("latin-1"))[1]]
        lines.append(HEADER_NOTE)
        if master:
            lines += ["", MASTER_NAME] + [f"{a} {v}" for a, v in master]
        for c in rest:
            mark = "" if c["on"] else OFF_MARK + " "
            lines += ["", mark + c["name"]] + [f"{mark}{a} {v}" for a, v in c["codes"]]
        new = ("\n".join(lines) + "\n").encode("ascii", "replace")

    if new == old:
        return " ".join(notes)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        if new is not None:
            tmp = path + ".tmp"
            with open(tmp, "wb") as f:
                f.write(new)
        if old is not None:
            os.replace(path, path + ".old")
        if new is not None:
            os.replace(tmp, path)
    except OSError as e:
        raise CheatError(f"Could not write the cheat file for {game_id}. ({e})") from None
    return " ".join(notes)


def merge(existing, downloaded):
    """One list from the cheats already in the file and the ones on offer. Two cheats with the
    same code lines are the same cheat: the existing one (name, on/off) is kept. Cheats new to
    the file come after, switched off. All master codes are joined into one, first and on."""
    out, seen, master = [], set(), []
    for source, is_new in ((existing or [], False), (downloaded or [], True)):
        for c in source:
            codes = _clean_codes(c.get("codes"))
            if not codes:
                continue
            if c.get("master"):
                master += [p for p in codes if p not in master]
                continue
            key = tuple(codes)
            if key in seen:
                continue
            seen.add(key)
            out.append({"name": str(c.get("name", "")), "codes": codes, "master": False,
                        "on": False if is_new else bool(c.get("on", True))})
    if master:
        out.insert(0, {"name": MASTER_NAME, "codes": master, "master": True, "on": True})
    return out
