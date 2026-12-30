# -*- mode: python ; coding: utf-8 -*-
# Build with:  build.bat      (or: python -m PyInstaller --noconfirm PS2Loader.spec)
tools = ['hdl_dump.exe', 'pfsshell.exe', 'libps2hdd.dll', 'maxcso.exe', '7zr.exe']

a = Analysis(
    ['ps2loader.py'],
    pathex=['.'],
    binaries=[('tools/' + name, 'tools') for name in tools],
    datas=[('ps2loader.ico', '.')],
    hiddenimports=['PIL.Image', 'PIL.JpegImagePlugin', 'PIL.PngImagePlugin', 'PIL.ImageTk', 'PIL._tkinter_finder'],
    hookspath=[], hooksconfig={}, runtime_hooks=[], excludes=[], noarchive=False, optimize=0,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz, a.scripts, a.binaries, a.datas, [],
    name='PS2Loader', debug=False, bootloader_ignore_signals=False, strip=False, upx=True,
    upx_exclude=[], runtime_tmpdir=None, console=False, disable_windowed_traceback=False,
    icon=['ps2loader.ico'],
)
