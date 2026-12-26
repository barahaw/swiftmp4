# Build script for SwiftMP4 (PyInstaller, single EXE, no console)
# Bundles ffmpeg.exe and ffprobe.exe if they are found next to this script or on PATH.

import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DIST = ROOT / "dist"
BUILD = ROOT / "build"

def find_bin(name: str) -> Path | None:
    exe = f"{name}.exe" if os.name == "nt" else name
    local = ROOT / exe
    if local.exists():
        return local
    on_path = shutil.which(exe)
    if on_path:
        return Path(on_path)
    return None

def main():
    ffmpeg = find_bin("ffmpeg")
    ffprobe = find_bin("ffprobe")
    if not ffmpeg or not ffprobe:
        print("ERROR: ffmpeg/ffprobe not found. Place ffmpeg.exe and ffprobe.exe next to build_exe.py or install them on PATH.")
        sys.exit(1)

    # Stage binaries into a bundle folder so PyInstaller can include them cleanly
    bundle_dir = ROOT / "_bundle"
    if bundle_dir.exists():
        shutil.rmtree(bundle_dir)
    bundle_dir.mkdir(parents=True)
    shutil.copy2(ffmpeg, bundle_dir / ffmpeg.name)
    shutil.copy2(ffprobe, bundle_dir / ffprobe.name)
    print(f"Bundling: {ffmpeg} and {ffprobe}")

    sep = ";" if os.name == "nt" else ":"
    add_data = f"{bundle_dir}{sep}."

    cmd = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onefile",
        "--windowed",
        "--name", "SwiftMP4",
        "--collect-data", "customtkinter",
        "--add-binary", f"{bundle_dir / ffmpeg.name}{sep}.",
        "--add-binary", f"{bundle_dir / ffprobe.name}{sep}.",
        str(ROOT / "swiftmp4.py"),
    ]
    print("Running:", " ".join(cmd))
    r = subprocess.run(cmd, cwd=str(ROOT))
    if r.returncode != 0:
        sys.exit(r.returncode)
    exe = DIST / ("SwiftMP4.exe" if os.name == "nt" else "SwiftMP4")
    print(f"Built: {exe} ({exe.stat().st_size / (1024*1024):.1f} MB)")
    # cleanup staging
    shutil.rmtree(bundle_dir, ignore_errors=True)

if __name__ == "__main__":
    main()
