"""Replays every command in voice.log through the same steps the live app uses:
backend (wake-phrase strip, hush, clip) -> page parser (parseCmd) -> the junk filter in handle().
Usage: python tests/replay_voice_log.py [out.json] [path/to/index.html]"""
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import app  # noqa: E402
from js_harness import run_parse  # noqa: E402

def junk_words(index=None):
    """The page's own JUNK_WORDS list (handle() drops wake-word commands made only of these)."""
    src = Path(index or app.ROOT / "static" / "index.html").read_text(encoding="utf-8")
    body = src[src.index("const JUNK_WORDS=new Set(("):]
    body = body[:body.index(").split(")]
    return set(" ".join(re.findall(r'"([^"]*)"', body)).split())


def log_commands(path=app.ROOT / "voice.log"):
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        m = re.match(r"\S+ \S+ command: (.*)$", line)
        if m and m.group(1) != "(nothing)":
            out.append(m.group(1))
    return out


def pipeline(cmds, index=None, wake_name="bobby"):
    phrases = app.wake_phrases(wake_name) + app.wake_phrases("pulsebob") + app.wake_phrases("pulse")
    stage, to_parse = [], []
    for c in cmds:
        t = app.strip_wake(c, phrases)
        if not t:
            stage.append(("wake-again", t))
        elif app.is_hush(t):
            stage.append(("HUSH (backend)", t))
        elif app.is_clip(t):
            stage.append(("CLIP (backend)", t))
        else:
            stage.append((None, t))
            to_parse.append(t)
    JUNK = junk_words(index)
    parsed = iter(run_parse(to_parse, index=Path(index) if index else None))
    rows = []
    for c, (kind, t) in zip(cmds, stage):
        if kind:
            rows.append({"said": c, "result": kind})
            continue
        p = next(parsed)
        if p["intent"] == "unknown" and len([w for w in re.sub(r"[^a-z ]", " ", t.lower()).split() if w not in JUNK]) < 2:
            res = "ignored (junk)"
        else:
            res = p["intent"] + "".join(f" {k}={v}" for k, v in p.items() if k != "intent")
        rows.append({"said": c, "result": res})
    return rows


if __name__ == "__main__":
    rows = pipeline(log_commands(), sys.argv[2] if len(sys.argv) > 2 else None)
    if len(sys.argv) > 1:
        Path(sys.argv[1]).write_text(json.dumps(rows, indent=1), encoding="utf-8")
    for r in rows:
        print(f"{r['said'][:70]:<72} -> {r['result']}")
