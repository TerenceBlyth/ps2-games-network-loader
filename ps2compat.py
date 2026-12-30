"""Fixes for games that won't start: which OPL compatibility modes a game is
reported to need, from public lists.

Where the advice comes from (checked December 2026)
  1. OPL's own compatibility list, the one ps2info.py already reads:
     https://github.com/ps2homebrew/Open-PS2-Loader-Compatibility-list  (MIT licence)
     One small file per game ID, a table of test reports:
     Media | Image format | Loader | Device | required modes | VMC | IGR | PADEMU |
     GSM | Compatible | Tester | Console | Notes
     (VMC/IGR/PADEMU/GSM say whether that feature WORKED in the test.)
     It is SMALL: 69 games, 88 reports, last changed December 2022, and nearly all
     reports are for USB or internal hard disk - one single report is for network.
  2. An older list, used only when the first has nothing for the exact game ID:
     https://github.com/VTSTech/PS2-OPL-CFG  (GPL-3.0; one CFG file per game ID)
     It holds the "$Compatibility" numbers of the old OPL-CL site (the list OPL's
     README still points to; its data is dated 2015). 145 games have a number.
     There are no details (device, OPL version, notes), and in OPL versions of
     that time Mode 1 and Mode 5 did something different, so it is passed on as
     a hint ("sure": False), never as a fact.

Most PS2 games are in neither list. lookup() then says so and suggestions()
gives the general things to try.

What the modes are (OPL source, include/iosupport.h and lng_tmpl/_base.yml; the
same names in v1.0.0, v1.1.0 and the 1.2.0 betas):
    Mode 1 Accurate Reads, Mode 2 Synchronous Mode, Mode 3 Unhook Syscalls,
    Mode 4 Skip Videos, Mode 5 Emulate DVD-DL, Mode 6 Disable IGR.
    $Compatibility in CFG\\<ID>.cfg is a bit mask: Mode n is bit n-1 (1,2,4,8,16,32).

Only game IDs are sent out, as part of the address of a public file.
Everything downloaded is kept in the folder "compatcache" beside the program.
"""
import http.client
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

APP_DIR = os.path.dirname(os.path.abspath(sys.executable if getattr(sys, "frozen", False) else __file__))
CACHE_DIR = os.path.join(APP_DIR, "compatcache")

LIST_NAME = "OPL compatibility list"
LIST_PAGE = "https://github.com/ps2homebrew/Open-PS2-Loader-Compatibility-list"
LIST_TREE = "https://api.github.com/repos/ps2homebrew/Open-PS2-Loader-Compatibility-list/git/trees/HEAD?recursive=1"
LIST_URL = "https://raw.githubusercontent.com/ps2homebrew/Open-PS2-Loader-Compatibility-list/HEAD/{path}"
OLD_NAME = "older OPL-CL list (about 2015)"
OLD_PAGE = "https://github.com/VTSTech/PS2-OPL-CFG"
OLD_URL = "https://raw.githubusercontent.com/VTSTech/PS2-OPL-CFG/master/CFG/{id}.cfg"

INDEX_FILE = "index.json"
OLD_FILE = "older.json"
INDEX_DAYS = 30                 # the list has not changed since 2022; look again monthly
MAX_BYTES = 200_000             # no file in either list is anywhere near this

# (number, OPL's name, what it does in plain words)
MODES = (
    (1, "Accurate Reads", "reads the game at the speed of a real disc drive, for games that go wrong "
                          "when the data arrives too fast"),
    (2, "Synchronous Mode", "reads data the moment the game asks for it instead of in the background; "
                            "some games need this because of how they were written"),
    (3, "Unhook Syscalls", "OPL gets out of the game's memory once the game is running; "
                           "cheats and GSM cannot be used with it"),
    (4, "Skip Videos", "skips the game's video clips, for games that freeze on a video "
                       "(you will not see those videos)"),
    (5, "Emulate DVD-DL", "for copies of dual-layer discs (the very big games)"),
    (6, "Disable IGR", "turns off the button combination that returns to OPL, "
                       "which upsets some games"),
)
MODE_NAMES = {n: name for n, name, _what in MODES}

_GAME_ID_RE = re.compile(r"^[A-Z]{4}_\d{3}\.\d{2}$")
_LIST_PATH_RE = re.compile(r"^List/[^/]+/([A-Z]{4}_\d{3}\.\d{2})\.md$")
_ROMAN = {"ii": "2", "iii": "3", "iv": "4", "v": "5", "vi": "6", "vii": "7", "viii": "8", "ix": "9"}

_mem = {}                       # what has been read this run


class CompatError(Exception):
    pass


# --------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------
def _fetch(url, timeout=30):
    """Download one URL. Uses the main program's downloader when it is there."""
    try:
        try:
            import ps2info
            data = ps2info._get(url, timeout)
        except ImportError:
            req = urllib.request.Request(url, headers={"User-Agent": "PS2Loader"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                data = r.read(MAX_BYTES + 1)
    except http.client.HTTPException as e:             # e.g. the download was cut off mid-way
        raise OSError(f"the download did not finish ({e})") from e
    if len(data) > MAX_BYTES:
        raise ValueError("file too large")
    return data


def _load_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, type(default)) else default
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


def _check_id(game_id):
    if not isinstance(game_id, str) or not _GAME_ID_RE.match(game_id):
        raise CompatError(f"'{str(game_id)[:40]}' is not a PS2 game ID (expected something like SLUS_203.12).")


def _plain(text, limit=400):
    """Text from a download made safe to show: one line, no mark-up, not too long."""
    text = re.sub(r"<[^>]*>", " ", str(text))
    text = "".join(c if c.isprintable() else " " for c in text).replace("`", "")
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit].rstrip() + "..."


def modes_of(mask):
    """$Compatibility number -> [mode numbers 1..6]."""
    try:
        mask = int(mask)
    except (TypeError, ValueError):
        return []
    return [n for n in range(1, 7) if mask & (1 << (n - 1))]


def mask_of(modes):
    """[mode numbers] -> $Compatibility number."""
    return sum(1 << (n - 1) for n in set(modes) if isinstance(n, int) and 1 <= n <= 6)


def mode_text(modes):
    """[2, 6] -> 'Mode 2 + Mode 6'."""
    return " + ".join(f"Mode {n}" for n in sorted(set(modes))) or "no special modes"


def _device(text):
    """One of SMB, HDD, USB, MX4SIO, ILINK, or '' - from a report or from the caller."""
    t = str(text or "").strip().upper()
    if t in ("SMB", "ETH", "NET", "NETWORK", "LAN"):
        return "SMB"
    if t in ("HDD", "HD", "APA", "HDL"):
        return "HDD"
    if t in ("USB", "MASS", "BDM"):
        return "USB"
    return t if t in ("MX4SIO", "ILINK") else ""


def _device_words(dev):
    return {"SMB": "the network", "HDD": "an internal hard disk", "USB": "a USB drive",
            "MX4SIO": "an SD card (MX4SIO)", "ILINK": "iLink"}.get(dev, "an unknown device")


def _title_key(title):
    """'Kingdom Hearts (USA) (En,Fr)' and 'KINGDOM HEARTS' give the same key."""
    t = re.sub(r"\([^)]*\)|\[[^\]]*\]", " ", str(title or "").lower())
    t = t.replace("&", " and ").replace("'", "")
    words = [_ROMAN.get(w, w) for w in re.findall(r"[a-z0-9]+", t)]
    words = [w for w in words if w not in ("the", "a", "an")]
    return " ".join(words)


# --------------------------------------------------------------------------
# the OPL compatibility list
# --------------------------------------------------------------------------
def _fetch_index(refresh):
    """Game ID -> file in the list, asked through ps2info so it is not fetched twice."""
    try:
        import ps2info
    except ImportError:
        ps2info = None
    if ps2info is not None and hasattr(ps2info, "_compat_index"):
        db = ps2info._info_db()
        kept = db.pop("_compat", None) if refresh else None
        try:
            return dict(ps2info._compat_index())
        except Exception:
            if kept is not None:
                db["_compat"] = kept
            raise
    tree = json.loads(_fetch(LIST_TREE).decode("utf-8", "replace")).get("tree", [])
    files = {}
    for item in tree:
        m = _LIST_PATH_RE.match(str(item.get("path", "")))
        if m:
            files[m.group(1)] = item["path"]
    return files


def _index(refresh=False):
    if "index" in _mem and not refresh:
        return _mem["index"]
    path = os.path.join(CACHE_DIR, INDEX_FILE)
    saved = _load_json(path, {})
    files = saved.get("files") if isinstance(saved.get("files"), dict) else None
    fresh = files is not None and time.time() - float(saved.get("at") or 0) < INDEX_DAYS * 86400
    if refresh or not fresh:
        try:
            got = _fetch_index(refresh)
            got = {k: v for k, v in got.items()
                   if isinstance(k, str) and isinstance(v, str) and _LIST_PATH_RE.match(v)}
            if not got:
                raise ValueError("empty list")
            files = got
            _save_json(path, {"at": time.time(), "files": files})
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            if files is None:
                raise CompatError("The OPL compatibility list could not be downloaded. "
                                  "Check the internet connection and try again.") from None
    _mem["index"] = files
    return files


def _report_text(game_id, path, refresh):
    cache = os.path.join(CACHE_DIR, game_id + ".md")
    if not refresh:
        try:
            with open(cache, "r", encoding="utf-8") as f:
                return f.read()
        except OSError:
            pass
    try:
        text = _fetch(LIST_URL.format(path=path)).decode("utf-8", "replace")
    except (OSError, ValueError):
        try:                                   # asked to refresh but offline: the saved copy will do
            with open(cache, "r", encoding="utf-8") as f:
                return f.read()
        except OSError:
            raise CompatError(f"The compatibility reports for {game_id} could not be downloaded. "
                              "Check the internet connection and try again.") from None
    try:
        os.makedirs(CACHE_DIR, exist_ok=True)
        with open(cache + ".tmp", "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(cache + ".tmp", cache)
    except OSError:
        pass
    return text


def _works(text):
    t = " ".join(str(text).lower().split())
    if t == "working":
        return "yes"
    if t in ("working with issues", "barely working"):
        return "partly"
    if t.startswith(("imposible", "impossible", "doesn't", "doesnt", "does not", "not working", "no")):
        return "no"
    return "unknown"


def _loader_rank(text):
    """A number that is higher for a newer OPL: the beta revision when one is named."""
    revs = [int(n) for n in re.findall(r"(?<![\d.])(\d{4})(?![\d.])", text) if 1000 <= int(n) <= 9999]
    if revs:
        return max(revs)
    for version, rank in (("1.2.0", 1890), ("1.1.0", 1700), ("1.0.0", 1500)):
        if version in text:
            return rank
    return 0


def parse_reports(text):
    """The report table of one game's file -> (title, [report dicts])."""
    title, reports = "", []
    for line in str(text).splitlines():
        line = line.strip()
        if line.startswith("# ") and not title:
            title = _plain(line[2:].split(" - ", 1)[-1], 120)
            continue
        if not line.startswith("|"):
            continue
        cells = [c.strip() for c in line.strip("|").split("|")]
        if len(cells) < 12 or cells[0].startswith("-") or cells[0].lower() == "media":
            continue
        yes = lambda c: c.strip().upper() == "YES"
        modes = []
        if re.fullmatch(r"[\d,;/+ ]*", cells[4]):          # numbers only; anything wordy is left alone
            modes = sorted({int(d) for d in re.findall(r"\d+", cells[4]) if 1 <= int(d) <= 6})
        loader = _plain(cells[2], 80)
        reports.append({
            "media": _plain(cells[0], 20), "format": _plain(cells[1], 20), "loader": loader,
            "device": _device(cells[3]) or _plain(cells[3], 20).upper(),
            "modes": modes, "works": _works(cells[9]), "result": _plain(cells[9], 40),
            "vmc": yes(cells[5]), "igr": yes(cells[6]), "pademu": yes(cells[7]), "gsm": yes(cells[8]),
            "console": _plain(cells[11], 60),
            "notes": _plain(" | ".join(cells[12:])) if len(cells) > 12 else "",
            "rank": _loader_rank(loader),
        })
    return title, reports


def _best(reports, device):
    """The one report to go by: one that worked, from the same kind of device,
    a plain ISO rather than a compressed one, the newest OPL."""
    good = [r for r in reports if r["works"] in ("yes", "partly")]
    if not good:
        return None

    def score(r):
        return (r["device"] == device, r["works"] == "yes", "ZSO" not in r["format"].upper(),
                r["rank"], -len(r["modes"]))
    return max(good, key=score)


def _from_reports(reports, device):
    """Turn a game's reports into one recommendation (the part of the result that
    depends on the reports)."""
    best = _best(reports, device)
    out = {"modes": [], "mask": 0, "works": "unknown", "device": "", "notes": "",
           "same_device": False, "others": [], "tried": [], "broken": [], "report": None}
    if best is None:
        bad = [r for r in reports if r["works"] == "no"]
        if bad:
            worst = max(bad, key=lambda r: (r["device"] == device, r["rank"]))
            out.update(works="no", device=worst["device"], notes=worst["notes"],
                       same_device=worst["device"] == device, tried=worst["modes"], report=worst)
        elif reports:
            out.update(device=reports[0]["device"], notes=reports[0]["notes"], report=reports[0])
        return out
    out.update(modes=best["modes"], mask=mask_of(best["modes"]), works=best["works"],
               device=best["device"], notes=best["notes"], same_device=best["device"] == device,
               report=best,
               broken=[name for key, name in (("vmc", "VMC (virtual memory card)"), ("igr", "IGR (reset to OPL)"),
                                              ("pademu", "PADEMU (other controllers)"), ("gsm", "GSM (forced video mode)"))
                       if not best[key]])
    seen = {tuple(best["modes"])}
    for r in sorted(reports, key=lambda r: (r["works"] != "yes", -r["rank"])):
        if r["works"] in ("yes", "partly") and tuple(r["modes"]) not in seen:
            seen.add(tuple(r["modes"]))
            out["others"].append({"modes": r["modes"], "mask": mask_of(r["modes"]), "device": r["device"],
                                  "format": r["format"], "loader": r["loader"], "works": r["works"],
                                  "notes": r["notes"]})
    return out


def _same_game(game_id, title, files):
    """Other releases of the same game that ARE in the list, by title: [game IDs]."""
    names = {}
    try:
        import ps2info
        serial = ps2info.load_discs().get("serial", {})
    except Exception:
        serial = {}

    def keys_of(gid):
        return {_title_key(row[0]) for row in serial.get(gid, []) if row and row[0]} - {""}

    want = keys_of(game_id) | ({_title_key(title)} if title else set())
    want.discard("")
    if not want:
        return []
    found = []
    for gid in sorted(files):
        if gid == game_id:
            continue
        keys = keys_of(gid)
        cached = _mem.get("titles", {}).get(gid)
        if cached:
            keys.add(_title_key(cached))
        if keys & want:
            found.append(gid)
    # the nearest release first: same publisher letters, then same region letter
    found.sort(key=lambda g: (g[:4] != game_id[:4], g[2] != game_id[2], g))
    return found


# --------------------------------------------------------------------------
# the older list
# --------------------------------------------------------------------------
def _older_mask(game_id, refresh):
    """$Compatibility from the older list: a number (0 = nothing listed), or None
    when it could not be asked."""
    path = os.path.join(CACHE_DIR, OLD_FILE)
    if "older" not in _mem:
        _mem["older"] = _load_json(path, {})
    saved = _mem["older"]
    if game_id in saved and not refresh and isinstance(saved[game_id], int):
        return saved[game_id]
    mask = 0
    try:
        text = _fetch(OLD_URL.format(id=game_id)).decode("utf-8", "replace")
        for line in text.splitlines():
            key, _eq, value = line.partition("=")
            if key.strip() == "$Compatibility" and value.strip().isdigit() and len(value.strip()) < 6:
                mask = int(value.strip())
    except urllib.error.HTTPError as e:
        if e.code != 404:
            return saved.get(game_id) if isinstance(saved.get(game_id), int) else None
    except (OSError, ValueError):
        return saved.get(game_id) if isinstance(saved.get(game_id), int) else None
    saved[game_id] = mask
    _save_json(path, saved)
    return mask


# --------------------------------------------------------------------------
# the question itself
# --------------------------------------------------------------------------
def lookup(game_id, title=None, refresh=False, device="SMB"):
    """What the public lists say this game needs.

    device: how the game is loaded here - "SMB" (network, the default), "HDD" or "USB".
    Reports made with the same device are preferred.

    Returns a dict:
      found    True when a list has something for this game
      modes    [mode numbers 1..6] to switch on ([] = none needed / nothing known)
      mask     the same as a $Compatibility number
      works    "yes" / "partly" / "no" / "unknown" - what the tester reported
      notes    the tester's own words, plain text
      device   the device the report was made with: "SMB", "HDD", "USB", "MX4SIO", ""
      same_device  True when that is the device asked about
      source   where it came from
      exact    True: this very game ID.  False: another release of the same game
      sure     True: a detailed report from the OPL list.  False: only the older
               list's bare number - a hint to try, not a fact
      id, title    the game ID and title the advice was filed under
      report   the report used (dict) or None;  reports: every report for the game
      others   other working set-ups people reported: [{"modes", "mask", "device", ...}]
      tried    modes a tester had on when it did NOT work (works == "no")
      broken   features reported not working in this game (VMC, IGR, PADEMU, GSM)
      complete False when the older list could not be asked (offline)
    Raises CompatError when nothing can be said because the list cannot be reached.
    """
    _check_id(game_id)
    device = _device(device) or "SMB"
    files = _index(refresh)
    result = {"found": False, "modes": [], "mask": 0, "notes": "", "works": "unknown", "device": "",
              "same_device": False, "source": LIST_NAME, "exact": False, "sure": True,
              "id": game_id, "title": _plain(title or "", 120), "asked_id": game_id,
              "asked_device": device, "report": None, "reports": [], "others": [], "tried": [],
              "broken": [], "complete": True}

    candidates = [game_id] if game_id in files else []
    candidates += _same_game(game_id, title, files)
    for gid in candidates:
        try:
            list_title, reports = parse_reports(_report_text(gid, files[gid], refresh))
        except CompatError:
            if gid == game_id:
                raise
            continue
        if list_title:
            _mem.setdefault("titles", {})[gid] = list_title
        if not reports:
            continue
        result.update(_from_reports(reports, device))
        result.update(found=True, exact=gid == game_id, id=gid, reports=reports,
                      title=list_title or result["title"], source=f"{LIST_NAME} ({LIST_PAGE})")
        return result

    old = _older_mask(game_id, refresh)
    if old is None:
        result["complete"] = False
    elif modes_of(old):
        modes = modes_of(old)
        result.update(found=True, exact=True, sure=False, modes=modes, mask=mask_of(modes),
                      source=f"{OLD_NAME} ({OLD_PAGE})",
                      notes="From an older list with no details: it does not say which device or "
                            "which OPL version it was tested with.")
    return result


def describe(result):
    """A few short lines for a message box."""
    r = result
    gid = r.get("asked_id") or r.get("id") or "This game"
    lines = []
    if not r.get("found"):
        lines.append(f"{gid} is not in the compatibility lists.")
        lines.append("That is normal: the lists are small, and most games need no special settings.")
        if not r.get("complete", True):
            lines.append("(The older list could not be reached, so only the main list was checked.)")
        lines.append("There are still general things worth trying.")
        return "\n".join(lines)

    modes = r.get("modes") or []
    if not r.get("sure", True):
        lines.append(f"An older list (about 2015) suggests {mode_text(modes)} for {gid}.")
        hint = "This is only a hint: the list gives no details"
        if 1 in modes or 5 in modes:
            hint += ", and Mode 1 and Mode 5 worked differently in OPL back then"
        lines.append(hint + ". It is safe to try and easy to undo.")
    else:
        if not r.get("exact"):
            lines.append(f"There is no report for {gid} itself. This is for another release of "
                         f"the same game ({r.get('id')}), so it may not carry over exactly.")
        rep = r.get("report") or {}
        where = f"loaded from {_device_words(r.get('device'))}"
        if rep.get("loader"):
            where += f", OPL {rep['loader']}" if not rep["loader"].upper().startswith("OPL") else f", {rep['loader']}"
        if r.get("works") == "no":
            lines.append(f"Bad news: a tester could not get this game to play ({where}).")
            if r.get("tried"):
                lines.append(f"They had {mode_text(r['tried'])} switched on and it still failed.")
        elif r.get("works") == "unknown":
            lines.append(f"There is a report ({where}), but it does not say whether the game worked.")
        else:
            how = "working" if r.get("works") == "yes" else "working, but with problems"
            if modes:
                lines.append(f"Reported {how} with {mode_text(modes)} ({where}).")
            else:
                lines.append(f"Reported {how} with no special modes ({where}).")
        if r.get("works") in ("yes", "partly") and not r.get("same_device"):
            lines.append(f"Note: that test was not made over {_device_words(r.get('asked_device') or 'SMB')}, "
                         "so treat it as a good first guess.")
    for n in modes:
        what = next((w for num, _name, w in MODES if num == n), "")
        lines.append(f"- Mode {n}, {MODE_NAMES.get(n, '?')}: {what}.")
    if r.get("sure", True):
        if r.get("notes"):
            lines.append(f"Tester's note: {r['notes']}")
        if r.get("broken"):
            lines.append("Reported NOT working in this game: " + ", ".join(r["broken"]) + ".")
        for other in (r.get("others") or [])[:2]:
            lines.append(f"Another report: {mode_text(other['modes'])} "
                         f"({other['format']} from {_device_words(other['device'])}).")
    return "\n".join(lines)


def suggestions():
    """General things to try, in order, when the lists have nothing (or what they say
    did not help): [(short title, one-sentence explanation, (mode numbers))]."""
    return [
        ("Check the copy",
         "A game that stops on a white or black screen straight away is often a damaged or "
         "incomplete copy, so check the copy first.", ()),
        ("Start from clean settings",
         "Switch off all the modes and extras for this game and try it once plain; "
         "left-over settings can be the cause.", ()),
        ("Mode 1",
         "Accurate Reads: the mode people most often report as the fix.", (1,)),
        ("Mode 2",
         "Synchronous Mode: some games need their data read the moment they ask.", (2,)),
        ("Mode 1 + Mode 2",
         "Both together, for games where neither is enough alone.", (1, 2)),
        ("Mode 6",
         "Disable IGR: switches off the reset-to-OPL buttons, which upset some games.", (6,)),
        ("Mode 4",
         "Skip Videos: for a game that freezes when a video clip should play "
         "(the clips are skipped).", (4,)),
        ("Mode 5",
         "Emulate DVD-DL: only for copies of dual-layer discs (bigger than about 4.7 GB).", (5,)),
        ("Mode 3",
         "Unhook Syscalls: a last resort; cheats and GSM cannot be used with it.", (3,)),
        ("Switch off the extras",
         "Cheats, GSM (forced video mode), PADEMU and the virtual memory card each stop "
         "some games, so try with them off and a real memory card.", ()),
        ("Slower hard disk speed (hard disk only)",
         "For games on the PS2's internal hard disk, OPL's DMA setting MDMA 0 slows reading "
         "to near disc speed; it does not exist for network or USB games.", ()),
    ]
