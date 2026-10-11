# -*- mode: python ; coding: utf-8 -*-


a = Analysis(
    ['app.py'],
    pathex=[],
    binaries=[],
    datas=[('resources', 'resources')],
    hiddenimports=['engine', 'engine.common', 'engine.abc_local', 'engine.codex_wrap', 'engine.ydrive', 'engine.diagnose', 'engine.cursor_ssh', 'engine.ports', 'engine.cisco', 'engine.roles', 'engine.captive', 'engine.problems', 'shlex', 'argparse', 'uuid', 'hashlib', 'contextlib', 'json', 'pathlib', 'urllib', 'urllib.parse', 'select', 'struct'],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='NetRepairToolkit',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=['D:/UserData/Desktop/网络检修工具/assets/app.ico'],
    manifest='D:/UserData/Desktop/网络检修工具/assets/app.manifest',
)
