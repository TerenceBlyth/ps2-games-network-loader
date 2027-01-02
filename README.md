# PS2 Games Network Loader

A Windows program that gets your PlayStation 2 game backups from your PC to your console,
using [Open PS2 Loader (OPL)](https://github.com/ps2homebrew/Open-PS2-Loader) on the PS2.

Windows 10 and 11 no longer accept the old-style network logins a PS2 makes, which is why
"share a folder" guides stop working. This program runs its own small game server instead, so
there is nothing to change in Windows.

![Main window](docs/main.png)

> **For your own discs.** This is a tool for playing backups of games you own. It contains no
> games and no Sony software, and it does not help you download games.

## What it does

- **Play over the network.** Point it at a folder of `.iso` files; the PS2 reads them while you play.
- **Send games to the PS2's internal hard drive**, over the network or with the drive plugged into the PC. Each game's cover, settings and cheats follow it, a check finds and repairs missing covers, and the send queue shows each game's cover. Games can be added to a send that is already running, and waiting ones taken out again. The check after a send can be skipped for one game or for the rest of the queue if you cannot wait. Sends run at about 1.5 MB/s over the network (measured on a real PS2), and the time estimate learns from each send. Large dual-layer games work too: a 7.94 GB test image was sent in 89 minutes at a steady speed and read back identical.
- **Look inside the PS2's hard drive**: browse its folders and files (OPL settings, art, virtual memory cards, and the files on each installed game's disc) and copy them to the PC. Text files such as OPL's settings can be opened, and those on `+OPL` changed and saved back (the old file is kept and the change can be undone).
- **Put games on a USB stick** in the format OPL wants (large games are split automatically).
- **Tidy the library**: names, cover art, duplicates, bad-copy check, `.zso` compression. Right-click a game for a menu of the common actions; the send queue and the list of games on the PS2 hard drive have right-click menus too (rename, delete, check, copy to the PC, settings ...).
- **Status lights** show at a glance whether the server, the PS2, the games link and the PS2 drive are ready. A moving bar and a counting line show that a job such as a delete is still working.
- **Network speed test**: checks the link to the PS2 (cable or Wi-Fi, lost messages, how fast a game is being read) and says what to fix when games stutter.
- **"What's wrong?"** tests each part and says in plain words what to fix. It also explains OPL's error numbers (300, 301 ...).
- Extras: PS1 games (POPStarter), cheats, widescreen patches, per-game fixes, virtual memory cards with dated safety copies, memory card backup, themes, OPL updates, a disc file for burning (ESR), notes and favourites, light and dark look.

![What's wrong?](docs/whats-wrong.png)

## What you need

- A PS2 that can already start OPL (for example with Free McBoot) and is on your home network.
- A Windows 10 or 11 PC on the same network.

## Quick start

1. Download `PS2Loader.exe` from the [Releases](../../releases) page and put it in a folder of its own.
2. Run it. Windows may warn about an "unknown publisher" because the file is not signed; choose **More info > Run anyway**.
3. Choose your **Games folder** and add your `.iso` files.
4. Click **Allow PS2 through firewall...** and answer Yes.
5. On the PS2, open OPL > **Network Settings** and type in the values shown at the bottom left of the program. Save, then open the **ETH Games** list.

Leave the program open while you play. The **Setup guide** button walks through the same steps.

## If it will not start

If the window flashes and disappears, or nothing happens at all:

- **Antivirus or Smart App Control.** The exe is not signed, so security software may stop it
  without saying much. Look in Windows Security > Protection history, or in your antivirus's
  quarantine list. On Windows 11, Smart App Control (Windows Security > App & browser control)
  blocks unsigned programs outright when it is switched on.
- **Put it in a folder of its own**, such as `C:\PS2Loader`, rather than running it from inside
  a zip file or a network drive.
- **If a message says it could not start**, it saves a file called `PS2Loader-crash.txt`.
  Please open an Issue and attach that file.

## What has been tested

Honest status, so you know what to expect:

| Tested on a real PS2 | Tested only on the PC (test images and copies) |
|---|---|
| Playing games over the network (OPL 1.2.0 Beta) | USB stick copies, plugged-in drive mode |
| Installing a game on the internal hard drive over the network | Burning with ESR, PS1 games, cheats, themes, apps |
| Finding the PS2 on the network | Drive health check, PSBBN-style drive detection, NAS help |
| Covers, settings and cheats following each game onto the hard drive; the cover check and repair | Saving an edited text file back to `+OPL` |
| PS2 drive explorer: browsing, opening and copying files | Network speed test, Mode 1 for compressed games |
| One kept connection to the PS2; sending in 512 KB pieces (twice as fast), with check | Skipping the check from the send queue menu |
| A dual-layer-size send: 7.94 GB of random data in 89 min at 1.52 MB/s, read back identical | Right-click menu on the PS2 hard drive list |

If something on the right-hand side fails for you, please open an Issue and say what you saw.

**OPL's NBD server accepts only five connections each time it is started** (measured on a real PS2 with
OPL 1.2.0 Beta: it never frees a connection that has used the drive, and then refuses new ones while still
showing "NBD Server running"). This program therefore keeps one connection for as long as it is open, and
the PS2 hard drive light shows how many are used. When five are used, stop and start the NBD server on the PS2.
Closing the program gives its connection up, so it offers to hide by the clock instead.

**Take care with the PS2 hard drive features.** They write to the drive. The program keeps an
undo copy of what it changes, but back up anything you cannot replace first.

## Running from the source code

You need a recent Python 3 (it is built and tested with 3.15). Nothing else is required; installing `pillow` adds cover pictures.

```
python ps2loader.py
```

To build the exe yourself, run `build.bat`.

## Your privacy

Your settings, password, notes and play history are kept in files beside the program and are
never sent anywhere. When you ask for cover art, cheats or game details, only the game's ID
(such as `SLUS_203.12`) is sent to the public project that holds them.

## Licence and credits

GPL-3.0, see [LICENSE](LICENSE). The helper tools in `tools/` belong to their own projects and
keep their own licences, see [CREDITS.md](CREDITS.md).
