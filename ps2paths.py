"""Where the program keeps its own files (settings, caches, undo copies).

Normally that is the folder the program is in. If Windows will not let it write there
(Program Files, a read-only share, or Windows' "Controlled folder access" protecting the
Desktop or Documents), it uses  %LOCALAPPDATA%\\PS2Loader  instead, so it still starts.
"""
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(sys.executable if getattr(sys, "frozen", False) else __file__))


def _writable(folder):
    try:
        fd, path = tempfile.mkstemp(prefix=".ps2loader-", dir=folder)
        os.close(fd)
        os.remove(path)
        return True
    except OSError:
        return False


def _pick():
    if _writable(HERE):
        return HERE
    for base in (os.environ.get("LOCALAPPDATA"), os.environ.get("APPDATA"), tempfile.gettempdir()):
        if not base:
            continue
        folder = os.path.join(base, "PS2Loader")
        try:
            os.makedirs(folder, exist_ok=True)
        except OSError:
            continue
        if _writable(folder):
            return folder
    return HERE


APP_DIR = _pick()
MOVED = APP_DIR != HERE          # True when the program's own folder could not be written to
