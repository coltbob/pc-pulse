"""Runs Bobby's command parser (parseCmd in static/index.html) in headless Microsoft Edge, so the real JavaScript
is tested without installing Node. Only the block between /*PARSE_START*/ and /*PARSE_END*/ (plus the installed-games
helper right above it) is copied out; nothing else from the page runs."""
import html
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
GAMES = ["Terraria", "Deadlock", "Rust", "Rocket League", "Marvel Rivals", "Counter-Strike 2"]
EDGE_PATHS = [r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe", r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"]


def edge():
    return next((p for p in EDGE_PATHS if os.path.exists(p)), None)


def parser_source(index=None):
    src = (index or ROOT / "static" / "index.html").read_text(encoding="utf-8")
    start, end = src.index("let GAMES=[];"), src.index("/*PARSE_END*/")
    block = src[start:end]
    return "\n".join(l for l in block.splitlines() if not l.startswith("fetch(\"/api/games\")"))


def run_parse(phrases, name="Bobby", games=GAMES, last_game=None, index=None, fn="parseCmd"):
    """[phrase] -> [intent dict] using the page's own parseCmd (or splitCmds: [phrase] -> [[intent dict, ...]])."""
    js = (parser_source(index) + "\n" +
          f"GAMES={json.dumps(games)};var LAST={json.dumps({'game': last_game} if last_game else None)};\n"
          f"const out={json.dumps(phrases)}.map(p=>{{try{{return {fn}(p,{json.dumps(name)})}}catch(e){{return{{intent:'ERROR',msg:String(e)}}}}}});\n"
          "document.getElementById('out').textContent=JSON.stringify(out);")
    tmp = Path(tempfile.mkdtemp(prefix="pcpulse-js-"))
    try:
        page = tmp / "t.html"
        page.write_text("<!doctype html><meta charset=utf-8><pre id=out>NOT RUN</pre><script>" + js.replace("</script", "<\\/script") + "</script>", encoding="utf-8")
        r = subprocess.run([edge(), "--headless=new", "--disable-gpu", "--no-first-run", "--user-data-dir=" + str(tmp / "prof"),
                            "--dump-dom", page.as_uri()], capture_output=True, text=True, encoding="utf-8", timeout=90)
        body = r.stdout.split("<pre id=\"out\">", 1)[1].split("</pre>", 1)[0]
        return json.loads(html.unescape(body))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    import sys
    for p, c in zip(sys.argv[1:], run_parse(sys.argv[1:])):
        print(p, "->", c)
