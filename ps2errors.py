"""What does the error on the PS2 screen mean?

Open PS2 Loader (OPL) shows some problems as a number and a short line, for
example "300: Cannot connect to SMB server.". This module turns the number,
or a piece of the message, into plain words and things to try.

Where the numbers come from (OPL source, master = v1.2.0 Beta rev 2271):
    include/iosupport.h   enum ERROR_CODE - the numbers
    src/ethsupport.c      ethSMBConnect(), ethInitApplyConfig(),
                          ethDisplayErrorStatus() - network errors
    src/hddsupport.c      hddLoadModules(), hddLoadSupportModules() - drive errors
    src/bdmsupport.c      bdmLaunchGame() - "fragmented" / "could not run"
    src/opl.c             setErrorMessageWithCode(), handleLwnbdSrv()
    lng_tmpl/_base.yml    the words on the screen ("%d: ..." gets the number)

The advice fits THIS program: the games are served by PS2 Loader itself (its
own small game server on a port of your choice), not by Windows file sharing,
so nothing here says to change Windows features.

    explain(300)                      -> one dict
    explain("cannot log into", cfg)   -> the same, with your own settings in the steps
    all_errors()                      -> every known error, for a list
"""
import re

# Words used in the steps when the program's settings are not passed in.
_PLAIN = {
    "settings": "Address, Port, Share, User and Password exactly as shown in the box "
                "at the bottom left of PS2 Loader",
    "addr": "this PC's address (shown in the box at the bottom left of PS2 Loader)",
    "port": "the Port shown in PS2 Loader",
    "share": "the Share name shown in PS2 Loader",
    "user": "the User shown in PS2 Loader",
    "pw": "the same Password as in PS2 Loader (leave it empty if PS2 Loader has none)",
    "ps2": "the PS2's address",
}

_OPEN = "On the PC, check PS2 Loader is open and shows 'Game server: RUNNING'. It must stay open while you play."
_FIREWALL = "In PS2 Loader click 'Allow PS2 through firewall...' and answer Yes."
_WHATS_WRONG = "Still stuck? Click 'What's wrong?' in PS2 Loader - it tests each part and says which one fails."
_RETRY = "Then on the PS2 open OPL's ETH Games list again (or restart OPL)."
_CABLE = ("Check the network cable is pushed in at both ends (PS2 and router/switch) "
          "and the lights by the socket are on.")

# (code or None, OPL's words, short title, what it means, steps, words to recognise it by)
_TABLE = [
    # ---- network ----
    (300, "300: Cannot connect to SMB server.",
     "The PS2 cannot reach the game server on the PC",
     "The PS2's network works, but nothing answered at the PC address and port typed into OPL. "
     "The PC is off, PS2 Loader is closed, the firewall is in the way, or the address or port is wrong.",
     [_OPEN,
      "In OPL > Network Settings (PC section) set Address to {addr} and Port to {port}. "
      "Use 'Address Type: IP', not NetBIOS.",
      _FIREWALL,
      "If this PC's address has changed since it last worked, type the new one into OPL "
      "(PS2 Loader shows the current address in the box at the bottom left).",
      _RETRY, _WHATS_WRONG],
     ("cannot connect to smb", "cannot connect")),
    (301, "301: Cannot log into SMB server.",
     "The game server refused the user name or password",
     "The PS2 reached PS2 Loader, but the User or Password typed into OPL does not match.",
     ["In OPL > Network Settings (PC section) set User to {user} and Password to {pw}.",
      "Capital and small letters count. Retype both rather than trusting what is there.",
      "Easiest fix: clear the Password box in PS2 Loader, click Apply, and clear the Password in OPL too - "
      "then any login is accepted.",
      _RETRY],
     ("cannot log into", "cannot log in", "log into smb", "logon", "login")),
    (302, "302: Network startup error.",
     "The game server stopped answering just after login",
     "The PS2 logged in, then its test message got no answer. Usually a shaky connection "
     "or PS2 Loader was restarted at that moment.",
     [_OPEN, _CABLE, "Restart OPL on the PS2 and try again.", _WHATS_WRONG],
     ()),
    (303, "303: Cannot open SMB share.",
     "The share name in OPL is wrong",
     "The PS2 logged in fine, but the Share name typed into OPL is not the one PS2 Loader offers "
     "(or the Share box in OPL is empty).",
     ["In OPL > Network Settings (PC section) set Share to {share} - spelled exactly the same.",
      "Do not put \\ or / or the PC's name in front of it - just the share name.",
      _RETRY],
     ("cannot open smb share", "cannot open share", "open smb share")),
    (304, "304: Cannot list SMB shares.",
     "The Share box in OPL is empty",
     "With no Share name, OPL asks the server for a list of shares, and that did not work.",
     ["In OPL > Network Settings (PC section) type the Share name: {share}.",
      "Save the settings in OPL, then open the ETH Games list again."],
     ("cannot list smb shares", "list smb shares", "list shares")),
    (305, "305: Cannot list games.",
     "The PS2 connected, but could not read the games list",
     "Login and share are right, but reading the games folder failed. The games folder may be "
     "missing (a NAS or USB drive that is off), or the connection dropped.",
     ["In PS2 Loader check the games folder at the top still opens and the games are listed.",
      "If the games are on a NAS or USB drive, check it is switched on, then click 'Restart server'.",
      _CABLE, _RETRY, _WHATS_WRONG],
     ("cannot list games", "list games")),
    (310, "310: No network connection.",
     "The PS2's network cable is not connected",
     "The PS2 has a network adaptor but sees no link - no cable, a bad cable, or the "
     "router/switch at the other end is off.",
     [_CABLE,
      "Try another cable or another socket on the router.",
      "If it only fails sometimes: in OPL > Network Settings try 'Ethernet Link Mode' "
      "100Mbit full-duplex instead of Auto.",
      "Restart OPL after fixing it."],
     ("no network connection",)),
    (311, "311: DHCP server unavailable.",
     "The PS2 could not get an address from the router",
     "OPL is set to get its address automatically (DHCP) and the router did not give one.",
     ["Check the router is on and the cable goes to it.",
      "Or give the PS2 a fixed address: OPL > Network Settings, PS2 section, 'IP Address Type: Static', "
      "IP {ps2}, Mask 255.255.255.0, Gateway = your router's address.",
      "Restart OPL after changing it."],
     ("dhcp",)),
    (200, "200: No network adaptor detected.",
     "OPL cannot find the PS2's network adaptor",
     "The network part of the PS2 did not start. On a fat PS2 the Network Adaptor on the back "
     "is missing or loose; on a slim PS2 the built-in socket is not answering.",
     ["Switch the PS2 off. On a fat PS2, push the Network Adaptor firmly in and tighten its two screws.",
      "Switch on and start OPL again.",
      "If it still fails, the adaptor may be faulty or a type OPL does not support."],
     ("no network adaptor", "network adaptor", "network adapter")),
    (201, "201: Network startup error.",
     "OPL's network file-sharing part did not load",
     "A piece of OPL itself failed to start. It is not a settings problem.",
     ["Switch the PS2 off and on, then start OPL again.",
      "If it keeps happening, copy OPL to the memory card again (the OPL file may be damaged)."],
     ()),
    (100, "100: Network startup error.",
     "The network has not started yet",
     "OPL was asked for the network before it had finished starting it.",
     ["Wait a few seconds and open the ETH Games list again.",
      "In OPL > Settings set 'ETH Start Mode' (network start) to Auto so it starts by itself.",
      "If it stays, restart OPL."],
     ("network startup error",)),
    # ---- the PS2's own hard drive ----
    (400, "400: HardDisk Drive not detected.",
     "OPL cannot find the hard drive adaptor",
     "The part of the PS2 that the hard drive plugs into did not answer.",
     ["Switch the PS2 off. Push the Network Adaptor (with the drive on it) firmly in and tighten its screws.",
      "Check the drive is fully pushed onto the adaptor's connector.",
      "If you do not use a hard drive in the PS2: OPL > Settings, set 'HDD (APA) Start Mode' to Off - "
      "the message goes away and network games still work."],
     ()),
    (401, "401: HardDisk Drive not detected.",
     "The adaptor is there, but no hard drive answers",
     "OPL found the adaptor but the drive on it did not respond - no drive, not pushed in, "
     "no power, or a drive the adaptor cannot use.",
     ["Switch the PS2 off and reseat the drive on the adaptor.",
      "A SATA drive needs a SATA-type adaptor (or a converted one); an old IDE adaptor cannot use it.",
      "If you do not use a hard drive in the PS2: OPL > Settings, set 'HDD (APA) Start Mode' to Off."],
     ()),
    (221, "221: HardDisk Drive not detected.",
     "OPL's hard drive part did not load",
     "The piece of OPL that reads PS2-format drives failed to start, usually because the drive "
     "did not answer properly.",
     ["Switch the PS2 off, reseat the drive and adaptor, and start OPL again.",
      "In PS2 Loader use 'Check the PS2 drive' to see whether the drive is still readable.",
      "If you do not use a hard drive in the PS2: OPL > Settings, set 'HDD (APA) Start Mode' to Off."],
     ("drive not detected", "disk drive not detected", "not detected")),
    (222, "222: HardDisk Drive not formatted.",
     "The drive is there but is not in PS2 format",
     "OPL found the drive but could not start the PS2 file system on it. The drive is new, was "
     "used in a PC, or its PS2 format is damaged.",
     ["In PS2 Loader use 'Check the PS2 drive' - it says what is on the drive without changing it.",
      "A new or PC drive must be formatted for the PS2 first (for example with wLaunchELF's "
      "HddManager on the PS2). Formatting wipes the drive.",
      "If the drive used to work and has games on it, do NOT format it yet - check it first."],
     ("not formatted",)),
    # ---- messages without a number ----
    (None, "Error, the game is fragmented.",
     "The game file is in too many pieces on the USB drive",
     "On a USB drive (or SD card) OPL needs each game in 64 pieces or fewer. This one is "
     "scattered into more. It has nothing to do with network games.",
     ["Put the USB drive in the PC and use PS2 Loader's Game tools > 'Put games on a USB drive...' to send the game again - "
      "it copies games so they stay in one piece.",
      "Or copy the game off the drive, delete it there, and copy it back while nothing else is writing to the drive.",
      "A drive that is nearly full fragments more - free some space first."],
     ("fragmented", "game is fragmented")),
    (None, "Error, could not run the item.",
     "OPL could not open the game's file",
     "The game is in the list, but its file could not be opened when you pressed start. On a "
     "USB drive the file is missing or damaged, or the drive was pulled out.",
     ["Check the USB drive is still plugged in, then refresh the list in OPL (SELECT) and try again.",
      "Copy the game onto the drive again with PS2 Loader.",
      "For a game cut into parts (ul.), all parts must be on the drive - send it again if unsure."],
     ("could not run", "run the item", "run the game")),
    (None, "Error accessing VMC <name>. Continue with the Memory Card in slot <n>?",
     "The virtual memory card for this game cannot be opened",
     "The game is set to save to a memory card FILE (a 'VMC'), and OPL cannot find or read that file. "
     "Answering Yes starts the game using the real memory card instead.",
     ["Press Yes (X) to play now with the real memory card.",
      "To stop the question: in OPL highlight the game, press Triangle > Game Settings > Configure VMC, "
      "and either create the card there or set the slot back to 'not set'.",
      "For network games the card file lives in the VMC folder of the games folder on the PC - "
      "check PS2 Loader is open and that folder exists."],
     ("error accessing vmc", "accessing vmc", "vmc")),
    (None, "VMC <name> file is fragmented. Continue with Memory Card in slot <n>?",
     "The virtual memory card file is in too many pieces",
     "The memory card file on the USB drive or PS2 hard drive is scattered in more pieces than OPL can follow.",
     ["Press Yes (X) to play now with the real memory card.",
      "On a USB drive: copy the VMC file to the PC, delete it on the drive, and copy it back.",
      "Or make a new card in OPL (Triangle > Game Settings > Configure VMC)."],
     ("vmc file is fragmented", "file is fragmented")),
    (None, "Invalid VMC file, size is incorrect.",
     "The virtual memory card file is the wrong size",
     "OPL found a memory card file with that name, but it is not a whole card "
     "(a copy that was cut short, or not a card file at all).",
     ["In OPL's VMC screen for the game choose a different name, or delete and create the card again.",
      "Creating a new card makes an EMPTY one - copy saves over first if you need them."],
     ("invalid vmc", "size is incorrect")),
    (None, "Failed to start NBD Server.",
     "OPL could not share the PS2's hard drive over the network",
     "'Start NBD Server' is what lets PS2 Loader send games to the PS2's own hard drive. "
     "It could not start - usually the network is not up or there is no drive.",
     ["Check the network works first: OPL's ETH Games list should open without an error.",
      "Check OPL sees the hard drive (the HDD Games list opens).",
      "Restart OPL and choose 'Start NBD Server' again; wait for 'NBD Server running...'."],
     ("nbd", "failed to start nbd")),
    (None, "Error writing settings!",
     "OPL could not save its settings",
     "OPL saves settings to the memory card, USB drive or hard drive it started from, and the save failed.",
     ["Check a memory card with a little free space is in slot 1.",
      "If OPL keeps its settings on a USB drive, check it is plugged in and not write-protected.",
      "Try 'Save Changes' again."],
     ("writing settings", "error writing")),
    (None, "Error: failed to load cheat file.",
     "The cheat file for this game could not be read",
     "Cheats are switched on for the game, but its cheat file is missing or not in the right format.",
     ["In PS2 Loader open Game tools > 'Cheats for this game...' and click Save again.",
      "Or switch cheats off for the game in OPL (Triangle > Game Settings > Cheat Settings)."],
     ("cheat",)),
]

# Numbers OPL never shows by themselves, grouped, for a number that is not in the table.
_FAMILIES = (
    (range(100, 200), "a network start-up problem"),
    (range(200, 220), "a network start-up problem inside OPL"),
    (range(220, 300), "a hard drive start-up problem inside OPL"),
    (range(300, 400), "a network problem"),
    (range(400, 500), "a hard drive problem"),
)


def _words(cfg):
    """The bits that go into the steps: the user's own settings when cfg is given."""
    if not cfg:
        return dict(_PLAIN)
    w = dict(_PLAIN)
    port = str(cfg.get("port") or "").strip()
    share = str(cfg.get("share") or "").strip()
    user = str(cfg.get("user") or "").strip()
    pc = str(cfg.get("pc_ip") or "").strip()
    ps2 = str(cfg.get("ps2_ip") or "").strip()
    if pc:
        w["addr"] = pc
    if port:
        w["port"] = port
    if share:
        w["share"] = share
    if user:
        w["user"] = user
    if ps2:
        w["ps2"] = ps2
    if "password" in cfg:
        w["pw"] = ("the password typed in PS2 Loader" if cfg.get("password")
                   else "empty (PS2 Loader has no password set)")
    return w


def _entry(row, cfg=None):
    code, shown, title, means, steps, _keys = row
    w = _words(cfg)
    return {"known": True, "code": code, "shown": shown, "title": title, "means": means,
            "fix": [s.format(**w) for s in steps]}


def _clean(text):
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


def explain(code_or_text, cfg=None):
    """Explain an OPL error. Give the number (300 or "300") or a piece of the message.
    cfg is the program's settings (ps2_ip, port, share, user, password, and "pc_ip" if
    known); with it the steps name the real values.
    Returns {"known", "code", "shown", "title", "means", "fix": [steps]}."""
    by_code = {row[0]: row for row in _TABLE if row[0] is not None}
    text = "" if code_or_text is None else str(code_or_text).strip()
    code = None
    if isinstance(code_or_text, int) and not isinstance(code_or_text, bool):
        code = code_or_text
    else:
        numbers = [int(n) for n in re.findall(r"(?<!\d)\d{3}(?!\d)", text)]
        known = [n for n in numbers if n in by_code]
        if known:
            code = known[0]
        elif numbers and not re.search(r"[a-z]{3}", text.lower()):
            code = numbers[0]                       # only a number was typed, and it is not in the table
    if code in by_code:
        return _entry(by_code[code], cfg)

    wanted = _clean(text)
    if code is None and wanted:
        best, best_len = None, 0
        for row in _TABLE:
            for key in (_clean(row[1]),) + tuple(_clean(k) for k in row[5]):
                if key and (key in wanted or (len(wanted) >= 4 and wanted in key)) and len(key) > best_len:
                    best, best_len = row, len(key)
        if best:
            return _entry(best, cfg)

    w = _words(cfg)
    family = next((name for span, name in _FAMILIES if code is not None and code in span), None)
    if family:
        title = f"Error {code} is not in the list, but its number means {family}"
        means = ("OPL groups its error numbers: 100-219 and 300-399 are about the network, "
                 "220-299 and 400-499 about the PS2's own hard drive.")
    else:
        title = "That error is not in the list"
        means = "PS2 Loader does not know this message. The steps below fix most connection problems."
    return {"known": False, "code": code, "shown": text, "title": title, "means": means,
            "fix": [_OPEN,
                    f"In OPL > Network Settings (PC section) check: {_settings(w, cfg)}.",
                    _FIREWALL, _CABLE, _WHATS_WRONG]}


def _settings(w, cfg):
    if not cfg:
        return w["settings"]
    return f"Address {w['addr']}, Port {w['port']}, Share {w['share']}, User {w['user']}, Password {w['pw']}"


def all_errors():
    """Every known error, network first, then hard drive, then the ones without a number."""
    return [_entry(row) for row in _TABLE]


if __name__ == "__main__":
    import sys
    for arg in sys.argv[1:] or ["300"]:
        e = explain(arg)
        print(f"{e['shown']}\n  {e['title']}\n  {e['means']}")
        for n, step in enumerate(e["fix"], 1):
            print(f"   {n}. {step}")
