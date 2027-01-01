"""Small helpers for the main window:

  * "What's wrong?"  - a list of plain checks with advice
  * NAS              - is a network folder usable, and can a PS2 talk to that NAS
  * shut the PC down when a long job has finished
  * an icon by the clock (tray) while the window is hidden
"""
import hdlbridge
import ctypes
import os
import shutil
import socket
import struct
import subprocess
import time

NO_WINDOW = 0x08000000
NBD_PORT = 10809


# --------------------------------------------------------------------------
# small network probes
# --------------------------------------------------------------------------
def port_open(host, port, timeout=1.5):
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def ping(host, timeout_ms=1000):
    try:
        done = subprocess.run(["ping", "-n", "1", "-w", str(timeout_ms), host], capture_output=True,
                              creationflags=NO_WINDOW, timeout=timeout_ms / 1000 + 5)
        return done.returncode == 0 and b"TTL=" in done.stdout.upper()
    except (OSError, subprocess.SubprocessError):
        return False


def ping_many(host, count=20):
    """(replies, average ms, worst ms) for `count` pings. Works whatever language Windows is in."""
    import re
    try:
        done = subprocess.run(["ping", "-n", str(count), "-w", "1000", host], capture_output=True,
                              creationflags=NO_WINDOW, timeout=count * 2 + 10)
    except (OSError, subprocess.SubprocessError):
        return 0, 0.0, 0.0
    times = [float(ms) for line in done.stdout.decode("ascii", "replace").splitlines() if "TTL=" in line.upper()
             for ms in re.findall(r"[=<]\s*(\d+)\s*ms", line)[:1]]
    if not times:
        return 0, 0.0, 0.0
    return len(times), sum(times) / len(times), max(times)


def adapter_for(host):
    """The network adapter Windows uses to reach `host`: {'name', 'what', 'mbps', 'wifi'} or None."""
    import json
    script = ("$r = Find-NetRoute -RemoteIPAddress '%s' | Select-Object -First 1; "
              "$a = Get-NetAdapter -InterfaceIndex $r.InterfaceIndex; "
              "@{name=$a.Name; what=$a.InterfaceDescription; bps=[string]$a.Speed; "
              "media=[string]$a.PhysicalMediaType} | ConvertTo-Json -Compress") % host.replace("'", "")
    try:
        done = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                              capture_output=True, creationflags=NO_WINDOW, timeout=30)
        info = json.loads(done.stdout.decode("utf-8", "replace").strip())
        media = str(info.get("media", ""))
        return {"name": str(info.get("name", "?")), "what": str(info.get("what", "")),
                "mbps": int(info.get("bps") or 0) // 1000000,
                "wifi": "802.11" in media or "wireless" in media.lower() or "wi-fi" in str(info.get("name", "")).lower()}
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, AttributeError):
        return None


def network_test(ps2_ip, log, game_speed=None, drive_read=None):
    """Measure the link to the PS2 and say in plain words what to fix. Returns the advice lines.
    game_speed(): (peak MB/s, MB) the PS2 has read from the game server in the last 30 s.
    drive_read(nbytes): read that much from the PS2's hard drive; None when not connected."""
    advice = []
    log("Network test: which connection does this PC use to reach the PS2?")
    a = adapter_for(ps2_ip)
    if a is None:
        log("    could not find out (Windows did not say).")
    else:
        log(f"    {a['name']} ({a['what']}), {'Wi-Fi' if a['wifi'] else 'cable'}, "
            f"link speed {a['mbps']} Mbit/s")
        if a["wifi"]:
            advice.append("This PC reaches the PS2 over Wi-Fi. Wi-Fi is the usual cause of stutter and "
                          "skipping videos: connect the PC to the router or switch with a cable.")
        elif 0 < a["mbps"] < 100:
            advice.append(f"This PC's network cable is linked at only {a['mbps']} Mbit/s. That points to a "
                          "damaged cable or a bad socket: try another cable.")
    log("Network test: 20 pings to the PS2 (20 seconds)...")
    got, avg, worst = ping_many(ps2_ip, 20)
    if not got:
        log("    no reply at all.")
        advice.append("The PS2 did not answer. Is it on, in OPL, and is the address right? "
                      "(Click 'Find' next to the PS2 address.)")
        return advice
    log(f"    {got} of 20 answered; average {avg:.0f} ms, slowest {worst:.0f} ms")
    if got < 20:
        advice.append(f"{20 - got} of 20 test messages to the PS2 were lost. On a home network none should "
                      "be: check the cable to the PS2, and avoid Wi-Fi and powerline adapters in between.")
    elif worst >= 50 or avg >= 10:                    # a PS2 itself answers in 1 to 10 ms
        advice.append(f"Replies from the PS2 are slow (average {avg:.0f} ms, slowest {worst:.0f} ms; a cabled "
                      "PS2 normally answers in under 10 ms). Something in between is slow or busy: Wi-Fi, a "
                      "powerline adapter, or heavy traffic on the network.")
    if game_speed:
        peak, total = game_speed()
        if total >= 1:
            log(f"Network test: the PS2 is reading a game right now - up to {peak:.1f} MB/s in the last 30 seconds")
            if peak < 1.0:
                advice.append(f"The PS2 is only getting up to {peak:.1f} MB/s from the game server. A PS2 disc "
                              "drive gives about 1.4 MB/s or more, so videos and loading may stutter. In the "
                              "game's settings try Mode 1 (Accurate reads), and see the advice above.")
        else:
            log("Network test: no game is being read right now, so the game speed was not measured. "
                "(Start a game on the PS2 and run this again during a loading screen or video.)")
    if drive_read:
        try:
            began = time.time()
            n = drive_read(2 << 20)
            if n:
                rate = n / 2**20 / max(time.time() - began, 0.001)
                log(f"Network test: reading the PS2's hard drive: {rate:.1f} MB/s")
                if rate < 0.8:
                    advice.append(f"Reading the PS2's hard drive runs at {rate:.1f} MB/s, which is slow (about "
                                  "1.2 MB/s or more is usual). Sends and checks will take longer.")
        except Exception as e:                          # a measurement only: never fail the test over it
            log(f"Network test: the PS2 hard drive speed could not be measured ({e})")
    return advice


def smb1_answers(host, port=445, timeout=3.0):
    """Does this file server still speak the old SMB1 that the PS2 needs?
    True / False, or None when nothing answers on the port at all."""
    dialect = b"\x02NT LM 0.12\x00"
    header = (b"\xffSMB" + b"\x72" + b"\x00" * 4 + b"\x18" + struct.pack("<H", 0xC801)
              + b"\x00" * 12 + struct.pack("<HHHH", 0xFFFF, 0xFEFF, 0, 0))
    body = b"\x00" + struct.pack("<H", len(dialect)) + dialect
    packet = header + body
    try:
        with socket.create_connection((host, int(port)), timeout=timeout) as s:
            s.settimeout(timeout)
            s.sendall(struct.pack(">I", len(packet)) + packet)
            try:
                reply = s.recv(256)
            except OSError:
                return False                           # connected, then silence or a reset
    except OSError:
        return None
    if len(reply) < 39 or reply[4:8] != b"\xffSMB":
        return False                                   # closed on us, or answered in SMB2 only
    words = reply[36]
    index = struct.unpack_from("<H", reply, 37)[0] if words else 0xFFFF
    return index != 0xFFFF                             # 0xFFFF = "none of your dialects"


# --------------------------------------------------------------------------
# NAS
# --------------------------------------------------------------------------
def split_unc(path):
    r"""\\server\share\a\b -> (server, share, 'a\b'); None when it is not a network path."""
    path = os.path.normpath(path or "")
    if not path.startswith("\\\\"):
        return None
    parts = [p for p in path[2:].split("\\") if p]
    if len(parts) < 2:
        return None
    return parts[0], parts[1], "\\".join(parts[2:])


def mapped_drive_target(path):
    r"""For a path on a mapped network drive (Z:\games) return its \\server\share form."""
    drive = os.path.splitdrive(os.path.abspath(path))[0]
    if len(drive) != 2:
        return None
    buf = ctypes.create_unicode_buffer(1024)
    size = ctypes.c_ulong(1024)
    try:
        if ctypes.WinDLL("mpr").WNetGetConnectionW(drive, buf, ctypes.byref(size)) != 0:
            return None
    except OSError:
        return None
    return buf.value + os.path.abspath(path)[2:]


def nas_info(path):
    """What a NAS folder offers. Returns a dict; nothing is changed on the NAS except a
    tiny test file that is created and removed to see whether it can be written to."""
    info = {"path": path, "unc": None, "host": "", "ip": "", "share": "", "sub": "",
            "reachable": False, "writable": False, "smb1": None, "free": None, "error": ""}
    unc = path if split_unc(path) else mapped_drive_target(path)
    if not unc or not split_unc(unc):
        info["error"] = ("that is not a network folder. Type it like \\\\NAS-NAME\\share "
                         "or pick a mapped network drive.")
        return info
    info["unc"] = unc
    info["host"], info["share"], info["sub"] = split_unc(unc)
    try:
        info["ip"] = socket.gethostbyname(info["host"])
    except (OSError, UnicodeError):
        info["ip"] = ""
    if not os.path.isdir(path):
        info["error"] = ("the folder cannot be opened. Check the NAS is on, and open the folder "
                         "once in Windows Explorer so Windows asks for the NAS user name and password.")
        return info
    info["reachable"] = True
    probe = os.path.join(path, ".ps2loader-test")
    try:
        with open(probe, "wb") as f:
            f.write(b"ok")
        os.remove(probe)
        info["writable"] = True
    except OSError:
        info["writable"] = False
    try:
        info["free"] = shutil.disk_usage(path).free
    except OSError:
        pass
    info["smb1"] = smb1_answers(info["ip"] or info["host"])
    return info


def nas_text(info, user=""):
    """Plain summary of nas_info() for a window."""
    if info["error"]:
        return "Problem: " + info["error"]
    lines = [f"Folder: {info['unc']}",
             f"NAS address: {info['ip'] or 'could not be worked out'}",
             "This PC can " + ("read and write it." if info["writable"] else
                               "read it but NOT write to it (games cannot be added)."),
             ]
    if info["free"] is not None:
        lines.append(f"Free space there: {info['free'] / 2**30:,.0f} GB")
    lines.append("")
    lines.append("WAY 1 - this program serves the games (works now, nothing to set on the NAS).")
    lines.append("   The games live on the NAS; this PC must be on while you play.")
    lines.append("")
    lines.append("WAY 2 - the PS2 talks to the NAS directly (this PC can be off).")
    if info["smb1"]:
        lines.append("   Good: the NAS answers the old 'SMB1' that the PS2 needs.")
    elif info["smb1"] is False:
        lines.append("   Not yet: the NAS refuses the old 'SMB1' that the PS2 needs. On a Synology:")
        lines.append("   Control Panel > File Services > SMB > Advanced Settings >")
        lines.append("   'Minimum SMB protocol' = SMB1, and tick 'Enable NTLMv1 authentication'.")
        lines.append("   (SMB1 is old and less safe - only do this on your home network.)")
    else:
        lines.append("   Could not test the NAS for 'SMB1' (nothing answered on its file port).")
    if info["sub"]:
        lines.append(f"   Also: the games folder is inside the share ('{info['sub']}'). The PS2 looks")
        lines.append("   at the top of a share, so make a share on the NAS just for the games.")
    lines.append("   Then in OPL > Network Settings (PC section):")
    lines.append(f"      Address : {info['ip'] or '(the NAS IP address)'}")
    lines.append("      Port    : 445")
    lines.append(f"      Share   : {info['share']}")
    lines.append(f"      User / Password : a NAS user that may read that share"
                 + (f" (not '{user}')" if user else ""))
    return "\n".join(lines)


# --------------------------------------------------------------------------
# "What's wrong?"
# --------------------------------------------------------------------------
def diagnose(cfg, local_ip, server_running, sessions, game_count, tools, firewall_ok, admin):
    """Run the checks. Returns a list of (level, title, advice); level is
    'good', 'warn' or 'bad'. `firewall_ok` is True/False/None (None = could not tell)."""
    out = []
    add = lambda level, title, advice="": out.append((level, title, advice))
    ps2 = cfg["ps2_ip"]
    lib = cfg["library"]

    # games folder
    if not os.path.isdir(lib):
        add("bad", f"The games folder {lib} cannot be found",
            "Click Browse... and choose your games folder. If it is on a NAS or USB drive, "
            "check that is switched on.")
    else:
        if game_count:
            add("good", f"Games folder found, {game_count} game(s) in it")
        else:
            add("warn", "The games folder is empty",
                "Click 'Add ISO files...' or drag games onto the window.")
        try:
            free = shutil.disk_usage(lib).free
            if free < 5 << 30:
                add("warn", f"Only {free / 2**30:.1f} GB free on the games drive",
                    "New games may not fit. Remove some, or compress games (Game tools).")
            else:
                add("good", f"{free / 2**30:,.0f} GB free on the games drive")
        except OSError:
            pass

    # the PC side
    if server_running:
        add("good", f"The game server is running on port {cfg['port']}")
    else:
        add("bad", "The game server is NOT running",
            f"Another program may be using port {cfg['port']} - is a second copy of this program "
            "open? Close it, then click 'Restart server'.")
    if firewall_ok is True:
        add("good", "Windows Firewall lets the PS2 in")
    elif firewall_ok is False:
        add("bad", "Windows Firewall is not set to let this PS2 in on this port",
            "Click 'Allow PS2 through firewall...' (bottom left) and answer Yes. "
            "(Needed again whenever the port or the PS2's address changes.)")
    else:
        add("warn", "Could not read the Windows Firewall setting",
            "If the PS2 cannot connect, click 'Allow PS2 through firewall...'.")
    if not cfg.get("password"):
        add("warn", "No password is set, so any device on your network can read the games",
            "Fine at home. To add one: type a Password, click Apply, enter the same in OPL.")

    # the PS2 side
    mine = local_ip.split(".")[:3]
    if mine != ps2.split(".")[:3]:
        add("warn", f"This PC ({local_ip}) and the PS2 ({ps2}) look like different networks",
            "Check the PS2 IP box at the top matches what OPL shows in Network Settings.")
    alive = ping(ps2)
    nbd = hdlbridge.nbd_port_open(ps2, NBD_PORT)       # kept apart from other connections to it
    if sessions:
        add("good", "The PS2 is connected to the game server right now")
    elif alive or nbd:
        add("warn", f"The PS2 at {ps2} is on, but not connected to the game server",
            "On the PS2 open OPL's ETH Games list. If it shows an error, compare OPL's "
            "Network Settings with the box at the bottom left of this window: Address "
            f"{local_ip}, Port {cfg['port']}, Share {cfg['share']}, User {cfg['user']}.")
    else:
        add("bad", f"The PS2 at {ps2} does not answer",
            "Is the PS2 on with OPL running, and the network cable in? If its address has "
            "changed, type the new one in the PS2 IP box (OPL > Network Settings shows it).")
    if nbd:
        add("good", "The PS2 hard drive link (NBD server) is started")
    else:
        add("warn", "The PS2 hard drive link is not started",
            "Only needed to send games to the PS2's own hard drive: "
            "OPL menu > Start NBD Server, and leave the PS2 on that screen.")

    # bits and pieces
    missing = [name for name, found in tools.items() if not found]
    if missing:
        add("bad", "Helper files are missing: " + ", ".join(missing),
            "Keep the 'tools' folder next to PS2Loader.exe; copy it back from where you got the program.")
    else:
        add("good", "All helper files are present")
    if port_open("github.com", 443, 3):
        add("good", "The internet is reachable (covers, cheats, updates)")
    else:
        add("warn", "The internet is not reachable",
            "Playing still works. Covers, cheats, themes and updates need the internet.")
    if not admin:
        add("warn", "The program is not running as administrator",
            "Only matters for a PS2 drive plugged into this PC; the program offers to restart itself.")
    return out


def firewall_rule_ok(rule, port, ps2_ip=None):
    """True/False if the rule exists (enabled, for this port and this PS2); None if it cannot be read."""
    script = ("$r = Get-NetFirewallRule -Name '%s' -ErrorAction SilentlyContinue; "
              "if (-not $r) { 'none' } else { \"$($r.Enabled)|$(($r | Get-NetFirewallPortFilter).LocalPort)"
              "|$(($r | Get-NetFirewallAddressFilter).RemoteAddress)\" }"
              % rule.replace("'", "''"))
    try:
        done = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                              capture_output=True, creationflags=NO_WINDOW, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    text = done.stdout.decode("mbcs", "replace").strip()
    if text == "none":
        return False
    fields = text.split("|")
    if done.returncode != 0 or len(fields) != 3:
        return None
    enabled, ports, who = (f.strip() for f in fields)
    allowed = who.replace(",", " ").split()
    return (enabled.lower() == "true" and str(port) in ports.replace(",", " ").split()
            and (not ps2_ip or "Any" in allowed or ps2_ip in allowed
                 or any(a.split("/")[0] == ps2_ip for a in allowed)))


# --------------------------------------------------------------------------
# shut the PC down
# --------------------------------------------------------------------------
def shutdown_pc(delay=90, why="PS2 Loader has finished sending games."):
    """Ask Windows to shut down after `delay` seconds. Returns True if it accepted."""
    done = subprocess.run(["shutdown", "/s", "/t", str(int(delay)), "/c", why],
                          capture_output=True, creationflags=NO_WINDOW)
    return done.returncode == 0


def cancel_shutdown():
    done = subprocess.run(["shutdown", "/a"], capture_output=True, creationflags=NO_WINDOW)
    return done.returncode == 0


# --------------------------------------------------------------------------
# icon by the clock
# --------------------------------------------------------------------------
class Tray:
    """An icon in the Windows notification area. Click it to call on_open()."""
    WM_TRAY = 0x8000 + 77                              # WM_APP + 77

    def __init__(self, root, icon_path, on_open):
        from ctypes import wintypes
        self.root, self.on_open, self.shown = root, on_open, False
        self.user32 = ctypes.WinDLL("user32", use_last_error=True)
        self.shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        lresult = ctypes.c_ssize_t
        self._proc_type = ctypes.WINFUNCTYPE(lresult, wintypes.HWND, wintypes.UINT,
                                             wintypes.WPARAM, wintypes.LPARAM)
        self.user32.CallWindowProcW.argtypes = [ctypes.c_void_p, wintypes.HWND, wintypes.UINT,
                                                wintypes.WPARAM, wintypes.LPARAM]
        self.user32.CallWindowProcW.restype = lresult
        self.user32.SetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_void_p]
        self.user32.SetWindowLongPtrW.restype = ctypes.c_void_p
        self.user32.LoadImageW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR, wintypes.UINT,
                                           ctypes.c_int, ctypes.c_int, wintypes.UINT]
        self.user32.LoadImageW.restype = ctypes.c_void_p
        self.user32.LoadIconW.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        self.user32.LoadIconW.restype = ctypes.c_void_p

        class NOTIFYICONDATAW(ctypes.Structure):
            _fields_ = [("cbSize", wintypes.DWORD), ("hWnd", wintypes.HWND), ("uID", wintypes.UINT),
                        ("uFlags", wintypes.UINT), ("uCallbackMessage", wintypes.UINT),
                        ("hIcon", ctypes.c_void_p), ("szTip", ctypes.c_wchar * 128),
                        ("dwState", wintypes.DWORD), ("dwStateMask", wintypes.DWORD),
                        ("szInfo", ctypes.c_wchar * 256), ("uVersion", wintypes.UINT),
                        ("szInfoTitle", ctypes.c_wchar * 64), ("dwInfoFlags", wintypes.DWORD),
                        ("guidItem", ctypes.c_byte * 16), ("hBalloonIcon", ctypes.c_void_p)]
        self.shell32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.POINTER(NOTIFYICONDATAW)]
        self.shell32.Shell_NotifyIconW.restype = wintypes.BOOL

        root.update_idletasks()
        self.hwnd = int(root.wm_frame(), 16)
        icon = None
        if icon_path and os.path.exists(icon_path):
            icon = self.user32.LoadImageW(None, icon_path, 1, 16, 16, 0x0010)   # IMAGE_ICON, LR_LOADFROMFILE
        if not icon:
            icon = self.user32.LoadIconW(None, ctypes.c_void_p(32512))          # the plain application icon
        self.data = NOTIFYICONDATAW()
        self.data.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        self.data.hWnd = self.hwnd
        self.data.uID = 1
        self.data.uCallbackMessage = self.WM_TRAY
        self.data.hIcon = icon
        self.data.szTip = "PS2 Games Network Loader"

        def proc(h, msg, wp, lp):
            if msg == self.WM_TRAY:
                if lp & 0xFFFF in (0x0202, 0x0203, 0x0205):     # left up, double click, right up
                    try:
                        root.after(1, self.on_open)
                    except Exception:                           # never let an error escape into Windows
                        pass
                return 0
            return self.user32.CallWindowProcW(self._old, h, msg, wp, lp)

        self._cb = self._proc_type(proc)
        self._old = self.user32.SetWindowLongPtrW(self.hwnd, -4, ctypes.cast(self._cb, ctypes.c_void_p))

    def show(self, tip=None):
        if tip:
            self.data.szTip = tip[:127]
        self.data.uFlags = 0x1 | 0x2 | 0x4                      # message, icon, tip
        ok = self.shell32.Shell_NotifyIconW(1 if self.shown else 0, ctypes.byref(self.data))
        self.shown = self.shown or bool(ok)
        return bool(ok)

    def tip(self, text):
        if self.shown and text[:127] != self.data.szTip:
            self.show(text)

    def balloon(self, title, text):
        """A pop-up note from the icon (only while the icon is showing)."""
        if not self.shown:
            return False
        self.data.uFlags = 0x1 | 0x2 | 0x4 | 0x10               # + info
        self.data.szInfoTitle = title[:63]
        self.data.szInfo = text[:255]
        self.data.dwInfoFlags = 1
        ok = self.shell32.Shell_NotifyIconW(1, ctypes.byref(self.data))
        self.data.szInfo = ""
        return bool(ok)

    def hide(self):
        if self.shown:
            self.shell32.Shell_NotifyIconW(2, ctypes.byref(self.data))
            self.shown = False

    def close(self):
        """Remove the icon and the hook (call before the window is destroyed)."""
        self.hide()
        if self._old:
            self.user32.SetWindowLongPtrW(self.hwnd, -4, self._old)
            self._old = None


# --------------------------------------------------------------------------
# "Why are no games showing?" - the games folder as the PS2 sees it
# --------------------------------------------------------------------------
NOT_GAMES = (".bin", ".cue", ".img", ".nrg", ".mdf", ".mds", ".ccd", ".rar", ".7z", ".zip", ".gz", ".chd",
             ".cso")


def library_problems(lib, games):
    """Things in the games folder that stop games appearing in OPL's list.
    `games` is the program's own list. Returns (level, title, advice) findings."""
    out = []
    add = lambda level, title, advice="": out.append((level, title, advice))
    if not os.path.isdir(lib):
        return out
    wrong, nested, odd = [], [], []
    for media in ("DVD", "CD"):
        folder = os.path.join(lib, media)
        try:
            entries = list(os.scandir(folder))
        except OSError:
            continue
        for e in entries:
            low = e.name.lower()
            if e.is_dir():
                try:
                    if any(n.lower().endswith((".iso", ".zso")) for n in os.listdir(e.path)):
                        nested.append(f"{media}\\{e.name}")
                except OSError:
                    pass
            elif low.endswith(NOT_GAMES):
                wrong.append(f"{media}\\{e.name}")
            elif low.endswith((".iso", ".zso")) and not all(32 <= ord(ch) < 127 for ch in e.name):
                odd.append(e.name)
    if wrong:
        add("warn", f"{len(wrong)} file(s) in the games folders are not .iso games, so OPL will not list them",
            "For example " + wrong[0] + ". OPL only lists .iso (and .zso) files. Unpack archives; "
            "PS1 .bin/.cue games go on the 'PS1 games' tab instead.")
    if nested:
        add("warn", f"{len(nested)} folder(s) inside DVD or CD hold games OPL cannot see",
            "For example " + nested[0] + ". OPL does not look inside sub-folders: move the .iso files "
            "up into DVD (or CD) itself, or drag them onto this window.")
    if odd:
        add("warn", f"{len(odd)} game file name(s) have letters the PS2 cannot show",
            "For example " + odd[0] + ". Click 'Fix all names' to give them plain names.")
    unknown = [g for g in games if g["id"] == "?"]
    if unknown:
        add("warn", f"{len(unknown)} game file(s) could not be read as PS2 discs",
            "For example '" + unknown[0]["title"] + "'. They may be damaged, cut short, or not PS2 games.")
    if any(g.get("zso") for g in games):
        add("good", "Some games are compressed (.zso)",
            "These need OPL v1.2.0 or newer on the PS2; older OPL will not list them.")
    # the folder one level too high or too low
    try:
        subs = [e for e in os.scandir(lib) if e.is_dir()]
    except OSError:
        subs = []
    if not games:
        for e in subs:
            if e.name.upper() not in ("DVD", "CD") and (os.path.isdir(os.path.join(e.path, "DVD"))
                                                        or os.path.isdir(os.path.join(e.path, "CD"))):
                add("bad", "The games look to be one folder further in",
                    f"'{e.name}' has its own DVD/CD folders. Click Browse... and choose {e.path} "
                    "as the games folder.")
                break
    if games and not wrong and not nested and not odd and not unknown:
        add("good", f"All {len(games)} game file(s) are named and placed the way OPL wants")
    return out


# --------------------------------------------------------------------------
# find the PS2 on the home network
# --------------------------------------------------------------------------
# network-card makers' codes used by PS2 network adaptors and slim consoles (Sony)
SONY_OUI = {"00-04-1F", "00-13-15", "00-15-C1", "00-19-C5", "00-1D-0D", "00-1F-A7", "00-24-8D",
            "00-D9-D1", "28-0D-FC", "70-9E-29", "A8-E3-EE", "F8-D0-AC", "FC-0F-E6", "00-13-A9", "00-01-4A"}


def find_ps2(local_ip, on_progress=None, cancel=None):
    """Look for PS2s on this PC's home network (addresses a.b.c.1-254).
    Returns [{"ip", "mac", "sony": bool, "hdd_link": bool}], likeliest first."""
    import concurrent.futures
    import re
    base = ".".join(local_ip.split(".")[:3])
    if base.count(".") != 2:
        return []
    hosts = [f"{base}.{n}" for n in range(1, 255) if f"{base}.{n}" != local_ip]
    alive, done = set(), [0]

    def probe(ip):
        if cancel is not None and cancel.is_set():
            return
        if ping(ip, 400):
            alive.add(ip)
        done[0] += 1
        if on_progress:
            on_progress(done[0] * 90 // len(hosts))
    with concurrent.futures.ThreadPoolExecutor(max_workers=48) as pool:
        list(pool.map(probe, hosts))
    if cancel is not None and cancel.is_set():
        return []
    macs = {}
    try:
        text = subprocess.run(["arp", "-a"], capture_output=True, creationflags=NO_WINDOW,
                              timeout=20).stdout.decode("mbcs", "replace")
        for ip, mac in re.findall(r"(\d+\.\d+\.\d+\.\d+)\s+([0-9a-fA-F]{2}(?:-[0-9a-fA-F]{2}){5})", text):
            macs[ip] = mac.upper()
    except (OSError, subprocess.SubprocessError):
        pass
    found = []
    for ip in sorted(alive | {i for i in macs if i.startswith(base + ".")},
                     key=lambda a: int(a.split(".")[3])):
        mac = macs.get(ip, "")
        if ip == local_ip or mac in ("FF-FF-FF-FF-FF-FF", "") and ip not in alive:
            continue
        sony = mac[:8] in SONY_OUI
        link = hdlbridge.nbd_port_open(ip, NBD_PORT, 0.4) if (sony or len(alive) <= 40) else False
        if sony or link:
            found.append({"ip": ip, "mac": mac, "sony": sony, "hdd_link": link})
    if on_progress:
        on_progress(100)
    found.sort(key=lambda d: (not d["hdd_link"], not d["sony"]))
    return found


# --------------------------------------------------------------------------
# virtual memory cards: dated safety copies
# --------------------------------------------------------------------------
VMC_KEEP = 10
VMC_QUIET = 60                                         # seconds a card must be untouched before it is copied


def _vmc_dir(lib):
    return os.path.join(lib, "VMC")


def vmc_backups(lib):
    """{card name: [(backup path, time it was taken, size), newest first]}"""
    import time
    out = {}
    base = os.path.join(_vmc_dir(lib), "backups")
    try:
        cards = sorted(os.listdir(base))
    except OSError:
        return out
    for card in cards:
        folder = os.path.join(base, card)
        rows = []
        try:
            for name in os.listdir(folder):
                if name.lower().endswith(".bin"):
                    full = os.path.join(folder, name)
                    try:
                        when = time.mktime(time.strptime(name[:15], "%Y%m%d-%H%M%S"))
                    except ValueError:
                        when = os.path.getmtime(full)
                    rows.append((full, when, os.path.getsize(full)))
        except OSError:
            continue
        if rows:
            out[card] = sorted(rows, key=lambda r: r[1], reverse=True)
    return out


def vmc_backup_pass(lib, keep=VMC_KEEP, force=None):
    """Copy every virtual card that changed since its last safety copy. Cards written to in
    the last minute are left for next time (a game may be saving). `force` names one card
    to copy regardless. Returns the names of the cards copied."""
    import time
    made = []
    try:
        names = [n for n in os.listdir(_vmc_dir(lib)) if n.lower().endswith(".bin")]
    except OSError:
        return made
    have = vmc_backups(lib)
    now = time.time()
    for name in names:
        card = name[:-4]
        src = os.path.join(_vmc_dir(lib), name)
        try:
            st = os.stat(src)
        except OSError:
            continue
        if st.st_size < 1024 * 1024:
            continue                                   # not a memory card
        if card != force:
            if now - st.st_mtime < VMC_QUIET:
                continue
            newest = have.get(card, [None])[0]
            if newest:
                try:
                    if abs(os.path.getmtime(newest[0]) - st.st_mtime) < 2 and newest[2] == st.st_size:
                        continue                       # unchanged since the last copy
                except OSError:
                    pass
        folder = os.path.join(_vmc_dir(lib), "backups", card)
        dest = os.path.join(folder, time.strftime("%Y%m%d-%H%M%S", time.localtime(now)) + ".bin")
        try:
            os.makedirs(folder, exist_ok=True)
            shutil.copy2(src, dest + ".part")          # copy2 keeps the card's own date on the copy
            if os.path.getsize(dest + ".part") != st.st_size:
                os.remove(dest + ".part")
                continue                               # it changed while being copied; next time
            os.replace(dest + ".part", dest)
            made.append(card)
        except OSError:
            try:
                os.remove(dest + ".part")
            except OSError:
                pass
            continue
        for old in vmc_backups(lib).get(card, [])[keep:]:
            try:
                os.remove(old[0])
            except OSError:
                pass
    return made


def vmc_restore(lib, card, backup_path):
    """Put a safety copy back as the card. The card as it is now is kept as a new safety copy first."""
    src = os.path.join(_vmc_dir(lib), card + ".bin")
    base = os.path.realpath(os.path.join(_vmc_dir(lib), "backups", card))
    if os.path.dirname(os.path.realpath(backup_path)) != base or not os.path.isfile(backup_path):
        raise OSError("that is not a safety copy of this card")
    if os.path.exists(src) and card not in vmc_backup_pass(lib, keep=VMC_KEEP + 1, force=card):
        raise OSError("the card as it is now could not be put aside first - nothing was changed")
    shutil.copyfile(backup_path, src + ".part")
    os.replace(src + ".part", src)
