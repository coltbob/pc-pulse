"""Builds share\\PC Pulse.zip: a clean copy of PC Pulse to give a friend.
Only the program files listed below go in (an allow-list), so keys, history, logs and the browser profile
(config.json, pulse.db, voice.log, window-profile, ...) can never be included by accident.
Run it with "Make share zip.bat" (or: python make_share_zip.py)."""
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
FILES = ["app.py", "README.md", "START HERE.md", "CLAUDE.md", "config.example.json", "requirements.txt",
         "Start PC Pulse.bat", "Make share zip.bat", "make_share_zip.py", "pcpulse.ico"]
FOLDERS = ["static", "tests"]
SKIP = {"__pycache__"}


def files():
    for f in FILES:
        if (ROOT / f).is_file():
            yield ROOT / f
    for d in FOLDERS:
        for p in sorted((ROOT / d).rglob("*")):
            if p.is_file() and not SKIP & set(p.relative_to(ROOT).parts) and p.suffix != ".pyc":
                yield p


def main():
    out = ROOT / "share" / "PC Pulse.zip"
    out.parent.mkdir(exist_ok=True)
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for p in files():
            z.write(p, Path("PC Pulse") / p.relative_to(ROOT))
    print(f"Made {out}  ({out.stat().st_size // 1024} KB). Send that file to your friend.")


if __name__ == "__main__":
    main()
