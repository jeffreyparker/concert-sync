# PyInstaller spec for the standalone concert-sync executable.
#
# Expects an LGPL *shared* ffmpeg build staged at $FFMPEG_DIR with this layout:
#   bin/ffmpeg[.exe], bin/ffprobe[.exe]   (+ the .dll files on Windows)
#   lib/lib*.so.N                          (Linux; found via RPATH $ORIGIN/../lib)
# Build:  FFMPEG_DIR=... pyinstaller packaging/concert-sync.spec
import os

ffdir = os.environ["FFMPEG_DIR"]
here = os.path.dirname(os.path.abspath(SPEC))  # noqa: F821 (provided by PyInstaller)

ff_files = []
for sub in ("bin", "lib"):
    d = os.path.join(ffdir, sub)
    if os.path.isdir(d):
        for name in sorted(os.listdir(d)):
            ff_files.append((os.path.join(d, name), f"ffmpeg/{sub}"))
ff_names = {os.path.basename(src).lower() for src, _ in ff_files}

a = Analysis(  # noqa: F821
    [os.path.join(here, "..", "concert_sync.py")],
    binaries=ff_files,
    excludes=["tkinter", "scipy", "matplotlib", "pandas"],
)
# PyInstaller's dependency scan finds ffmpeg's libraries a second time and would
# store copies at the top level; ffmpeg loads them from ffmpeg/lib (or ffmpeg/bin).
a.binaries = [b for b in a.binaries
              if not (os.path.basename(b[0]).lower() in ff_names and "/" not in b[0].replace("\\", "/"))]

pyz = PYZ(a.pure)  # noqa: F821
exe = EXE(  # noqa: F821
    pyz, a.scripts, a.binaries, a.datas, [],
    name="concert-sync",
    console=True,
    upx=False,
)
