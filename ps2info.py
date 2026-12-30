"""Game knowledge for the PS2 Games Network Loader, from public lists:

  * the Redump list of known-good PS2 discs (region, languages, size, checksums)
      - a Language column, and a warning for games with no English
      - "is my copy good?" by comparing checksums
  * finding the same game twice in the library
  * a details panel: release date, genre, players, description (the database OPL
    itself downloads from) and reports from OPL's compatibility list
  * widescreen patches as OPL cheat files

Only game IDs are ever sent out, as part of the address of a public file.
"""

import hashlib
import http.client
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
import zlib

APP_DIR = os.path.dirname(os.path.abspath(sys.executable if getattr(sys, "frozen", False) else __file__))
AGENT = {"User-Agent": "PS2Loader"}

DISCS_URL = ("https://raw.githubusercontent.com/libretro/libretro-database/master/"
             "metadat/redump/Sony%20-%20PlayStation%202.dat")
DISCS_PATH = os.path.join(APP_DIR, "discs.json")
CHECKS_PATH = os.path.join(APP_DIR, "copychecks.json")
INFO_PATH = os.path.join(APP_DIR, "gameinfo.json")
INFO_URL = "https://raw.githubusercontent.com/Tom-Bruise/PS2-OPL-CFG-Database/HEAD/CFG_en/{id}.cfg"
COMPAT_TREE = "https://api.github.com/repos/ps2homebrew/Open-PS2-Loader-Compatibility-list/git/trees/HEAD?recursive=1"
COMPAT_URL = "https://raw.githubusercontent.com/ps2homebrew/Open-PS2-Loader-Compatibility-list/HEAD/{path}"
WIDE_URL = "https://raw.githubusercontent.com/PS2-Widescreen/OPL-Widescreen-Cheats/HEAD/CHT/{id}.cht"

GAME_ID_RE = re.compile(r"[A-Z]{4}_\d{3}\.\d{2}")

# language a disc is in when the list names none: the usual one for its region
REGION_LANGUAGE = {
    "USA": "English", "Europe": "English", "Australia": "English", "UK": "English", "Canada": "English",
    "World": "English", "Japan": "Japanese", "Korea": "Korean", "France": "French", "Germany": "German",
    "Spain": "Spanish", "Italy": "Italian", "Netherlands": "Dutch", "Sweden": "Swedish",
    "Russia": "Russian", "China": "Chinese", "Taiwan": "Chinese", "Portugal": "Portuguese",
    "Brazil": "Portuguese", "Poland": "Polish", "Greece": "Greek", "Finland": "Finnish",
    "Denmark": "Danish", "Norway": "Norwegian", "Asia": "English",
}
# what the first letters of a game ID say, when the game is not in the list
PREFIX_REGION = {"SLUS": "USA", "SCUS": "USA", "SLES": "Europe", "SCES": "Europe", "SCED": "Europe",
                 "SLED": "Europe", "SLPM": "Japan", "SLPS": "Japan", "SCPS": "Japan", "SCAJ": "Asia",
                 "SLAJ": "Asia", "SLKA": "Korea", "SCKA": "Korea", "SCCS": "China"}


class InfoError(Exception):
    pass


def _get(url, timeout=30):
    req = urllib.request.Request(url, headers=AGENT)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read()
    except http.client.HTTPException as e:              # e.g. the download was cut off mid-way
        raise OSError(f"the download did not finish ({e})") from e


def _load(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _save(path, data):
    try:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(tmp, path)
    except OSError:
        pass


# --------------------------------------------------------------------------
# the list of known discs
# --------------------------------------------------------------------------
_discs = {"db": None}


def parse_discs(text):
    """Turn the list (clrmamepro text) into
    {'serial': {game id: [[name, region, language, size, crc, sha1], ...]}}."""
    serials = {}
    entry = re.compile(r'^game \($(.*?)^\)$', re.M | re.S)
    field = lambda body, key: (re.search(rf'^\s*{key} "([^"]*)"', body, re.M) or [None, ""])[1]
    for m in entry.finditer(text):
        body = m.group(1)
        sm = re.match(r"^([A-Z]{4})-(\d{3})(\d{2})$", field(body, "serial"))
        rom = re.search(r'size (\d+) crc ([0-9A-Fa-f]{8}) md5 [0-9A-Fa-f]+ sha1 ([0-9A-Fa-f]{40})', body)
        if not sm or not rom:
            continue
        gid = f"{sm.group(1)}_{sm.group(2)}.{sm.group(3)}"
        row = [field(body, "name"), field(body, "region"), field(body, "language"),
               int(rom.group(1)), rom.group(2).upper(), rom.group(3).upper()]
        if row not in serials.setdefault(gid, []):
            serials[gid].append(row)
    return {"serial": serials}


def load_discs(download=False):
    """The disc list, kept in discs.json beside the program. Downloaded (4 MB) only
    when download=True and there is no saved copy."""
    if _discs["db"] is None:
        saved = _load(DISCS_PATH, None)
        if saved and "serial" in saved:
            _discs["db"] = saved
    if _discs["db"] is None and download:
        db = parse_discs(_get(DISCS_URL, 120).decode("utf-8", "replace"))
        if len(db["serial"]) < 3000:
            raise InfoError("the disc list could not be read")
        _discs["db"] = db
        _save(DISCS_PATH, db)
    return _discs["db"] or {"serial": {}}


def region_of(game_id, db=None):
    rows = (db or load_discs())["serial"].get(game_id)
    if rows:
        return rows[0][1].split(" / ")[0].split(",")[0].strip() or "?"
    return PREFIX_REGION.get(game_id[:4], "?")


def languages_of(game_id, db=None, name=None):
    """Languages of a game as a list, or None when unknown. With name (the exact
    disc name of a verified copy) that disc is used; otherwise the first listed."""
    rows = (db or load_discs())["serial"].get(game_id)
    if not rows:
        return None
    row = next((r for r in rows if r[0] == name), rows[0])
    if row[2]:
        return [p.strip() for p in row[2].split("/") if p.strip()]
    first = row[1].split(" / ")[0].split(",")[0].strip()
    lang = REGION_LANGUAGE.get(first)
    return [lang] if lang else None


def language_text(langs):
    """Short text for the list: 'English', 'English +4', 'NO English (Spanish, ...)'."""
    if not langs:
        return ""
    if "English" in langs:
        return "English" if len(langs) == 1 else f"English +{len(langs) - 1}"
    return "NO English: " + ", ".join(langs)


def has_english(langs):
    return None if not langs else "English" in langs


# --------------------------------------------------------------------------
# is this copy good?
# --------------------------------------------------------------------------
_checks = {"db": None}


def _checks_db():
    if _checks["db"] is None:
        _checks["db"] = _load(CHECKS_PATH, {})
    return _checks["db"]


def _file_key(path):
    st = os.stat(path)
    return f"{st.st_size}:{st.st_mtime_ns}"


def saved_check(game_id, path):
    """Result of an earlier check of this exact file, or None."""
    try:
        hit = _checks_db().get(game_id)
        return hit if hit and hit.get("file") == _file_key(path) else None
    except OSError:
        return None


def _cd_as_iso(rows, size):
    """True when the list has this game only as raw CD images (2352 bytes a sector) and the
    file is the size of the same disc as a plain .iso (2048 bytes a sector; a few seconds
    of empty sectors at the end may be missing)."""
    if not rows or size % 2048 or size >= 800 * 2**20:
        return False
    raw = [r[3] for r in rows if r[3] % 2352 == 0 and r[3] % 2048]
    return len(raw) == len(rows) and any(0 <= n // 2352 - size // 2048 <= 300 for n in raw)


def check_copy(game_id, path, on_progress=None, cancel=None, db=None):
    """Compare a game file with the list of known-good discs.

    Returns {'result': 'good' | 'differs' | 'unlisted' | 'compressed' | 'cd', 'name': exact disc
    name when good, 'text': words for the user}. Returns None when cancelled.
    'cd' is a CD game kept as a normal .iso: the list only has the checksums of CD games
    in the "raw" form (2352 bytes a sector), which an .iso (2048) can never match, so
    nothing can be said about the copy either way."""
    db = db or load_discs()
    if path.lower().endswith(".zso"):
        return {"result": "compressed", "name": "", "text": "compressed - decompress to check"}
    rows = db["serial"].get(game_id, [])
    size = os.path.getsize(path)
    crc, sha, done = 0, hashlib.sha1(), 0
    with open(path, "rb") as f:
        while True:
            if cancel is not None and cancel.is_set():
                return None
            buf = f.read(4 << 20)
            if not buf:
                break
            crc = zlib.crc32(buf, crc)
            sha.update(buf)
            done += len(buf)
            if on_progress:
                on_progress(done * 100 / max(size, 1))
    crc_hex, sha_hex = f"{crc & 0xFFFFFFFF:08X}", sha.hexdigest().upper()
    match = next((r for r in rows if r[3] == size and r[4] == crc_hex and r[5] == sha_hex), None)
    if match is None:                                   # right disc filed under another ID?
        for other in db["serial"].values():
            match = next((r for r in other if r[3] == size and r[4] == crc_hex and r[5] == sha_hex), None)
            if match:
                break
    if match:
        out = {"result": "good", "name": match[0], "text": "Good copy"}
    elif _cd_as_iso(rows, size):
        out = {"result": "cd", "name": "", "text": "CD game - cannot be checked this way"}
    elif rows:
        sizes = sorted({r[3] for r in rows})
        why = ("the size is different" if size not in sizes else "same size, different contents")
        out = {"result": "differs", "name": "",
               "text": f"Not the known disc ({why})"}
    else:
        out = {"result": "unlisted", "name": "", "text": "Not in the list"}
    out.update(file=_file_key(path), crc=crc_hex, sha1=sha_hex, when=time.strftime("%Y-%m-%d %H:%M"))
    _checks_db()[game_id] = out
    _save(CHECKS_PATH, _checks_db())
    return out


# --------------------------------------------------------------------------
# the same game twice
# --------------------------------------------------------------------------
def _base_name(text):
    disc = re.search(r"[\(\[]\s*dis[ck]\s*([0-9a-z]+)\s*[\)\]]", text, re.I)
    t = re.sub(r"\s*[\(\[][^\)\]]*[\)\]]", "", text).lower()
    t = re.sub(r"^(the|a) ", "", t)
    t = re.sub(r"[^a-z0-9]+", "", t)
    # disc 1 and disc 2 of one game are different discs, not the same game twice
    return t + (" disc " + disc.group(1).lower() if t and disc else "")


def find_duplicates(games, db=None):
    """Groups of library games that are the same game: same ID, or the same title
    under different IDs (other region / language). Each game dict gains 'frees':
    the disk space removing it would really give back."""
    db = db or load_discs()
    groups = {}
    for g in games:
        rows = db["serial"].get(g["id"])
        key = _base_name(rows[0][0]) if rows else _base_name(g["title"])
        if not key:
            continue
        groups.setdefault(key, []).append(g)
    by_id = {}
    for g in games:
        by_id.setdefault(g["id"], []).append(g)
    out, seen = [], set()
    for members in list(groups.values()) + [m for m in by_id.values() if m[0]["id"] != "?"]:
        paths = tuple(sorted(m["path"] for m in members))
        if len(members) < 2 or paths in seen:
            continue
        if any(set(paths) <= set(s) for s in seen):
            continue
        seen.add(paths)
        for m in members:
            try:
                m["frees"] = m["size"] if os.stat(m["path"]).st_nlink == 1 else 0
            except OSError:
                m["frees"] = 0
        out.append(sorted(members, key=lambda m: m["title"].lower()))
    return sorted(out, key=lambda grp: grp[0]["title"].lower())


# --------------------------------------------------------------------------
# details panel
# --------------------------------------------------------------------------
_info = {"db": None}


def _info_db():
    if _info["db"] is None:
        db = _load(INFO_PATH, {})
        if not isinstance(db, dict):
            db = {}
        # an entry whose compatibility part could not be asked is not kept: ask again
        _info["db"] = {k: v for k, v in db.items()
                       if k == "_compat" or (isinstance(v, dict) and v.get("opl") is not None)}
    return _info["db"]


def cached_info(game_id):
    return _info_db().get(game_id)


def _compat_index():
    """Game ID -> file in OPL's compatibility list (refreshed weekly). When the list cannot
    be asked for, the last one saved is used for as long as it takes."""
    db = _info_db()
    idx = db.get("_compat")
    if not isinstance(idx, dict) or not isinstance(idx.get("files"), dict):
        idx = None
    if idx is None or time.time() - float(idx.get("at") or 0) > 7 * 86400:
        try:
            answer = json.loads(_get(COMPAT_TREE).decode("utf-8", "replace"))
            tree = answer.get("tree") if isinstance(answer, dict) else None
            if not isinstance(tree, list):
                raise ValueError("not a list of files")
            files = {}
            for item in tree:
                path = str(item.get("path", "")) if isinstance(item, dict) else ""
                m = re.match(r"^List/[^/]+/([A-Z]{4}_\d{3}\.\d{2})\.md$", path)
                if m:
                    files[m.group(1)] = path
            if not files:
                raise ValueError("an empty list of files")
            idx = db["_compat"] = {"at": time.time(), "files": files}
        except (OSError, ValueError):
            if idx is None:
                raise
    return idx["files"]


def _compat_reports(game_id):
    path = _compat_index().get(game_id)
    if not path:
        return []
    text = _get(COMPAT_URL.format(path=path)).decode("utf-8", "replace")
    if text.lstrip()[:1] == "<":                        # a web page (log-in, proxy), not the list
        raise ValueError("not a compatibility report")
    reports = []
    for line in text.splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        # Media | Image format | Loader | Device | modes | VMC | IGR | PADEMU | GSM | Compatible | Tester | Console | Notes
        if len(cells) >= 12 and line.lstrip().startswith("|") and not cells[0].startswith("-"):
            reports.append({"format": cells[1], "loader": cells[2], "device": cells[3],
                            "modes": cells[4], "result": cells[9], "console": cells[11],
                            "notes": cells[12] if len(cells) > 12 else ""})
    return reports


def fetch_info(game_id, refresh=False):
    """Details for one game (cached in gameinfo.json): title, release, genre, players,
    developer, description, video; plus 'opl': reports from OPL's compatibility list."""
    db = _info_db()
    if not refresh and isinstance(db.get(game_id), dict) and db[game_id].get("opl") is not None:
        return db[game_id]
    info = {}
    try:
        text = _get(INFO_URL.format(id=game_id)).decode("utf-8", "replace")
        if text.lstrip()[:1] == "<":                    # a web page (log-in, proxy), not the details file
            raise OSError("the answer was a web page, not the game's details")
        for line in text.splitlines():
            if "=" in line:
                key, value = line.split("=", 1)
                info[key.strip()] = value.strip()
    except urllib.error.HTTPError as e:
        if e.code != 404:
            raise
    out = {"title": info.get("Title", ""), "release": info.get("Release", ""),
           "genre": info.get("Genre", ""), "players": info.get("PlayersText", ""),
           "developer": info.get("Developer", ""), "description": info.get("Description", ""),
           "video": info.get("VmodeText", ""), "rating": info.get("RatingText", "")}
    try:
        out["opl"] = _compat_reports(game_id)
    except (OSError, ValueError):
        out["opl"] = None                               # could not ask; say so rather than "none"
    db[game_id] = out                                   # for this run; a failed "opl" is not written to disk
    _save(INFO_PATH, {k: v for k, v in db.items() if k == "_compat" or v.get("opl") is not None})
    return out


def release_text(release):
    """'09-13-2005' (month-day-year) -> '13 Sep 2005'."""
    m = re.match(r"^(\d{2})-(\d{2})-(\d{4})$", release or "")
    if not m:
        return release or ""
    months = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()
    month = int(m.group(1))
    return f"{int(m.group(2))} {months[month - 1]} {m.group(3)}" if 1 <= month <= 12 else release


def info_text(game_id, title, info, check=None, db=None):
    """The words for the details panel."""
    db = db or load_discs()
    langs = languages_of(game_id, db, (check or {}).get("name") or None)
    lines = [title, game_id, ""]
    add = lambda label, value: lines.append(f"{label}: {value}") if value else None
    add("Region", region_of(game_id, db))
    add("Languages", ", ".join(langs) if langs else "")
    if info:
        add("Released", release_text(info.get("release")))
        add("Genre", info.get("genre"))
        add("Players", info.get("players"))
        add("Made by", info.get("developer"))
        add("Video", info.get("video"))
    if check:
        add("Copy check", check["text"] + (f" ({check['name']})" if check.get("name") else ""))
    if info is None:
        lines += ["", "(looking up details...)"]
        return "\n".join(lines)
    if info.get("description"):
        lines += ["", info["description"]]
    lines.append("")
    reports = info.get("opl")
    if reports is None:
        lines.append("OPL compatibility list: could not be reached.")
    elif not reports:
        lines.append("OPL compatibility list: nobody has reported on this game yet. "
                     "(The list is small; most games work.)")
    else:
        lines.append("OPL compatibility reports:")
        for r in reports[:6]:
            modes = f", modes {r['modes']}" if r["modes"] not in ("", "0", "-", "None", "none") else ""
            lines.append(f"- {r['result']}: {r['format']} from {r['device']}, {r['loader']}{modes}")
            if r["notes"]:
                lines.append(f"  {r['notes'][:300]}")
    return "\n".join(lines)


# --------------------------------------------------------------------------
# widescreen patches (OPL cheat files)
# --------------------------------------------------------------------------
def cheat_path(root, game_id):
    return os.path.join(root, "CHT", f"{game_id}.cht")


def cheat_summary(root, game_id):
    """What the game's cheat file is: '' (none), or a short description."""
    try:
        with open(cheat_path(root, game_id), "r", encoding="latin-1") as f:
            text = f.read()
    except OSError:
        return ""
    codes = len(re.findall(r"^[0-9A-Fa-f]{8} [0-9A-Fa-f]{8}", text, re.M))
    kind = "widescreen patch" if re.search(r"wide ?screen|16:9", text, re.I) else "cheat file"
    master = "" if re.search(r"^Mastercode", text, re.M | re.I) else ", no master code - may not work"
    return f"{kind}, {codes} code line(s){master}"


def fetch_widescreen(root, game_id):
    """Download the widescreen patch for one game into CHT\\<ID>.cht.
    Returns 'added', 'have' or 'missing'. Cheats already in the game's cheat file are kept:
    the patch is added to them, switched on. The file as it was is kept as .old."""
    try:
        data = _get(WIDE_URL.format(id=game_id))
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return "missing"
        raise
    if not re.search(rb"^[0-9A-Fa-f]{8} [0-9A-Fa-f]{8}", data, re.M):
        return "missing"
    path = cheat_path(root, game_id)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    old = None
    if os.path.exists(path):
        with open(path, "rb") as f:
            old = f.read()
        if old == data:
            return "have"
    import ps2cheats                                    # (ps2cheats only imports this module inside its functions)
    have = ps2cheats._parse_text(old.decode("latin-1"))[0] if old else []
    if not have:                                        # no cheats to keep: the patch file as it is
        with open(path + ".tmp", "wb") as f:
            f.write(data)
        if old is not None:
            os.replace(path, path + ".old")
        os.replace(path + ".tmp", path)
        return "added"
    try:
        patch = ps2cheats._parse_text(data.decode("latin-1"))[0]
        wanted = {tuple(c["codes"]) for c in patch if not c["master"]}
        hooks = [p for c in patch if c["master"] for p in c["codes"]]
        mine = {tuple(c["codes"]): c for c in have if not c["master"]}
        my_hooks = [p for c in have if c["master"] for p in c["codes"]]
        if all(k in mine and mine[k]["on"] for k in wanted) and all(p in my_hooks for p in hooks):
            return "have"
        merged = ps2cheats.merge(have, patch)
        for c in merged:
            if tuple(c["codes"]) in wanted:
                c["on"] = True                          # the patch was asked for: switch it on
        m = re.match(r'\s*"([^"\n]*?)\s*(?:/ID[^"\n]*)?"', data.decode("latin-1"))
        ps2cheats.write_file(root, game_id, (m.group(1) if m else "") or game_id, merged)
    except ps2cheats.CheatError as e:
        raise OSError(str(e)) from e
    return "added"
