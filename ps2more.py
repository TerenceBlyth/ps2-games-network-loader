"""Smaller extras: homebrew apps, OPL themes, library backup, play history, printable list."""
import base64
import html
import io
import json
import os
import re
import shutil
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile

APP_DIR = os.path.dirname(os.path.abspath(sys.executable if getattr(sys, "frozen", False) else __file__))
AGENT = {"User-Agent": "PS2Loader"}
IMAGE_EXT = (".png", ".jpg", ".jpeg")


class MoreError(Exception):
    pass


def _get(url, timeout=30):
    req = urllib.request.Request(url, headers=AGENT)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def _safe(text, limit=24):
    """A name the PS2 side copes with everywhere: plain letters, digits, - and _ only."""
    text = re.sub(r"[^A-Za-z0-9_-]", "", text.replace(" ", "_"))
    return text[:limit].strip("_-") or "APP"


def folder_size(path):
    total = 0
    for base, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.path.getsize(os.path.join(base, name))
            except OSError:
                pass
    return total


# --------------------------------------------------------------------------
# homebrew apps: APPS\<folder>\title.cfg + the .elf, which OPL lists under Apps
# --------------------------------------------------------------------------
def list_apps(root):
    """Apps in the games folder: list of dicts (folder, title, boot, size, ps1)."""
    apps = []
    base = os.path.join(root, "APPS")
    if not os.path.isdir(base):
        return apps
    for name in sorted(os.listdir(base), key=str.lower):
        cfg = os.path.join(base, name, "title.cfg")
        if not os.path.isfile(cfg):
            continue
        values = {}
        with open(cfg, "r", encoding="latin-1") as f:
            for line in f:
                if "=" in line:
                    key, value = line.split("=", 1)
                    values[key.strip().lower()] = value.strip()
        boot = values.get("boot", "")
        apps.append({"folder": name, "title": values.get("title", name), "boot": boot,
                     "size": folder_size(os.path.join(base, name)),
                     "ps1": name.startswith("PS1_"),
                     "ok": bool(boot) and os.path.exists(os.path.join(base, name, boot))})
    return apps


def add_app(root, elf_path, title):
    """File a PS2 program (.elf) under APPS so OPL lists it. Returns the app's folder name."""
    with open(elf_path, "rb") as f:
        if f.read(4) != b"\x7fELF":
            raise MoreError("that file is not a PS2 program (.elf)")
    title = " ".join(title.split())[:32] or "App"
    if not all(32 <= ord(ch) < 127 for ch in title) or "=" in title:
        raise MoreError("use plain letters and numbers in the app's name")
    folder = _safe(title)
    dest = os.path.join(root, "APPS", folder)
    if os.path.exists(dest):
        raise MoreError(f"an app called '{folder}' is already there - remove it first")
    boot = _safe(os.path.splitext(os.path.basename(elf_path))[0], 20).upper() + ".ELF"
    os.makedirs(dest)
    shutil.copyfile(elf_path, os.path.join(dest, boot))
    with open(os.path.join(dest, "title.cfg"), "w", encoding="ascii", newline="") as f:
        f.write(f"title={title}\r\nboot={boot}\r\n")
    return folder


def remove_app(root, folder):
    path = os.path.join(root, "APPS", folder)
    if os.path.dirname(os.path.abspath(path)) != os.path.abspath(os.path.join(root, "APPS")):
        raise MoreError("unexpected app folder")
    shutil.rmtree(path)


# --------------------------------------------------------------------------
# OPL themes: THM\thm_<name>\conf_theme.cfg + pictures
# --------------------------------------------------------------------------
THEME_REPOS = (                                    # public theme projects on GitHub
    "gregsanz182/thm_opl_aeons",
    "Nold360/OPL-Themes",
    "Andiweli/OPL-Theme-PS2pops",
    "PixeliGer/OPL-Theme-PadOS",
    "PixeliGer/OPL-Theme-DeckyOS",
    "PixeliGer/OPL-Theme-OPLAdvance",
)
THEMES_PATH = os.path.join(APP_DIR, "themes.json")
THEME_CACHE = os.path.join(APP_DIR, "themecache")
TREE_URL = "https://api.github.com/repos/{repo}/git/trees/HEAD?recursive=1"
RAW_URL = "https://raw.githubusercontent.com/{repo}/HEAD/{path}"


def _pick_preview(files):
    """The picture that best shows a theme: (path, size) from [(path, size)], or None."""
    pictures = [(p, s) for p, s in files if p.lower().endswith(IMAGE_EXT)]
    if not pictures:
        return None
    for words in (("preview", "screenshot"), ("background", "bg.", "bg_", "_bg", "back"), ("main",)):
        hits = [f for f in pictures if any(w in os.path.basename(f[0]).lower() for w in words)]
        if hits:
            return max(hits, key=lambda f: f[1])
    return max(pictures, key=lambda f: f[1])


def theme_catalog(refresh=False):
    """Themes that can be downloaded: list of dicts (name, repo, folder, files [[path, size]],
    size, preview). Kept in themes.json; fetched when missing or refresh=True."""
    if not refresh:
        try:
            with open(THEMES_PATH, "r", encoding="utf-8") as f:
                return json.load(f)["themes"]
        except (OSError, ValueError, KeyError):
            pass
    themes, errors = [], []
    for repo in THEME_REPOS:
        try:
            tree = json.loads(_get(TREE_URL.format(repo=repo)))["tree"]
        except (OSError, ValueError, KeyError, urllib.error.URLError) as e:
            errors.append(f"{repo}: {e}")
            continue
        blobs = [(e["path"], e.get("size", 0)) for e in tree if e["type"] == "blob"]
        for path, _size in blobs:
            if os.path.basename(path).lower() != "conf_theme.cfg":
                continue
            folder = os.path.dirname(path)
            files = [[p, s] for p, s in blobs if p.startswith(folder + "/")]
            name = os.path.basename(folder)
            name = name[4:] if name.lower().startswith("thm_") else name
            preview = _pick_preview(files)
            themes.append({"name": name, "repo": repo, "folder": folder, "files": files,
                           "size": sum(s for _p, s in files), "preview": preview[0] if preview else ""})
    if not themes:
        raise MoreError("the theme list could not be downloaded" + (": " + "; ".join(errors) if errors else ""))
    themes.sort(key=lambda t: t["name"].lower())
    try:
        with open(THEMES_PATH, "w", encoding="utf-8") as f:
            json.dump({"fetched": time.time(), "themes": themes}, f)
    except OSError:
        pass
    return themes


def _raw(theme, path):
    return RAW_URL.format(repo=theme["repo"], path=urllib.parse.quote(path))


def theme_preview(theme):
    """Path of a downloaded preview picture for a catalog theme, or '' when it has none."""
    if not theme.get("preview"):
        return ""
    os.makedirs(THEME_CACHE, exist_ok=True)
    ext = os.path.splitext(theme["preview"])[1].lower()
    dest = os.path.join(THEME_CACHE, _safe(theme["repo"].replace("/", "_") + "_" + theme["name"], 80) + ext)
    if not os.path.exists(dest):
        data = _get(_raw(theme, theme["preview"]), 60)
        with open(dest, "wb") as f:
            f.write(data)
    return dest


def _inside(rel):
    """True if a theme file's path ('a/b/c.png') can only land inside the theme's own folder."""
    return all(part and part not in (".", "..") and ":" not in part and "\\" not in part
               for part in rel.split("/"))


def theme_dir(root, name):
    return os.path.join(root, "THM", "thm_" + name)


def installed_themes(root):
    """Themes in the games folder: list of dicts (name, size, preview path or '')."""
    out = []
    base = os.path.join(root, "THM")
    if not os.path.isdir(base):
        return out
    for entry in sorted(os.listdir(base), key=str.lower):
        full = os.path.join(base, entry)
        if entry.lower().startswith("thm_") and os.path.isfile(os.path.join(full, "conf_theme.cfg")):
            files = [(n, os.path.getsize(os.path.join(full, n))) for n in os.listdir(full)
                     if os.path.isfile(os.path.join(full, n))]
            preview = _pick_preview(files)
            out.append({"name": entry[4:], "size": folder_size(full),
                        "preview": os.path.join(full, preview[0]) if preview else ""})
    return out


def install_theme(root, theme, on_progress=None, cancel=None):
    """Download a catalog theme into THM. Returns its folder."""
    name = re.sub(r"[^A-Za-z0-9_-]", "", theme["name"]) or "theme"
    dest = theme_dir(root, name)
    part = dest + ".part"
    shutil.rmtree(part, ignore_errors=True)
    total, done = theme["size"] or 1, 0
    try:
        for path, size in theme["files"]:
            if cancel is not None and cancel.is_set():
                raise MoreError("cancelled")
            rel = path[len(theme["folder"]) + 1:]
            if not _inside(rel):
                continue
            target = os.path.join(part, *rel.split("/"))
            os.makedirs(os.path.dirname(target), exist_ok=True)
            data = _get(_raw(theme, path), 120)
            with open(target, "wb") as f:
                f.write(data)
            done += size
            if on_progress:
                on_progress(done * 100 / total)
        if not os.path.exists(os.path.join(part, "conf_theme.cfg")):
            raise MoreError("the download did not contain a theme")
        shutil.rmtree(dest, ignore_errors=True)
        os.replace(part, dest)
    finally:
        shutil.rmtree(part, ignore_errors=True)
    return dest


def install_theme_from(root, source):
    """Install theme(s) from a folder or .zip that holds conf_theme.cfg somewhere. Returns names."""
    names = []
    base = os.path.join(root, "THM")
    os.makedirs(base, exist_ok=True)

    def name_for(folder_name):
        n = folder_name[4:] if folder_name.lower().startswith("thm_") else folder_name
        return re.sub(r"[^A-Za-z0-9_-]", "", n.replace(" ", "_")) or "theme"

    if os.path.isdir(source):
        for here, _dirs, files in os.walk(source):
            if any(f.lower() == "conf_theme.cfg" for f in files):
                name = name_for(os.path.basename(os.path.abspath(here)))
                dest = theme_dir(root, name)
                if os.path.abspath(dest) == os.path.abspath(here):
                    continue
                shutil.rmtree(dest, ignore_errors=True)
                shutil.copytree(here, dest)
                names.append(name)
    elif source.lower().endswith(".zip"):
        with zipfile.ZipFile(source) as z:
            members = [i for i in z.infolist() if not i.is_dir()]
            homes = sorted({os.path.dirname(i.filename) for i in members
                            if os.path.basename(i.filename).lower() == "conf_theme.cfg"})
            for home in homes:
                fallback = os.path.splitext(os.path.basename(source))[0]
                name = name_for(os.path.basename(home) or fallback)
                dest = theme_dir(root, name)
                shutil.rmtree(dest, ignore_errors=True)
                prefix = home + "/" if home else ""
                for info in members:
                    if not info.filename.startswith(prefix):
                        continue
                    rel = info.filename[len(prefix):]
                    if not _inside(rel):
                        continue
                    target = os.path.join(dest, *rel.split("/"))
                    os.makedirs(os.path.dirname(target), exist_ok=True)
                    with z.open(info) as src, open(target, "wb") as out:
                        shutil.copyfileobj(src, out)
                names.append(name)
    else:
        raise MoreError("choose a theme's folder or a .zip file")
    if not names:
        raise MoreError("no OPL theme was found in there (a theme has a file called conf_theme.cfg)")
    return names


def remove_theme(root, name):
    path = theme_dir(root, name)
    if not os.path.isfile(os.path.join(path, "conf_theme.cfg")):
        raise MoreError("that theme is not installed")
    shutil.rmtree(path)


# --------------------------------------------------------------------------
# library backup: copy what is new or changed to another drive
# --------------------------------------------------------------------------
BACKUP_SKIP = {"unpacked archives"}                # the original downloads are not part of the library
ARCHIVE_EXT = (".gz", ".zip", ".7z", ".rar", ".part")


def plan_backup(sources, dest):
    """sources: [(folder or file, name inside the backup)]. Returns (to copy [(src, dst, size)],
    files already there, bytes already there, extras [backup files with no original])."""
    todo, same, same_bytes, seen = [], 0, 0, set()
    for src, label in sources:
        if os.path.isfile(src):
            pairs = [(src, os.path.join(dest, label))]
        elif os.path.isdir(src):
            pairs = []
            for here, dirs, files in os.walk(src):
                if os.path.abspath(here) == os.path.abspath(src):
                    dirs[:] = [d for d in dirs if d.lower() not in BACKUP_SKIP]
                rel = os.path.relpath(here, src)
                for name in files:
                    if os.path.abspath(here) == os.path.abspath(src) and name.lower().endswith(ARCHIVE_EXT):
                        continue
                    pairs.append((os.path.join(here, name),
                                  os.path.normpath(os.path.join(dest, label, rel, name))))
        else:
            continue
        for a, b in pairs:
            seen.add(os.path.normcase(b))
            try:
                sa = os.stat(a)
            except OSError:
                continue
            try:
                sb = os.stat(b)
                if sb.st_size == sa.st_size and abs(sb.st_mtime - sa.st_mtime) < 2.5:
                    same += 1
                    same_bytes += sa.st_size
                    continue
            except OSError:
                pass
            todo.append((a, b, sa.st_size))
    extras = []
    for _src, label in sources:
        top = os.path.join(dest, label)
        if os.path.isdir(top):
            for here, _dirs, files in os.walk(top):
                for name in files:
                    full = os.path.normpath(os.path.join(here, name))
                    if os.path.normcase(full) not in seen and not name.endswith(".copying"):
                        extras.append(full)
    return todo, same, same_bytes, extras


def run_backup(sources, dest, log, on_progress=None, cancel=None):
    """Copy new and changed files to dest. Nothing in the backup is ever deleted.
    Returns {"copied", "bytes", "same", "extras", "failed", "cancelled"}."""
    if not os.path.isdir(dest):
        raise MoreError("the backup folder does not exist")
    for src, _label in sources:
        a, b = os.path.abspath(src), os.path.abspath(dest)
        if os.path.normcase(b) == os.path.normcase(a) or os.path.normcase(b).startswith(os.path.normcase(a) + os.sep):
            raise MoreError("the backup folder is inside the folder being backed up - choose another drive")
    todo, same, _same_bytes, extras = plan_backup(sources, dest)
    need = sum(size for _a, _b, size in todo)
    free = shutil.disk_usage(dest).free
    if need > free:
        raise MoreError(f"not enough room on the backup drive: {need / 2**30:.1f} GB to copy, "
                        f"{free / 2**30:.1f} GB free")
    log(f"backup: {len(todo)} file(s) to copy ({need / 2**30:.2f} GB), {same} already up to date.")
    result = {"copied": 0, "bytes": 0, "same": same, "extras": extras, "failed": 0, "cancelled": False}
    done = 0
    for a, b, size in todo:
        if cancel is not None and cancel.is_set():
            result["cancelled"] = True
            break
        part = b + ".copying"
        try:
            os.makedirs(os.path.dirname(b), exist_ok=True)
            with open(a, "rb") as src, open(part, "wb") as out:
                while True:
                    if cancel is not None and cancel.is_set():
                        raise InterruptedError
                    block = src.read(4 << 20)
                    if not block:
                        break
                    out.write(block)
                    done += len(block)
                    if on_progress:
                        on_progress(done * 100 / (need or 1))
            if os.path.getsize(part) != size and os.path.getsize(part) != os.path.getsize(a):
                raise OSError("the copy is not the size of the original")
            shutil.copystat(a, part)
            os.replace(part, b)
            result["copied"] += 1
            result["bytes"] += size
        except InterruptedError:
            result["cancelled"] = True
        except OSError as e:
            result["failed"] += 1
            log(f"backup: could not copy {os.path.basename(a)}: {e}")
        finally:
            if os.path.exists(part):
                try:
                    os.remove(part)
                except OSError:
                    pass
        if result["cancelled"]:
            break
    return result


# --------------------------------------------------------------------------
# play history, from the game server's own view of what the PS2 is reading
# --------------------------------------------------------------------------
ID_RE = re.compile(r"^([A-Z]{4}_\d{3}\.\d{2})\.", re.I)
PLAY_AFTER = 60                 # seconds of reading before it counts as playing (not a menu peek)
GAP_MAX = 600                   # a longer silence than this is not counted as play time


class PlayLog:
    """history: {game key: {"plays": n, "secs": total, "last": time, "title": text}}"""

    def __init__(self, path):
        self.path = path
        self.live = {}                     # (peer, since, file) -> {"key", "start", "last", "counted"}
        self.dirty, self.saved = False, 0.0
        try:
            with open(path, "r", encoding="utf-8") as f:
                self.history = json.load(f)
        except (OSError, ValueError):
            self.history = {}

    @staticmethod
    def key_of(path):
        name = os.path.basename(path)
        m = ID_RE.match(name)
        return m.group(1).upper() if m else os.path.splitext(name)[0]

    def update(self, sessions, now=None):
        """Feed the server's session list (once a second or so). Returns True when a new play
        was counted."""
        now = now or time.time()
        counted = False
        current = set()
        for s in sessions:
            if not s.get("iso") or not s.get("read"):
                continue
            ident = (s["peer"], s["since"], s["iso"])
            current.add(ident)
            live = self.live.get(ident)
            if live is None:
                live = self.live[ident] = {"key": self.key_of(s["iso"]), "start": s["read"],
                                           "last": s["read"], "counted": False}
            if s["read"] > live["last"]:
                gap = s["read"] - live["last"]
                entry = self.history.get(live["key"])
                if live["counted"] and entry:
                    if gap < GAP_MAX:
                        entry["secs"] = entry.get("secs", 0) + gap
                    entry["last"] = s["read"]
                    self.dirty = True
                live["last"] = s["read"]
            if not live["counted"] and live["last"] - live["start"] >= PLAY_AFTER:
                live["counted"] = True
                name = os.path.basename(s["iso"])
                m = ID_RE.match(name)
                title = os.path.splitext(name[m.end():] if m else name)[0]
                entry = self.history.setdefault(live["key"], {"plays": 0, "secs": 0, "last": 0, "title": title})
                entry["plays"] += 1
                entry["secs"] = entry.get("secs", 0) + (live["last"] - live["start"])
                entry["last"] = live["last"]
                entry["title"] = title
                self.dirty = counted = True
        for ident in [i for i in self.live if i not in current]:
            del self.live[ident]
        if self.dirty and (counted or now - self.saved > 30):
            self.save()
        return counted

    def save(self):
        try:
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.history, f)
            os.replace(tmp, self.path)
            self.dirty, self.saved = False, time.time()
        except OSError:
            pass

    def get(self, game_id):
        return self.history.get(game_id)

    def short(self, game_id):
        e = self.history.get(game_id)
        if not e or not e.get("plays"):
            return ""
        return f"{e['plays']}x  {time.strftime('%d %b', time.localtime(e['last']))}"

    def long(self, game_id):
        e = self.history.get(game_id)
        if not e or not e.get("plays"):
            return "Not played over the network yet"
        secs = int(e.get("secs", 0))
        spent = f"{secs // 3600} h {secs % 3600 // 60} min" if secs >= 3600 else f"{max(secs // 60, 1)} min"
        times = "once" if e["plays"] == 1 else f"{e['plays']} times"
        return (f"Played {times} over the network, about {spent} in all; last on "
                f"{time.strftime('%d %b %Y', time.localtime(e['last']))}")


# --------------------------------------------------------------------------
# printable game list (one self-contained web page)
# --------------------------------------------------------------------------
def _thumb(path, size=(70, 100)):
    try:
        from PIL import Image
        img = Image.open(path).convert("RGB")
        img.thumbnail(size, Image.LANCZOS)
        out = io.BytesIO()
        img.save(out, "JPEG", quality=80)
        data = out.getvalue()
    except ImportError:
        with open(path, "rb") as f:
            data = f.read()
    except Exception:
        return ""
    return "data:image/jpeg;base64," + base64.b64encode(data).decode()


def write_game_list(path, rows, art_dir, title="PS2 games", sections=()):
    """rows: list of dicts (title, id, media, size, region, language, copy, played).
    sections: extra (heading, [text lines]) blocks, e.g. PS1 games. Returns the row count."""
    esc = html.escape
    out = ["<!DOCTYPE html><html><head><meta charset='utf-8'>",
           f"<title>{esc(title)}</title><style>",
           "body{font-family:Segoe UI,Arial,sans-serif;margin:24px;color:#111}",
           "h1{font-size:22px;margin:0 0 4px}h2{font-size:17px;margin:26px 0 6px}",
           ".sub{color:#555;margin-bottom:14px;font-size:13px}",
           "table{border-collapse:collapse;width:100%;font-size:13px}",
           "th{text-align:left;border-bottom:2px solid #333;padding:4px 8px}",
           "td{border-bottom:1px solid #ccc;padding:4px 8px;vertical-align:middle}",
           "td.c{width:74px}img{display:block;width:60px;border-radius:3px}",
           ".bad{color:#b3261e;font-weight:600}.warn{color:#9a6700;font-weight:600}",
           "tr{page-break-inside:avoid}@media print{body{margin:8mm}}",
           "</style></head><body>",
           f"<h1>{esc(title)}</h1>",
           f"<div class='sub'>{len(rows)} games &middot; {esc(time.strftime('%d %B %Y'))}</div>",
           "<table><tr><th></th><th>Title</th><th>Game ID</th><th>Disc</th><th>Size</th>"
           "<th>Region</th><th>Language</th><th>Copy check</th><th>Played</th></tr>"]
    for r in rows:
        picture = ""
        for ext in (".jpg", ".png"):
            cover = os.path.join(art_dir, f"{r['id']}_COV{ext}")
            if os.path.exists(cover):
                src = _thumb(cover)
                picture = f"<img src='{src}' alt=''>" if src else ""
                break
        lang = esc(r.get("language", ""))
        if lang.startswith("NO English"):
            lang = f"<span class='bad'>{lang}</span>"
        copy = esc(r.get("copy", ""))
        if copy == "Not matching":
            copy = f"<span class='warn'>{copy}</span>"
        out.append(f"<tr><td class='c'>{picture}</td><td>{esc(r['title'])}</td><td>{esc(r['id'])}</td>"
                   f"<td>{esc(r.get('media', ''))}</td><td>{esc(r.get('size', ''))}</td>"
                   f"<td>{esc(r.get('region', ''))}</td><td>{lang}</td><td>{copy}</td>"
                   f"<td>{esc(r.get('played', ''))}</td></tr>")
    out.append("</table>")
    for heading, lines in sections:
        if lines:
            out.append(f"<h2>{esc(heading)}</h2><table>")
            out += [f"<tr><td>{esc(line)}</td></tr>" for line in lines]
            out.append("</table>")
    out.append("</body></html>")
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(out))
    return len(rows)
