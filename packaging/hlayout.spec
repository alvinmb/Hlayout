# HLayout - thick-film hybrid circuit layout
# Copyright (C) 2026 Alvin Brown
# SPDX-License-Identifier: GPL-3.0-or-later

# PyInstaller spec for HLayout, built per-OS in CI (see
# .github/workflows/build-installers.yml) with:
#   pyinstaller packaging/hlayout.spec
#
# Produces a onedir build at dist/hlayout/ on every platform, plus (on
# macOS only) a dist/HLayout.app bundle. The Windows/Linux packaging
# steps package dist/hlayout/ directly; the macOS step packages
# dist/HLayout.app into a .dmg.

import os
import sys
from pathlib import Path

from PyInstaller.utils.hooks import collect_all, collect_submodules

# Set by CI from the git tag (see .github/workflows/build-installers.yml);
# defaults to a placeholder for local/manual builds.
APP_VERSION = os.environ.get("HLAYOUT_VERSION", "0.0.0")

block_cipher = None
# SPECPATH is injected into the exec() namespace by PyInstaller itself
# (this file has no reliable __file__ once PyInstaller execs it).
ROOT = Path(SPECPATH).resolve().parent

datas = [
    # show_splash() (hlayout/gui/splash.py) looks for its image next to
    # itself, at hlayout/gui/assets/splash.png relative to the module's
    # own __file__ -- inside a frozen build that resolves under
    # _internal/hlayout/gui/assets/, so the bundled file has to land at
    # that same package-relative path, not the top-level
    # hlayout_splash.png (an unrelated, unused file at the repo root).
    # A missing splash image fails silently by design, which is exactly
    # why this was easy to ship wrong without any error to catch it.
    (str(ROOT / "hlayout" / "gui" / "assets" / "splash.png"), "hlayout/gui/assets"),
    # Help > User Manual opens docs/HLayout_User_Manual.pdf found next to
    # the hlayout package (App.user_manual_path()) -- in a frozen build
    # that's _internal/, so the PDF lands at _internal/docs/.
    (str(ROOT / "docs" / "HLayout_User_Manual.pdf"), "docs"),
    # Help > Command Reference opens docs/help.html the same way
    # (app_help.show_command_reference); without it the frozen build
    # only ever showed the plain-text fallback.
    (str(ROOT / "docs" / "help.html"), "docs"),
    # The source of the one module Numba compiles: Numba keeps the compiled
    # code where planar_kernel tells it (HLayout's own user folder, so a
    # portable copy leaves nothing on the PC) only if this file exists.
    (str(ROOT / "hlayout" / "scripting" / "planar_kernel.py"), "hlayout/scripting"),
    # The GPL asks that everyone who receives the program also gets a
    # copy of the licence, so every installer carries LICENSE.
    (str(ROOT / "LICENSE"), "."),
]
binaries = []
# Every hlayout module, not just the ones PyInstaller can trace: some
# windows are imported by name at the moment their menu item is clicked
# (__import__("hlayout.gui.autoroute_window", ...) in app_menubars.py),
# which static analysis can't see -- 1.0.1 shipped without
# autoroute_window and Tools > Autoroute... failed with
# ModuleNotFoundError on every installed copy. hlayout.examples are
# stand-alone scripts, not part of the app.
# collect_submodules imports the package in a separate Python that
# inherits this sys.path, and the repo root isn't on it in CI (pathex
# only applies to the Analysis below) -- without this it found nothing
# and the 1.0.2 build shipped without the windows all the same.
sys.path.insert(0, str(ROOT))
hiddenimports = collect_submodules("hlayout", filter=lambda m: not m.startswith("hlayout.examples"))
# fail the build, not the user: these are imported only by name
_by_name = ["hlayout.gui.autoroute_window", "hlayout.gui.autoplace_window",
            "hlayout.gui.header_pinout_window", "hlayout.gui.iopad_wizard",
            "hlayout.gui.solidcraft_window", "hlayout.gui.place_route_window"]
_missing = [m for m in _by_name if m not in hiddenimports]
if _missing:
    raise SystemExit(f"hlayout.spec: collect_submodules missed {_missing}")

# numba is optional from source (planar_kernel falls back to SciPy), so a
# build machine without it would quietly ship a router 10-20 times slower.
# PyInstaller's own hooks collect numba and llvmlite once they are there.
try:
    import numba  # noqa: F401
except ImportError:
    raise SystemExit("hlayout.spec: numba is not installed -- "
                     "pip install -r packaging/requirements.txt")

# gdstk and shapely both ship compiled extensions / bundled shared libs
# that PyInstaller's default import scan can miss -- pull in everything
# their own hooks know about explicitly rather than debugging a
# works-on-my-machine "DLL not found" at run time on a clean box.
def _not_tests(path_pair):
    # path_pair is (source_path, dest_dir); drop anything whose dest
    # sits under a "tests" package directory.
    return "tests" not in Path(path_pair[1]).parts


for pkg in ("gdstk", "shapely", "scipy"):
    d, b, h = collect_all(pkg)
    # collect_all() pulls in every submodule/data file it can find,
    # including each package's own bundled unit-test suite (at least
    # shapely.tests.* runs to hundreds of modules) -- harmless to
    # import but pure bloat in a shipped build, so drop "tests".
    # shapely.plotting is dropped too: HLayout does its own Tkinter
    # canvas rendering and never imports it, but it does a top-level
    # `import matplotlib.pyplot`, and matplotlib's own PyInstaller hook
    # then bundles *every* GUI backend importable in the build
    # environment -- if PyQt5/PySide happens to be installed on that
    # machine for some unrelated project, that's a multi-hundred-MB Qt5
    # binary drop into an app that never touches Qt or matplotlib.
    #
    # scipy is here explicitly (not left to PyInstaller's own bundled
    # scipy hook) because that hook doesn't yet know about every
    # submodule scipy's newer array-API compatibility shim touches --
    # trim_sim.py's `from scipy.sparse.linalg import spsolve` reaches
    # scipy._lib._array_api -> scipy._external.array_api_compat, and
    # the hook missed scipy._external.array_api_compat.numpy.fft
    # specifically, which crashed the Trim Simulator (and anything
    # else importing scipy.sparse.linalg) with a plain
    # ModuleNotFoundError at runtime, on a clean machine only -- it
    # can't show up in a dev environment where scipy is installed
    # normally, only in the frozen build. collect_all() bundles every
    # submodule it can find by scanning the installed package on disk,
    # not just what static analysis can trace through import
    # statements, so it isn't blind to this the way the hook is.
    datas += [p for p in d if _not_tests(p)]
    binaries += b
    hiddenimports += [m for m in h if "tests" not in m.split(".") and m != "shapely.plotting"]

a = Analysis(
    [str(ROOT / "hlayout_app.py")],
    pathex=[str(ROOT)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    # Belt-and-suspenders alongside dropping shapely.plotting above:
    # explicitly refuse matplotlib and every Qt binding it might drag
    # in, so a future stray import of any of these fails the build
    # loudly instead of silently ballooning it again.
    excludes=["matplotlib", "PyQt5", "PyQt6", "PySide2", "PySide6"],
    noarchive=False,
    cipher=block_cipher,
)
pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

def _windows_version_info(version):
    """Product name and version for hlayout.exe's Properties > Details
    tab. Code signing (SignPath) checks that every signed file carries
    the same product name and version, so they come from APP_VERSION."""
    import re
    from PyInstaller.utils.win32.versioninfo import (
        FixedFileInfo, StringFileInfo, StringStruct, StringTable,
        VarFileInfo, VarStruct, VSVersionInfo)
    nums = [int(n) for n in re.findall(r"\d+", version.split("-")[0])][:4]
    nums += [0] * (4 - len(nums))
    strings = [
        StringStruct("CompanyName", "Alvin Brown"),
        StringStruct("FileDescription", "HLayout - thick-film hybrid layout CAD"),
        StringStruct("FileVersion", version),
        StringStruct("InternalName", "hlayout"),
        StringStruct("LegalCopyright", "Copyright (C) Alvin Brown. GPL-3.0."),
        StringStruct("OriginalFilename", "hlayout.exe"),
        StringStruct("ProductName", "HLayout"),
        StringStruct("ProductVersion", version),
    ]
    return VSVersionInfo(
        ffi=FixedFileInfo(filevers=tuple(nums), prodvers=tuple(nums)),
        kids=[StringFileInfo([StringTable("040904B0", strings)]),
              VarFileInfo([VarStruct("Translation", [1033, 1200])])],
    )


version_info = None
if sys.platform == "win32":
    icon_file = str(ROOT / "packaging" / "icons" / "hlayout.ico")
    version_info = _windows_version_info(APP_VERSION)
elif sys.platform == "darwin":
    icon_file = str(ROOT / "packaging" / "icons" / "hlayout.icns")
else:
    icon_file = None

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="hlayout",
    debug=False,
    strip=False,
    upx=False,
    console=False,
    icon=icon_file,
    version=version_info,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.zipfiles,
    a.datas,
    strip=False,
    upx=False,
    name="hlayout",
)

if sys.platform == "darwin":
    app = BUNDLE(
        coll,
        name="HLayout.app",
        icon=icon_file,
        bundle_identifier="com.alvinmb.hlayout",
        info_plist={
            "CFBundleName": "HLayout",
            "CFBundleDisplayName": "HLayout",
            "CFBundleShortVersionString": APP_VERSION,
            "NSHighResolutionCapable": True,
        },
    )
