# Credits

PS2 Games Network Loader is a helper for other people's work. It would not exist without:

| What | Used for | Licence | Source |
|---|---|---|---|
| **Open PS2 Loader (OPL)** | The program on the PS2 that plays the games. Not included; downloaded from its own releases page when you ask. | AFL-3.0 | https://github.com/ps2homebrew/Open-PS2-Loader |
| **hdl_dump** (`tools/hdl_dump.exe`) | Installing games on the PS2's internal hard drive | GPL-2.0 | https://github.com/ps2homebrew/hdl-dump |
| **pfsshell** (`tools/pfsshell.exe`, `libps2hdd.dll`) | Reading and writing the PS2 drive's own file system | GPL-2.0 (see `tools/pfsshell-COPYING.txt`) | https://github.com/ps2homebrew/pfsshell |
| **maxcso** (`tools/maxcso.exe`) | Compressing games to .zso | ISC | https://github.com/unknownbrackets/maxcso |
| **7-Zip reduced** (`tools/7zr.exe`) | Unpacking .7z downloads | LGPL-2.1 | https://www.7-zip.org |
| **Pillow** | Showing cover pictures (optional) | MIT-CMU | https://python-pillow.org |
| **PyInstaller** | Building the single .exe | GPL-2.0 with bootloader exception | https://pyinstaller.org |

The files in `tools/` are unmodified builds from those projects. They are run as separate
programs; their source code is at the links above.

Information the program looks up (only when you ask for it, and only a game's ID is sent):

- Game names, cover art, cheats, widescreen patches, themes and compatibility notes come from
  community projects, including the OPL compatibility list
  (https://github.com/ps2homebrew/Open-PS2-Loader-Compatibility-list) and the OPL art and
  cheat collections each feature names in its own window.
- PCSX2 (https://pcsx2.net) and ESR are downloaded from their own projects, not shipped here.

PlayStation and PS2 are trademarks of Sony Interactive Entertainment. This project is not
connected with Sony.
