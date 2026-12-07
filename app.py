"""PC Pulse: local system monitor, Steam playtime tracker and game-mode booster (Windows first).
Runs on 127.0.0.1 only. Open http://localhost:5055 after starting."""
import collections
import datetime as dt
import io
import json
import os
import random
import re
import shutil
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import webbrowser
from pathlib import Path
from zoneinfo import ZoneInfo

import psutil
import requests
from flask import Flask, Response, jsonify, request, send_from_directory

ROOT = Path(__file__).parent
CFGFILE = ROOT / "config.json"
CFG = json.loads(CFGFILE.read_text()) if CFGFILE.exists() else {}
ALERT_CFG = {"cpu_temp": 90, "gpu_temp": 85, "cooldown_min": 10, **CFG.get("alerts", {})}
# Weekly temp-file clean. weekday 0 = Monday. "local" = this PC's own clock (daylight saving included), so it is
# right on any friend's PC; a zone name like "America/Boise" in config.json still works.
SCHED = {"enabled": True, "weekday": 0, "hour": 11, "minute": 0, "tz": "local", **CFG.get("autoclean", {})}
URL = "http://localhost:5055"
SHOW_BOOT = CFG.get("show_at_boot", True)  # open the window when Windows starts (False = tray only)
ICON = ROOT / "pcpulse.ico"
WINDOW_PROFILE = ROOT / "window-profile"
LHM_URL = CFG.get("lhm_url", "http://localhost:8085/data.json")
STEAM_KEY, STEAM_ID = CFG.get("steam_api_key", ""), CFG.get("steam_id64", "")
DB, REPORTS = ROOT / "pulse.db", ROOT / "reports"
NOWIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)
GUID = r"([0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12})"
HIGH = "8c5e7fda-e8bf-4a96-9a85-a6e23a8c635c"
ULTIMATE = "e9a42b02-d5df-448d-aa00-03f14749eb61"
# Never offered for closing, even if they use lots of memory.
PROTECTED = {"system", "registry", "smss.exe", "csrss.exe", "wininit.exe", "services.exe", "lsass.exe",
             "svchost.exe", "winlogon.exe", "explorer.exe", "dwm.exe", "python.exe", "pythonw.exe",
             "steam.exe", "steamwebhelper.exe", "msmpeng.exe", "audiodg.exe", "fontdrvhost.exe",
             "taskmgr.exe", "memcompression", "nvidia-smi.exe", "librehardwaremonitor.exe",
             # browsers show the dashboard, so they are never offered for closing
             "chrome.exe", "msedge.exe", "firefox.exe", "brave.exe", "opera.exe", "vivaldi.exe", "arc.exe",
             "msedgewebview2.exe", "iexplore.exe"}

app = Flask(__name__, static_folder=str(ROOT / "static"))


@app.errorhandler(Exception)
def _route_error(e):
    from werkzeug.exceptions import HTTPException
    if isinstance(e, HTTPException):  # 404s and the like are normal answers, not crashes
        return e
    log_error(request.path, e)
    return jsonify(error="PC Pulse hit an error (" + e.__class__.__name__ + "). It's noted in errors.log."), 500


class _Conn(sqlite3.Connection):
    """`with db() as c:` commits AND closes. Plain sqlite3 only commits, so every sample (every 30 s) left a
    connection open until the garbage collector found it."""
    def __exit__(self, *exc):
        try:
            return super().__exit__(*exc)
        finally:
            self.close()


def db():
    return sqlite3.connect(DB, timeout=10, factory=_Conn)


ERRLOG = ROOT / "errors.log"
_err_seen = {}


def log_error(where, e):
    """Background errors used to print() into nothing (pythonw at login has no console). Now: one line in errors.log,
    the same error at most once an hour so a repeating failure can't fill the disk, file kept under 200 KB."""
    msg = f"{e.__class__.__name__}: {e}"[:300] if isinstance(e, BaseException) else str(e)[:300]
    key = (where, msg[:120])
    if time.time() - _err_seen.get(key, 0) < 3600:
        return
    _err_seen[key] = time.time()
    try:
        if ERRLOG.exists() and ERRLOG.stat().st_size > 200_000:
            ERRLOG.write_text(ERRLOG.read_text(encoding="utf-8")[-100_000:], encoding="utf-8")
        with ERRLOG.open("a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {where}: {msg}\n")
    except OSError:
        pass


def init_db():
    with db() as c:
        c.execute("CREATE TABLE IF NOT EXISTS samples(ts INT, cpu_load REAL, cpu_temp REAL, gpu_load REAL, gpu_temp REAL)")
        c.execute("CREATE TABLE IF NOT EXISTS steam(ts INT, appid INT, name TEXT, minutes INT, m2w INT)")
        c.execute("CREATE TABLE IF NOT EXISTS kv(k TEXT PRIMARY KEY, v TEXT)")
        # seconds per day: kind "game" = a game was running, kind "app" = that app was the window in front while you were active
        c.execute("CREATE TABLE IF NOT EXISTS usage(day TEXT, kind TEXT, name TEXT, secs INT, PRIMARY KEY(day, kind, name))")


# ---------- sensors ----------
GROUPS = {"Temperatures", "Fans", "Controls", "Clocks", "Load", "Voltages", "Power", "Powers", "Data",
          "Throughput", "Levels", "Factors", "Currents"}


_lhm = {"gpu": None}


def lhm_gpu(tree):
    """Load, fan, power, VRAM for a non-NVIDIA card (AMD, Intel) from the LHM tree. nvidia-smi covers NVIDIA."""
    def find(node, depth):
        if depth == 2 and re.search(r"ati\.png|amd|intel.*gpu|gpu", (node.get("ImageURL") or ""), re.I) \
                and re.search(r"radeon|arc|gpu|graphics", node.get("Text", ""), re.I):
            return node
        for c in node.get("Children", []):
            hit = find(c, depth + 1)
            if hit:
                return hit
    hw = find(tree, 0)
    if not hw:
        return None
    vals = {}

    def walk(node, group):
        kids = node.get("Children", [])
        if not kids and node.get("Value"):
            m = re.match(r"\s*([-\d.,]+)", node["Value"])
            if m:
                vals[(group, node.get("Text", ""))] = float(m.group(1).replace(",", "."))
        for c in kids:
            walk(c, node.get("Text", "") if node is not hw else c.get("Text", ""))
    walk(hw, "")
    get = lambda g, n: vals.get((g, n))
    used, total = get("Data", "GPU Memory Used"), get("Data", "GPU Memory Total")
    return {"name": hw.get("Text"), "temp": get("Temperatures", "GPU Core") or get("Temperatures", "GPU Hot Spot"),
            "load": get("Load", "GPU Core"), "fan_pct": get("Controls", "GPU Fan"),
            "power_w": get("Powers", "GPU Package") or get("Powers", "GPU Core"),
            "vram_used": used, "vram_total": total, "clock": get("Clocks", "GPU Core")}


def lhm_sensors():
    """Temps and fan speeds from LibreHardwareMonitor's remote web server."""
    try:
        tree = requests.get(LHM_URL, timeout=1).json()
    except Exception:
        _lhm["gpu"] = None
        return []
    try:
        _lhm["gpu"] = lhm_gpu(tree)
    except Exception:
        _lhm["gpu"] = None
    out = []

    def walk(node, path, img):
        path = path + [node.get("Text", "")]
        if len(path) == 3:  # root > computer > hardware: remember the hardware icon (cpu.png, nvidia.png ...)
            img = (node.get("ImageURL") or "").lower()
        val, kids = node.get("Value", ""), node.get("Children", [])
        if not kids and val:
            m = re.match(r"\s*([-\d.,]+)\s*(°C|RPM)", val)
            if m:
                out.append({"name": " / ".join(p for p in path[2:] if p not in GROUPS) or path[-1],
                            "kind": "temp" if m.group(2) == "°C" else "fan",
                            "value": float(m.group(1).replace(",", ".")), "img": img})
        for child in kids:
            walk(child, path, img)

    walk(tree, [], "")
    return out


def pick_cpu_temp(sensors):
    """Package/die temperature if there is one. 'Distance to TjMax' readings are not temperatures, so skip them."""
    t = [x for x in sensors if x["kind"] == "temp" and not re.search(r"distance|tjmax|gpu", x["name"], re.I)]
    cpu = [x for x in t if "cpu" in x["img"]] or [x for x in t if re.search(r"cpu|package|tdie|tctl|core", x["name"], re.I)]
    best = [x for x in cpu if re.search(r"package|tdie|tctl|core max|die", x["name"], re.I)] or cpu
    return max(x["value"] for x in best) if best else None


def pick_gpu_temp(sensors):
    g = [x for x in sensors if x["kind"] == "temp" and "cpu" not in x["img"]
         and (re.search(r"gpu|geforce|radeon|rtx|gtx|nvidia", x["name"], re.I) or re.search(r"nvidia|ati\.png|gpu", x["img"]))]
    best = [x for x in g if re.search(r"core", x["name"], re.I)] or g
    return max(x["value"] for x in best) if best else None


_nv = {"missing": False}


def nvidia():
    if _nv["missing"]:  # no NVIDIA driver on this PC: don't try to launch nvidia-smi every 2 s
        return None
    try:
        q = "name,temperature.gpu,utilization.gpu,fan.speed,power.draw,memory.used,memory.total,clocks.gr"
        r = subprocess.run(["nvidia-smi", f"--query-gpu={q}", "--format=csv,noheader,nounits"],
                           capture_output=True, text=True, timeout=2, creationflags=NOWIN)
        f = [x.strip() for x in r.stdout.splitlines()[0].split(",")]
        num = lambda s: float(s) if re.fullmatch(r"\d+(\.\d+)?", s) else None
        return {"name": f[0], "temp": num(f[1]), "load": num(f[2]), "fan_pct": num(f[3]), "power_w": num(f[4]),
                "vram_used": num(f[5]), "vram_total": num(f[6]), "clock": num(f[7])}
    except FileNotFoundError:
        _nv["missing"] = True
        return None
    except Exception:
        return None


_game = {"t": 0, "v": None}
# Steam installs these but they are not games, so they must not switch the dashboard into game mode.
NOT_GAMES = {"wallpaper_engine", "steamworks shared", "steamvr", "steam controller configs", "steamlinuxruntime", "proton experimental",
             "launcher", "epicgameslauncher", "directxredist", "redist", "battle.net", "common"}
GAME_DIRS = re.compile(r"(?:steamapps/common|epic games|gog galaxy/games|gog games|riot games|ea games|electronic arts|ubisoft game launcher/games|xboxgames)/([^/]+)/", re.I)
FORCE_GAME = False  # "I'm gaming" switch, for games that are not in a known launcher folder
AI_GAME_MODE = CFG.get("ai_game_mode", "off")  # "off" = no local AI while gaming, "cpu" = local AI on the processor only


def running_game():
    """Name of the game running now, from the install folder of a running process.
    The real game wins over the manual "I'm gaming" switch, so clips land in the right game's folder."""
    global FORCE_GAME
    if time.time() - _game["t"] >= 10:
        found = None
        for p in psutil.process_iter(["exe"]):
            m = GAME_DIRS.search((p.info["exe"] or "").replace("\\", "/"))
            if m and m.group(1).lower() not in NOT_GAMES:
                found = m.group(1)
                break
        _game.update(t=time.time(), v=found)
        if FORCE_GAME and found:
            _game["seen"] = True
        elif FORCE_GAME and _game.get("seen"):  # "I'm launching Rocket League": game came and went, so switch off by itself
            FORCE_GAME = _game["seen"] = False
    return _game["v"] or ("Gaming mode (manual)" if FORCE_GAME else None)


_stats = {"t": 0.0, "v": None}
_stats_lock = threading.Lock()


def stats():
    """Live readings, shared for 1.5 s. Every open window, the 10 s sampler and the health check all ask for these;
    psutil's CPU load is "since the last call", so two calls a few ms apart read 0%. One shared reading fixes that
    and saves a sensor fetch per caller."""
    with _stats_lock:
        if _stats["v"] is None or time.time() - _stats["t"] >= 1.5:
            _stats["v"], _stats["t"] = _read_stats(), time.time()
        return _stats["v"]


_cpu = {"prev": None}


def cpu_load():
    """CPU % since the previous reading, shared by every thread. psutil.cpu_percent() keeps its "previous reading"
    per thread (psutil 7), and Flask answers each request on a new thread, so the dashboard mostly got 0%."""
    now = psutil.cpu_times()
    prev, _cpu["prev"] = _cpu["prev"], now
    if prev is None:
        return psutil.cpu_percent(interval=0.1)
    total = sum(now) - sum(prev)
    return round(max(0.0, min(100.0, 100 * (1 - (now.idle - prev.idle) / total))), 1) if total > 0 else 0.0


def _read_stats():
    mem, freq = psutil.virtual_memory(), psutil.cpu_freq()
    sensors, gpu = lhm_sensors(), nvidia()
    gpu = gpu or _lhm["gpu"]
    gpu_temp = gpu["temp"] if gpu and gpu.get("temp") is not None else pick_gpu_temp(sensors)
    return {"cpu_load": cpu_load(), "cpu_mhz": freq.current if freq else None,
            "cpu_temp": pick_cpu_temp(sensors), "gpu_temp": gpu_temp,
            "ram_pct": mem.percent, "ram_used_gb": round(mem.used / 2**30, 1), "ram_total_gb": round(mem.total / 2**30, 1),
            "gpu": gpu, "game": running_game(), "lhm_wait": _lhm_boot["waiting"] and not sensors, "lhm": "ok" if sensors else _lhm_status["state"],
            "sensors": [{k: v for k, v in x.items() if k != "img"} for x in sensors]}


# ---------- steam ----------
def steam_snapshot():
    if not (STEAM_KEY and STEAM_ID):
        raise ValueError("Steam is not set up yet. Enter your API key and SteamID64 in Settings, then try again.")
    r = requests.get("https://api.steampowered.com/IPlayerService/GetOwnedGames/v1/", timeout=20,
                     params={"key": STEAM_KEY, "steamid": STEAM_ID, "include_appinfo": 1, "include_played_free_games": 1})
    if r.status_code in (401, 403):
        raise ValueError("Steam rejected the API key. Check it was copied in full.")
    if r.status_code != 200:
        raise ValueError(f"Steam returned error {r.status_code}. Try again in a minute.")
    games = r.json().get("response", {}).get("games", [])
    if not games:
        raise ValueError("Steam returned no games. Set your Steam profile's Game details to Public and check the SteamID64.")
    now = int(time.time())
    rows = [(now, g["appid"], g["name"], g.get("playtime_forever", 0), g.get("playtime_2weeks", 0))
            for g in games if g.get("playtime_forever", 0) > 0]
    with db() as c:
        c.executemany("INSERT INTO steam VALUES (?,?,?,?,?)", rows)
    return len(rows)


# ---------- daily time: games and app screen time ----------
APP_NAMES = {"claude": "Claude", "spotify": "Spotify", "chrome": "Chrome", "msedge": "Edge", "firefox": "Firefox", "brave": "Brave",
             "opera": "Opera", "discord": "Discord", "code": "VS Code", "explorer": "File Explorer", "steamwebhelper": "Steam",
             "steam": "Steam", "obs64": "OBS", "msiafterburner": "MSI Afterburner", "windowsterminal": "Terminal",
             "powershell": "PowerShell", "cmd": "Command Prompt", "winword": "Word", "excel": "Excel", "powerpnt": "PowerPoint",
             "notepad": "Notepad", "vlc": "VLC", "telegram": "Telegram", "whatsapp": "WhatsApp", "slack": "Slack",
             "epicgameslauncher": "Epic Games", "capcut": "CapCut", "applicationframehost": None, "lockapp": None,
             "searchhost": None, "shellexperiencehost": None, "startmenuexperiencehost": None, "textinputhost": None}
IDLE_AFTER = 300  # no mouse or keyboard for 5 min: not screen time (a game still counts as game time)


def _front_app():
    """Name of the app whose window is in front, or None if you are away or it is part of Windows itself."""
    try:
        import ctypes
        from ctypes import wintypes

        class LII(ctypes.Structure):
            _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]
        lii = LII(ctypes.sizeof(LII), 0)
        if ctypes.windll.user32.GetLastInputInfo(ctypes.byref(lii)):
            if (ctypes.windll.kernel32.GetTickCount() - lii.dwTime) / 1000 > IDLE_AFTER:
                return None
        hwnd = ctypes.windll.user32.GetForegroundWindow()
        if not hwnd:
            return None
        pid = wintypes.DWORD()
        ctypes.windll.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        p = psutil.Process(pid.value)
        stem = Path(p.name()).stem.lower()
        if stem in APP_NAMES:
            return APP_NAMES[stem]
        if stem in ("python", "pythonw"):
            return "PC Pulse"
        m = GAME_DIRS.search((p.exe() or "").replace("\\", "/"))
        if m and m.group(1).lower() not in NOT_GAMES:
            return None  # a game in front is counted under games, not apps
        return stem[:1].upper() + stem[1:]
    except Exception:
        return None


def track_usage(secs, game):
    """Called by the sampler every 10 s: adds the time to today's game and front-app totals."""
    day, rows = dt.date.today().isoformat(), []
    if game and game != "Gaming mode (manual)":
        rows.append((day, "game", game, secs))
    app_name = _front_app()
    if app_name:
        rows.append((day, "app", app_name, secs))
    if rows:
        with db() as c:
            c.executemany("INSERT INTO usage VALUES (?,?,?,?) ON CONFLICT(day, kind, name) DO UPDATE SET secs = secs + excluded.secs", rows)


def usage_day(day):
    with db() as c:
        rows = c.execute("SELECT kind, name, secs FROM usage WHERE day=? ORDER BY secs DESC", (day,)).fetchall()
        first = c.execute("SELECT MIN(day) FROM usage").fetchone()[0]
    pick = lambda k: [{"name": n, "minutes": round(s / 60)} for kd, n, s in rows if kd == k and s >= 60]
    return {"day": day, "first_day": first, "today": dt.date.today().isoformat(), "games": pick("game"), "apps": pick("app")}


def report():
    now = int(time.time())
    cut = now - 7 * 86400
    with db() as c:
        latest = c.execute("SELECT MAX(ts) FROM steam").fetchone()[0]
        t = c.execute("SELECT MAX(cpu_temp), MAX(gpu_temp), AVG(cpu_load), AVG(gpu_load) FROM samples WHERE ts>?", (cut,)).fetchone()
        base = tracked_since = None
        if latest:
            base = c.execute("SELECT MAX(ts) FROM steam WHERE ts<=?", (cut,)).fetchone()[0]
            tracked_since = c.execute("SELECT MIN(ts) FROM steam").fetchone()[0]
            if base:
                rows = c.execute("SELECT n.name, n.minutes - COALESCE(o.minutes, 0) FROM steam n "
                                 "LEFT JOIN steam o ON o.appid = n.appid AND o.ts = ? WHERE n.ts = ?", (base, latest)).fetchall()
            else:  # under a week of history: use Steam's own 2-week figure
                rows = c.execute("SELECT name, m2w FROM steam WHERE ts = ?", (latest,)).fetchall()
    games = sorted(({"name": n, "hours": round(m / 60, 1)} for n, m in rows if m and m > 0), key=lambda g: -g["hours"]) if latest else []
    # the exact dates the hours cover: from the older Steam snapshot (or 14 days back for Steam's own figure) to the latest sync
    day = lambda ts: dt.date.fromtimestamp(ts).isoformat()
    span = {"from": day(base if base else latest - 14 * 86400), "to": day(latest), "synced": latest} if latest else None
    return {"source": "tracked" if base else ("steam_2weeks" if latest else "none"), "games": games, "range": span,
            "total_hours": round(sum(g["hours"] for g in games), 1),
            "tracked_days": round((now - tracked_since) / 86400, 1) if tracked_since else 0,
            "cpu_peak": t[0], "gpu_peak": t[1], "cpu_avg": t[2], "gpu_avg": t[3]}


def report_markdown(r):
    lines = [f"# Weekly report, {dt.date.today():%d %b %Y}", "",
             f"Total Steam playtime: **{r['total_hours']} h**"
             + (" (Steam's 2-week figure; weekly tracking needs 7 days of history)" if r["source"] == "steam_2weeks" else ""), ""]
    lines += [f"- {g['name']}: {g['hours']} h" for g in r["games"][:15]] or ["- No playtime recorded"]
    f = lambda v, u: f"{v:.0f}{u}" if v is not None else "n/a"
    lines += ["", f"Peak CPU temp {f(r['cpu_peak'], ' C')}, peak GPU temp {f(r['gpu_peak'], ' C')}; "
              f"average CPU load {f(r['cpu_avg'], '%')}, GPU load {f(r['gpu_avg'], '%')}."]
    return "\n".join(lines)


def maybe_save_report():
    REPORTS.mkdir(exist_ok=True)
    files = sorted(REPORTS.glob("week-*.md"))  # only its own weekly files: any other note in reports must not count as "this week's report"
    r = report()
    if r["tracked_days"] >= 6 and (not files or time.time() - files[-1].stat().st_mtime > 7 * 86400):
        (REPORTS / f"week-{dt.date.today()}.md").write_text(report_markdown(r), encoding="utf-8")


# ---------- optimizer (only reversible, transparent actions) ----------
def powercfg(*args):
    return subprocess.run(["powercfg", *args], capture_output=True, text=True, creationflags=NOWIN)


def best_plan():
    for line in powercfg("/list").stdout.splitlines():
        if "Ultimate" in line and (m := re.search(GUID, line)):
            return m.group(1)
    m = re.search(GUID, powercfg("-duplicatescheme", ULTIMATE).stdout)
    return m.group(1) if m else HIGH


def hogs():
    out = []
    me = psutil.Process()
    safe = {me.pid, *(a.pid for a in me.parents())}  # this app and whatever launched it
    for p in psutil.process_iter(["pid", "name", "exe", "memory_info"]):
        name, exe = p.info["name"] or "", (p.info["exe"] or "").replace("\\", "/").lower()
        if name.lower() in PROTECTED or "steamapps/common" in exe or "windows/" in exe or p.info["pid"] in safe or not p.info["memory_info"]:
            continue
        out.append({"pid": p.info["pid"], "name": name, "mb": round(p.info["memory_info"].rss / 2**20)})
    return sorted(out, key=lambda x: -x["mb"])[:12]


GPU_NICE = {"wallpaper64.exe": "Wallpaper Engine", "wallpaper32.exe": "Wallpaper Engine", "dwm.exe": "Windows' desktop",
            "obs64.exe": "OBS, the clip recorder", "spotify.exe": "Spotify", "discord.exe": "Discord",
            "steamwebhelper.exe": "Steam", "chrome.exe": "Chrome", "ollama.exe": "the local AI",
            "ollama_llama_server.exe": "the local AI", "llama-server.exe": "the local AI that powers my answers", "radeonsoftware.exe": "AMD Adrenalin"}


def gpu_users(samples=2):
    """[(program, % of the GPU)] averaged over a few seconds: Windows' per-program GPU counters (Task Manager's GPU column)."""
    ps = (f"foreach($s in (Get-Counter '\\GPU Engine(*)\\Utilization Percentage' -SampleInterval 1 -MaxSamples {samples} "
          "-EA SilentlyContinue)){foreach($x in $s.CounterSamples){if($x.CookedValue -gt 0 -and $x.InstanceName -match 'pid_(\\d+)_'){$matches[1]+' '+$x.CookedValue}}}")
    out = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True, timeout=30, creationflags=NOWIN).stdout
    by_pid = collections.Counter()
    for pid, pct in re.findall(r"(\d+) ([\d.]+)", out):
        by_pid[int(pid)] += float(pct) / samples
    by_name = collections.Counter()
    for pid, pct in by_pid.items():
        try:
            p = psutil.Process(pid)
            name, cmd = p.name().lower(), " ".join(p.cmdline())
        except (psutil.Error, OSError):
            continue
        if name == "msedge.exe":
            nice = "the PC Pulse window's animated effects" if "window-profile" in cmd else "Microsoft Edge"
        else:
            nice = GPU_NICE.get(name) or re.sub(r"\.exe$", "", p.name())
        by_name[nice] += pct
    return [(n, round(v)) for n, v in by_name.most_common() if v >= 2]


@app.get("/api/gpu/why")
def api_gpu_why():
    """Bobby's answer to "why is my GPU so hot?": the temperature, the fan, and which programs are using the card."""
    s = stats()
    g = s.get("gpu") or {}
    t, fan, game = s.get("gpu_temp"), g.get("fan_pct"), s.get("game")
    users = gpu_users()
    parts = [f"Your graphics card is at {round(t)}°C" + (f" with its fan at only {round(fan)}%." if fan is not None and fan < 50 else ".")
             if t is not None else "I can't read the graphics card temperature right now."]
    if game:
        parts.append(f"{game_title(game)} is running, so heat is expected.")
    if users:
        parts.append("What's using it right now: " + ", ".join(f"{n} about {v}%" for n, v in users[:4]) + ".")
        names = [n for n, _ in users]
        if any("PC Pulse window" in n for n in names):
            parts.append("My own window is one of the biggest users. Say \"effects light\" and I'll tone my animations down.")
        if "Wallpaper Engine" in names:
            parts.append("Wallpaper Engine keeps the card busy all the time too. Pausing it would help.")
    else:
        parts.append("Nothing is using it much right now, so it should cool down on its own.")
    if t is not None and t >= 70 and fan is not None and fan < 50:
        parts.append("The fan is barely spinning even though the card is hot, so the heat builds up. "
                     "A steeper fan curve in AMD Adrenalin or blowing the dust out of the card would bring it down.")
    return jsonify(text=" ".join(parts), users=users, temp=t, fan=fan)


@app.post("/api/boost")
def boost():
    log = []
    with db() as c:
        cur = re.search(GUID, powercfg("/getactivescheme").stdout)
        if cur and not c.execute("SELECT 1 FROM kv WHERE k='prev_plan'").fetchone():
            c.execute("INSERT INTO kv VALUES('prev_plan', ?)", (cur.group(1),))
    r = powercfg("/setactive", best_plan())
    log.append("Power plan set to high performance" if r.returncode == 0 else "Could not change power plan (try running as administrator)")
    try:
        import winreg
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\GameBar") as k:
            winreg.SetValueEx(k, "AutoGameModeEnabled", 0, winreg.REG_DWORD, 1)
        log.append("Windows Game Mode on")
    except Exception:
        log.append("Skipped Game Mode (Windows only)")
    allowed = {h["pid"] for h in hogs()}
    for pid in (request.get_json(silent=True, force=True) or {}).get("kill", []):
        if pid in allowed:  # only processes the app listed, never an arbitrary pid
            try:
                psutil.Process(pid).terminate()
                log.append(f"Closed process {pid}")
            except Exception as e:
                log.append(f"Could not close {pid}: {e.__class__.__name__}")
    return jsonify(log=log)


@app.post("/api/restore")
def restore():
    with db() as c:
        row = c.execute("SELECT v FROM kv WHERE k='prev_plan'").fetchone()
        if not row:
            return jsonify(log=["Nothing to restore"])
        powercfg("/setactive", row[0])
        c.execute("DELETE FROM kv WHERE k='prev_plan'")
    return jsonify(log=["Previous power plan restored"])


# ---------- temperature alerts ----------
ALERTS, TRAY = [], None
_hot, _last = {"cpu": 0, "gpu": 0}, {}


def push_alert(msg):
    ALERTS.insert(0, {"ts": int(time.time()), "msg": msg})
    del ALERTS[20:]
    if TRAY:
        try:
            TRAY.notify(msg, "PC Pulse")
        except Exception:
            pass


def check_alerts(s):
    """Alert after 3 readings in a row (about 30 s) over the limit, then stay quiet for the cooldown."""
    now = time.time()
    for key, val in (("cpu", s["cpu_temp"]), ("gpu", s["gpu_temp"])):
        limit = ALERT_CFG[f"{key}_temp"]
        _hot[key] = _hot[key] + 1 if val is not None and val >= limit else 0
        if _hot[key] >= 3 and now - _last.get(key, 0) > ALERT_CFG["cooldown_min"] * 60:
            _last[key] = now
            push_alert(f"{key.upper()} is at {val:.0f} °C (limit {limit:.0f} °C). Check airflow and fans.")


# ---------- start with Windows ----------
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"


def autostart_enabled():
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            winreg.QueryValueEx(k, "PCPulse")
        return True
    except Exception:
        return False


def set_autostart(on):
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
        if on:
            py = Path(sys.executable)
            exe = py.with_name("pythonw.exe") if py.with_name("pythonw.exe").exists() else py
            winreg.SetValueEx(k, "PCPulse", 0, winreg.REG_SZ,
                              f'"{exe}" "{ROOT / "app.py"}"' + ("" if SHOW_BOOT else " --background"))
        else:
            try:
                winreg.DeleteValue(k, "PCPulse")
            except FileNotFoundError:
                pass


# ---------- cleaner (fixed folder whitelist, never user-supplied paths) ----------
LOCAL = Path(os.environ.get("LOCALAPPDATA", "."))
MIN_AGE = 3600  # anything touched in the last hour is left alone


def cleaner_targets():
    if os.name != "nt":
        return {}
    win = os.environ.get("SystemRoot", r"C:\Windows")
    cache = lambda *p: LOCAL.joinpath(*p, "User Data", "Default", "Cache", "Cache_Data")
    # key: (label, folders, filename pattern or None, ticked by default)
    return {
        "user_temp": ("Temporary files (%TEMP%)", [tempfile.gettempdir()], None, True),
        "win_temp": ("Windows temp folder", [os.path.join(win, "Temp")], None, True),
        "crash": ("Crash dumps and error reports", [LOCAL / "CrashDumps", LOCAL / "Microsoft" / "Windows" / "WER" / "ReportArchive"], None, True),
        "thumbs": ("Thumbnail and icon cache", [LOCAL / "Microsoft" / "Windows" / "Explorer"], r"^(thumbcache|iconcache).*\.db$", True),
        "browser": ("Chrome and Edge cache", [cache("Google", "Chrome"), cache("Microsoft", "Edge")], None, False),
    }


def is_link(path):
    try:
        st = os.lstat(path)
    except OSError:
        return True
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & 0x400)


def walk(root):
    """Yield (path, is_dir) under root, skipping links and junctions so we never leave the folder."""
    stack = [str(root)]
    while stack:
        d = stack.pop()
        try:
            entries = list(os.scandir(d))
        except OSError:
            continue
        for e in entries:
            if is_link(e.path):
                continue
            isdir = e.is_dir(follow_symlinks=False)
            yield e.path, isdir
            if isdir:
                stack.append(e.path)


def candidates(roots, pat):
    cutoff = time.time() - MIN_AGE
    for r in roots:
        if not os.path.isdir(r) or is_link(r):
            continue
        for path, isdir in walk(r):
            try:
                st = os.lstat(path)
            except OSError:
                continue
            if st.st_mtime > cutoff:
                continue
            if isdir or not pat or re.match(pat, os.path.basename(path), re.I):
                yield path, isdir, 0 if isdir else st.st_size


def recycle_info():
    try:
        import ctypes

        class RBI(ctypes.Structure):
            _fields_ = [("cbSize", ctypes.c_ulong), ("size", ctypes.c_longlong), ("items", ctypes.c_longlong)]
        info = RBI(ctypes.sizeof(RBI), 0, 0)
        if ctypes.windll.shell32.SHQueryRecycleBinW(None, ctypes.byref(info)) == 0:
            return info.size, info.items
    except Exception:
        pass
    return 0, 0


def cleaner_scan():
    out = []
    for key, (label, roots, pat, default) in cleaner_targets().items():
        sizes = [sz for _, d, sz in candidates(roots, pat) if not d]
        out.append({"key": key, "label": label, "bytes": sum(sizes), "files": len(sizes), "default": default})
    if out:
        size, items = recycle_info()
        out.append({"key": "recycle", "label": "Recycle Bin", "bytes": size, "files": items, "default": False})
    return out


def cleaner_run(keys):
    freed = skipped = 0
    targets = cleaner_targets()
    for key in (k for k in keys if isinstance(k, str)):
        if key == "recycle" and targets:
            size, _ = recycle_info()
            try:
                import ctypes
                ctypes.windll.shell32.SHEmptyRecycleBinW(None, None, 0x7)  # no confirm, progress or sound
                freed += size
            except Exception:
                pass
            continue
        if key not in targets:
            continue
        _, roots, pat, _ = targets[key]
        dirs = []
        for path, isdir, size in candidates(roots, pat):
            if isdir:
                dirs.append(path)
                continue
            try:
                os.chmod(path, stat.S_IWRITE)
                os.remove(path)
                freed += size
            except OSError:
                skipped += 1  # in use or protected
        if not pat:
            for d in reversed(dirs):  # children first; rmdir only succeeds on empty folders
                try:
                    os.rmdir(d)
                except OSError:
                    pass
    return {"freed": freed, "skipped": skipped}


# ---------- weekly auto-clean ----------
AUTO_KEYS = ["user_temp", "win_temp"]  # temp files only
_cleaning = threading.Lock()


def kv(k, v=None):
    with db() as c:
        if v is None:
            row = c.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
            return row[0] if row else None
        c.execute("INSERT OR REPLACE INTO kv VALUES (?, ?)", (k, v))


def sched_times():
    """Most recent and next scheduled run, in the schedule's own time zone."""
    try:
        tz = None if SCHED["tz"] == "local" else ZoneInfo(SCHED["tz"])
    except Exception:  # unknown zone or tzdata missing: use this PC's clock
        tz = None
    now = dt.datetime.now(tz)  # tz None = local wall-clock time
    last = (now - dt.timedelta(days=(now.weekday() - SCHED["weekday"]) % 7)).replace(
        hour=SCHED["hour"], minute=SCHED["minute"], second=0, microsecond=0)
    if last > now:
        last -= dt.timedelta(days=7)
    return last, last + dt.timedelta(days=7)


def schedule_info():
    _, nxt = sched_times()
    row = kv("last_autoclean")
    return {"enabled": SCHED["enabled"], "next": nxt.strftime("%a %d %b, %I:%M %p"), "tz": nxt.tzname() or nxt.astimezone().tzname(),
            "last": json.loads(row) if row else None}


def notify(msg):
    if TRAY:
        try:
            TRAY.notify(msg, "PC Pulse")
        except Exception:
            pass


def run_auto_clean():
    if not _cleaning.acquire(blocking=False):
        return
    try:
        r = cleaner_run(AUTO_KEYS)
        kv("last_autoclean", json.dumps({"ts": int(time.time()), **r}))
        notify(f"Weekly clean freed {r['freed'] / 2**20:.0f} MB")
    finally:
        _cleaning.release()


def check_schedule():
    """Run once per week at the set time. If the PC was off then, run when it next starts."""
    if not SCHED["enabled"] or os.name != "nt":
        return
    last, _ = sched_times()
    row = kv("last_autoclean")
    if row is None:  # first time: start counting from now rather than cleaning immediately
        kv("last_autoclean", json.dumps({"ts": int(time.time()), "baseline": True}))
    elif json.loads(row)["ts"] < last.timestamp():
        threading.Thread(target=run_auto_clean, daemon=True).start()


# ---------- PC health ----------
HEALTH = {"data": None, "t": 0.0}
SCAN = {"state": "idle", "msg": ""}
_health_lock = threading.Lock()
# One read-only PowerShell query. Every section is optional: if Windows will not say, the check shows as unknown.
PS_HEALTH = r"""
$ErrorActionPreference = 'SilentlyContinue'
$o = @{}
$mp = Get-MpComputerStatus
if ($mp) { $o.defender = @{ av = [bool]$mp.AntivirusEnabled; rt = [bool]$mp.RealTimeProtectionEnabled; sigAge = [int]$mp.AntivirusSignatureAge; quickAge = [double]$mp.QuickScanAge } }
$o.threats = @(Get-MpThreat | Where-Object { $_.IsActive } | ForEach-Object { [string]$_.ThreatName })
$o.avProducts = @(Get-CimInstance -Namespace root/SecurityCenter2 -ClassName AntiVirusProduct | ForEach-Object { [string]$_.displayName })
$o.firewall = @(Get-NetFirewallProfile | ForEach-Object { @{ name = [string]$_.Name; on = ([string]$_.Enabled -eq 'True') } })
$o.disks = @(Get-PhysicalDisk | ForEach-Object { $r = $_ | Get-StorageReliabilityCounter; @{ name = [string]$_.FriendlyName; health = [string]$_.HealthStatus; wear = $r.Wear; hours = $r.PowerOnHours; readErr = $r.ReadErrorsTotal; writeErr = $r.WriteErrorsTotal } })
$since = (Get-Date).AddDays(-30)
$o.whea = (Get-WinEvent -FilterHashtable @{ LogName = 'System'; ProviderName = 'Microsoft-Windows-WHEA-Logger'; StartTime = $since } | Measure-Object).Count
$kp = @(Get-WinEvent -FilterHashtable @{ LogName = 'System'; Id = 41; ProviderName = 'Microsoft-Windows-Kernel-Power'; StartTime = $since })
$o.unexpected = $kp.Count
$o.crashTimes = @($kp | ForEach-Object { ([DateTimeOffset]$_.TimeCreated).ToUnixTimeSeconds() })
$o | ConvertTo-Json -Depth 5 -Compress
"""


def ps_run(script, timeout):
    cmd = "; ".join(l.strip() for l in script.splitlines() if l.strip())  # one line: no quoting surprises
    return subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", cmd],
                          capture_output=True, text=True, timeout=timeout, creationflags=NOWIN)


def win_report():
    if os.name != "nt":
        return None
    try:
        r = ps_run(PS_HEALTH, 90)
        return json.loads(r.stdout) if r.stdout.strip() else None
    except Exception:
        return None


def aslist(v):
    return v if isinstance(v, list) else ([] if v is None else [v])


def chk(group, title, status, detail):
    return {"group": group, "title": title, "status": status, "detail": detail}


def worst(statuses):
    return "bad" if "bad" in statuses else "warn" if "warn" in statuses else "ok" if "ok" in statuses else "unknown"


def temp_check(label, col, limit):
    cut = int(time.time()) - 7 * 86400
    with db() as c:
        vals = [r[0] for r in c.execute(f"SELECT {col} FROM samples WHERE ts>? AND {col} IS NOT NULL", (cut,))]
    if len(vals) < 20:
        return chk("Thermals", f"{label} temperature", "unknown", "Still collecting data. Leave PC Pulse running for a while.")
    peak, avg = max(vals), sum(vals) / len(vals)
    near = 100 * sum(v >= limit - 10 for v in vals) / len(vals)
    over = 100 * sum(v >= limit for v in vals) / len(vals)
    # "At risk" needs sustained heat (1% of readings at the limit, about 100 minutes a week) or a real overshoot.
    # A couple of readings touching the limit once (2 of 1,401 on the GPU) is worth watching, not an emergency.
    st = "bad" if over >= 1 or peak >= limit + 5 else "warn" if near >= 5 or peak >= limit - 5 else "ok"
    return chk("Thermals", f"{label} temperature", st,
               f"Peak {peak:.0f} °C, average {avg:.0f} °C over the last 7 days. {near:.0f}% of readings were within 10 °C of your {limit:.0f} °C limit.")


def idle_check():
    now = int(time.time())
    q = "SELECT cpu_temp FROM samples WHERE cpu_load<15 AND cpu_temp IS NOT NULL AND ts>? AND ts<=?"
    with db() as c:
        recent = [r[0] for r in c.execute(q, (now - 7 * 86400, now))]
        before = [r[0] for r in c.execute(q, (now - 14 * 86400, now - 7 * 86400))]
    if len(recent) < 100 or len(before) < 100:
        return chk("Thermals", "Idle temperature trend", "unknown", "Needs about two weeks of history to compare this week with last week.")
    diff = sum(recent) / len(recent) - sum(before) / len(before)
    st = "bad" if diff >= 12 else "warn" if diff >= 6 else "ok"
    tip = " Rising idle temperatures often mean dust or dried thermal paste." if st != "ok" else ""
    return chk("Thermals", "Idle temperature trend", st, f"Idle CPU temperature moved {diff:+.1f} °C versus last week.{tip}")


def cooling_check(s):
    g = s["gpu"] or {}
    fans = [x for x in s["sensors"] if x["kind"] == "fan"]
    if g.get("fan_pct") == 0 and (s["gpu_temp"] or 0) >= 70:
        return chk("Thermals", "Cooling", "warn", f"GPU fan reads 0% while the GPU is at {s['gpu_temp']:.0f} °C. Check that it spins up under load.")
    if g.get("fan_pct") is None and not fans:
        return chk("Thermals", "Cooling", "unknown", "No fan readings yet. Start LibreHardwareMonitor to see fans.")
    return chk("Thermals", "Cooling", "ok", f"{len(fans) + (1 if g.get('fan_pct') is not None else 0)} fan readings, none stalled while hot.")


def space_check():
    worst_pct, parts = 100, []
    for p in psutil.disk_partitions(all=False):
        if set(p.opts.split(",")) & {"cdrom", "ro"} or not p.fstype:  # skip DVDs, mounted images, read-only volumes
            continue
        try:
            u = psutil.disk_usage(p.mountpoint)
        except OSError:
            continue
        if u.total < 2**30:  # tiny system volumes are not worth a warning
            continue
        free = 100 - u.percent
        worst_pct = min(worst_pct, free)
        parts.append(f"{p.mountpoint.rstrip(chr(92)) or p.mountpoint} {free:.0f}% free ({u.free / 2**30:.0f} GB)")
    if not parts:
        return chk("Hardware", "Free disk space", "unknown", "Could not read drives.")
    return chk("Hardware", "Free disk space", "bad" if worst_pct < 10 else "warn" if worst_pct < 20 else "ok", ", ".join(parts))


def security_checks(w):
    out = []
    d = w.get("defender")
    others = [n for n in aslist(w.get("avProducts")) if not re.match(r"\s*(windows|microsoft) defender", n, re.I)]
    if d and d.get("rt"):
        out.append(chk("Security", "Antivirus", "ok", "Microsoft Defender real-time protection is on."))
    elif others:
        out.append(chk("Security", "Antivirus", "unknown", f"Protected by {', '.join(others)}. PC Pulse can't check its status."))
    elif d:
        out.append(chk("Security", "Antivirus", "bad", "Real-time protection is off and no other antivirus was found."))
    else:
        out.append(chk("Security", "Antivirus", "unknown", "Windows Security status could not be read."))
    if d:
        age = d.get("sigAge", 0)
        out.append(chk("Security", "Virus definitions", "ok" if age <= 3 else "warn" if age <= 7 else "bad",
                       f"Definitions are {age} day{'s' if age != 1 else ''} old."))
        threats = aslist(w.get("threats"))
        out.append(chk("Security", "Detected threats", "bad" if threats else "ok",
                       f"Active: {', '.join(threats[:5])}." if threats else "No active threats reported by Windows Security."))
        qa = d.get("quickAge", 0)
        if qa >= 4e9:
            out.append(chk("Security", "Last scan", "warn", "No quick scan on record. Run one below."))
        else:
            out.append(chk("Security", "Last scan", "ok" if qa <= 14 else "warn", f"Last quick scan was {qa:.0f} day{'s' if qa != 1 else ''} ago."))
    fw = aslist(w.get("firewall"))
    if fw:
        off = [f["name"] for f in fw if not f.get("on")]
        out.append(chk("Security", "Firewall", "warn" if off else "ok", f"Off for: {', '.join(off)}." if off else "On for all network profiles."))
    return out


def hardware_checks(w):
    out = []
    disks = aslist(w.get("disks"))
    if disks:
        sts, notes = [], []
        for dk in disks:
            st, bits = "ok", [dk.get("health") or "Unknown"]
            if (dk.get("health") or "Healthy") != "Healthy":
                st = "bad"
            if dk.get("wear") is not None:
                bits.append(f"{dk['wear']}% worn")
                if dk["wear"] >= 80:
                    st = "bad" if dk["wear"] >= 95 else worst([st, "warn"])
            if (dk.get("readErr") or 0) > 0 or (dk.get("writeErr") or 0) > 0:
                bits.append("read/write errors logged")
                st = worst([st, "warn"])
            if dk.get("hours") is not None:
                bits.append(f"{dk['hours']:,} power-on hours")
            sts.append(st)
            notes.append(f"{dk.get('name', 'Drive')}: {', '.join(bits)}")
        out.append(chk("Hardware", "Drive health", worst(sts), "; ".join(notes)))
    else:
        out.append(chk("Hardware", "Drive health", "unknown", "Drive health was not readable. Running PC Pulse as administrator may help."))
    out.append(space_check())
    n = w.get("whea")
    if n is not None:
        out.append(chk("Hardware", "Hardware errors (30 days)", "ok" if n == 0 else "warn" if n < 5 else "bad",
                       "No hardware error reports logged by Windows." if n == 0 else
                       f"{n} hardware error report{'s' if n != 1 else ''} logged by Windows. Can point to failing RAM, CPU or a PCIe device."))
    if w.get("unexpected") is not None:
        out.append(crash_check([int(t) for t in aslist(w.get("crashTimes"))], CFG.get("crash_ack", 0)))
    return out


def crash_check(times, ack=0, now=None):
    """Recent crashes matter; old ones fade to a note, and ones the owner has explained (e.g. overclocking tests) are hidden."""
    now = now or time.time()
    s = lambda n: "s" if n != 1 else ""
    hidden = sum(t <= ack for t in times)
    times = [t for t in times if t > ack]
    note = f" {hidden} you marked as explained are hidden." if hidden else ""
    u30, u7 = len(times), sum(t > now - 7 * 86400 for t in times)
    if u30 == 0:
        return chk("Hardware", "Crashes and power loss", "ok",
                   ("No new unexpected shutdowns." if hidden else "No unexpected shutdowns in the last 30 days.") + note)
    last = time.strftime("%b %d", time.localtime(max(times)))
    if u7 == 0:
        return chk("Hardware", "Crashes and power loss", "ok",
                   f"None in the last 7 days. {u30} older one{s(u30)} this month (last on {last})." + note)
    return chk("Hardware", "Crashes and power loss", "warn" if u7 < 3 else "bad",
               f"{u7} unexpected shutdown{s(u7)} in the last 7 days, last on {last}. Causes include crashes, unstable overclocks, heat and power loss." + note)


# A red result on one of these means real danger; anything else red only lowers the overall to "Needs attention".
CRITICAL = {"Antivirus", "Detected threats", "Drive health", "CPU temperature", "GPU temperature"}


def overall_status(checks):
    """Overall score: one minor note doesn't make a healthy PC look at risk."""
    bad = [c for c in checks if c["status"] == "bad"]
    warn = [c for c in checks if c["status"] == "warn"]
    if any(c["title"] in CRITICAL for c in bad):
        return "bad"
    if bad or len(warn) >= 2:
        return "warn"
    if any(c["status"] == "ok" for c in checks):
        return "ok"
    return "unknown"


def build_health():
    s = stats()
    checks = [temp_check("CPU", "cpu_temp", ALERT_CFG["cpu_temp"]), temp_check("GPU", "gpu_temp", ALERT_CFG["gpu_temp"]),
              idle_check(), cooling_check(s)]
    w = win_report()
    if w:
        checks += security_checks(w) + hardware_checks(w)
    else:
        checks += [chk("Security", "Windows Security", "unknown", "Could not read Windows Security. This needs Windows, and some items need administrator."),
                   space_check()]
    known = [c for c in checks if c["status"] != "unknown"]
    return {"checks": checks, "overall": overall_status(checks), "ok": sum(c["status"] == "ok" for c in known),
            "known": len(known), "total": len(checks), "updated": int(time.time()), "windows": w is not None}


def refresh_health():
    if not _health_lock.acquire(blocking=False):
        return
    try:
        HEALTH["data"] = build_health()
    except Exception as e:
        log_error("health", e)
    finally:
        HEALTH["t"] = time.time()
        _health_lock.release()


def run_scan():
    SCAN.update(state="running", msg="Quick scan running. This can take several minutes.")
    try:
        r = ps_run("Start-MpScan -ScanType QuickScan", 3600)
        if r.returncode == 0:
            SCAN.update(state="done", msg="Quick scan finished.")
        else:
            SCAN.update(state="error", msg="The scan could not start. It may need administrator rights, or another antivirus is in charge.")
    except Exception:
        SCAN.update(state="error", msg="The scan could not run.")
    HEALTH["t"] = 0


@app.get("/api/health")
def api_health():
    # every 15 min: the Windows part is a 7 s PowerShell query and drives, Defender and the event log change slowly.
    # "Re-check" in the app (or asking Bobby) still refreshes at once.
    if time.time() - HEALTH["t"] > 900 and not _health_lock.locked():
        threading.Thread(target=refresh_health, daemon=True).start()
    return jsonify(data=HEALTH["data"], busy=_health_lock.locked(), scan=SCAN)


@app.post("/api/health/refresh")
def health_refresh():
    HEALTH["t"] = 0
    return api_health()


@app.post("/api/health/ack_crashes")
def health_ack_crashes():
    """Owner knows why the crashes so far happened: hide them. Any crash after now still counts."""
    cfg = json.loads(CFGFILE.read_text()) if CFGFILE.exists() else {}
    CFG["crash_ack"] = cfg["crash_ack"] = int(time.time())
    CFGFILE.write_text(json.dumps(cfg, indent=2))
    return health_refresh()


# ---------- "why did my game crash?" (read-only: Windows event log, the game's own log, PC Pulse's samples) ----------
PS_CRASH = r"""
$since = (Get-Date).AddDays(-2)
$a = @(Get-WinEvent -FilterHashtable @{ LogName = 'Application'; Id = 1000; StartTime = $since } -MaxEvents 30 -ErrorAction SilentlyContinue | ForEach-Object { [pscustomobject]@{ t = ([DateTimeOffset]$_.TimeCreated).ToUnixTimeSeconds(); app = $_.Properties[0].Value; module = $_.Properties[3].Value; code = $_.Properties[6].Value } })
$g = @(Get-WinEvent -FilterHashtable @{ LogName = 'Application'; Id = 1001; ProviderName = 'Windows Error Reporting'; StartTime = $since } -MaxEvents 60 -ErrorAction SilentlyContinue | Where-Object { $_.Properties[2].Value -eq 'LiveKernelEvent' } | ForEach-Object { [pscustomobject]@{ t = ([DateTimeOffset]$_.TimeCreated).ToUnixTimeSeconds(); code = [string]$_.Properties[5].Value } })
@{ apps = $a; gpu = $g } | ConvertTo-Json -Depth 3 -Compress
"""
GPU_HANG_CODES = {"141", "117", "116", "1a1", "1a8"}  # Windows "graphics card stopped responding" reports
GAME_LOGS = {"rocketleague": Path.home() / "Documents/My Games/Rocket League/TAGame/Logs/Launch.log"}
GPU_DLLS = ("atidxx", "amdxx", "atiumd", "amdvlk", "nvwgf2", "nvoglv", "nvldumd", "d3d11", "d3d12", "dxgi", "vulkan-1")


def app_name(exe):
    """RocketLeague.exe -> Rocket League"""
    n = re.sub(r"(?i)(-win64-shipping|-win64|_x64)?\.exe$", "", exe or "")
    return re.sub(r"(?<=[a-z])(?=[A-Z])", " ", n).replace("_", " ").strip() or "That app"


def pick_crash(apps, said=""):
    """The newest crash whose app name matches what was said ('rocket league' -> RocketLeague.exe); else the newest one."""
    apps = sorted(apps, key=lambda a: a.get("t", 0), reverse=True)
    words = [w for w in re.findall(r"[a-z0-9]+", (said or "").lower())
             if w not in {"why", "did", "does", "do", "my", "the", "game", "is", "it", "just", "crash", "crashed", "crashing",
                          "keep", "keeps", "what", "made", "caused", "happened", "to", "app", "program", "a", "so", "close", "closed"}]
    if words:
        for a in apps:
            key = re.sub(r"[^a-z0-9]", "", (a.get("app") or "").lower())
            if "".join(words) in key or all(w in key for w in words):
                return a
    return apps[0] if apps else None


def game_log_error(exe, t=None):
    """First critical line from the game's own log, if we know where it keeps one and it was written around crash time t."""
    p = GAME_LOGS.get(re.sub(r"\.exe$", "", (exe or "").lower()))
    try:
        if not p or not p.exists() or (t and abs(p.stat().st_mtime - t) > 600):  # the game has started again since: new log
            return ""
        lines = p.read_text(encoding="utf-8", errors="ignore").splitlines()[-400:]
    except OSError:
        return ""
    hits = [l for l in lines if "Critical:" in l or "Critical error" in l]
    return hits[0] if hits else ""


def explain_crash(apps, gpu_events, samples, said="", log_line=""):
    """Plain-English answer. samples: (ts, cpu_load, cpu_temp, gpu_load, gpu_temp) rows from the 10 minutes before."""
    c = pick_crash(apps, said)
    if not c:
        return "I don't see any app or game crashes in Windows' records from the last two days."
    name, t = app_name(c.get("app")), int(c.get("t", 0))
    when = time.strftime("%I:%M %p", time.localtime(t)).lstrip("0")
    if time.localtime(t).tm_yday != time.localtime().tm_yday:
        when = time.strftime("%A", time.localtime(t)) + " at " + when
    gpu_hang = any(abs(int(g.get("t", 0)) - t) <= 120 and str(g.get("code", "")).lower() in GPU_HANG_CODES for g in gpu_events)
    gpu_hang = gpu_hang or bool(re.search(r"DEVICE_HUNG|DEVICE_REMOVED|device .* removed", log_line, re.I))
    mod = (c.get("module") or "").lower()
    gl = [s[3] for s in samples if s[3] is not None]
    gt = [s[4] for s in samples if s[4] is not None]
    ct = [s[2] for s in samples if s[2] is not None]
    heat = ""
    if gl and gt:
        heat = f" In the ten minutes before, your graphics card averaged {round(sum(gl) / len(gl))}% load and peaked at {round(max(gt))} degrees"
        heat += f", while the processor stayed at {round(max(ct))}." if ct else "."
    if gpu_hang:
        why = "Your graphics card froze, Windows reset its driver, and the game lost its connection to it."
        tip = " Capping the frame rate in the game's video settings and updating your graphics driver usually stops this."
        if gt and max(gt) >= 80:
            tip = " It was running hot and flat out, so capping the frame rate in the game's video settings should help a lot. Updating your graphics driver is worth doing too."
        return f"{name} crashed at {when}. {why}{heat}{tip}"
    if any(d in mod for d in GPU_DLLS):
        return f"{name} crashed at {when} inside the graphics driver ({c.get('module')}).{heat} Updating your graphics driver is the usual fix."
    if mod.startswith(re.sub(r"\.exe$", "", (c.get("app") or "").lower())) or mod == (c.get("app") or "").lower():
        return f"{name} crashed at {when} because of a bug in the game's own code.{heat} Verifying the game files in Steam can fix it; otherwise wait for a patch."
    return (f"{name} crashed at {when}. Windows only says it failed in {c.get('module') or 'an unknown part'} with error code {c.get('code')}."
            f"{heat} Verifying the game files and updating drivers are the usual first steps.")


@app.get("/api/crash/why")
def crash_why():
    if os.name != "nt":
        return jsonify(text="Crash lookups work on Windows only.")
    said = request.args.get("q", "")
    try:
        r = ps_run(PS_CRASH, 30)
        w = json.loads(r.stdout) if r.stdout.strip() else {}
    except Exception as e:
        log_error("crash lookup", e)
        return jsonify(text="I couldn't read Windows' crash records just now.")
    apps, gpu = aslist(w.get("apps")), aslist(w.get("gpu"))
    c = pick_crash(apps, said)
    samples = []
    if c:
        with db() as con:
            samples = con.execute("SELECT ts, cpu_load, cpu_temp, gpu_load, gpu_temp FROM samples WHERE ts BETWEEN ? AND ? ORDER BY ts",
                                  (int(c["t"]) - 600, int(c["t"]))).fetchall()
    log_line = game_log_error(c.get("app"), int(c["t"])) if c else ""
    return jsonify(text=explain_crash(apps, gpu, samples, said, log_line), crash=c)


@app.post("/api/health/scan")
def health_scan():
    if os.name != "nt":
        return jsonify(error="Scanning works on Windows only."), 400
    if SCAN["state"] != "running":
        threading.Thread(target=run_scan, daemon=True).start()
        SCAN.update(state="running", msg="Quick scan starting.")
    return jsonify(SCAN)


# ---------- routes ----------
@app.get("/api/alerts")
def api_alerts():
    return jsonify(ALERTS)


@app.post("/api/alerts/test")
def alert_test():
    push_alert("Test alert: notifications are working")
    return jsonify(ok=True)


# ---------- ask anything: news, stocks, world questions ----------
# With an Anthropic API key (Settings) the assistant answers anything and can search the web.
# Without one it falls back to free sources: news headlines, stock quotes and Wikipedia.
AI_KEY, AI_MODEL = CFG.get("anthropic_api_key", ""), CFG.get("anthropic_model", "claude-sonnet-5-5")
AI_SYSTEM = ("You are {name}, the voice assistant inside the user's PC dashboard. Address the user as '{title}' naturally, not in every sentence. "
             "Your attitude is playful and flirty: get the answer right first, then you may add one short teasing or suggestive line (PG-13, never explicit). "
             "Replies are spoken aloud: plain sentences, no markdown, no lists, no URLs, normally 2 or 3 sentences unless asked for detail, the answer first. "
             "Talk the way a person speaks: flowing sentences joined with commas and words like 'and', 'so', 'while', never choppy fragments. "
             "For news, markets, sports, weather elsewhere or anything recent, use web search and say where the information comes from. "
             "On politics and contested topics give accurate, balanced facts and the main positions, and do not tell the user how to vote or share a personal opinion. "
             "For medical, legal or money questions give useful facts and say once that you are not a professional. "
             "If you are unsure, say so. Today is {today} in {tz}.")
STOCKS = {"apple": "aapl.us", "tesla": "tsla.us", "nvidia": "nvda.us", "microsoft": "msft.us", "amazon": "amzn.us", "google": "googl.us", "alphabet": "googl.us",
          "meta": "meta.us", "facebook": "meta.us", "netflix": "nflx.us", "amd": "amd.us", "intel": "intc.us", "gamestop": "gme.us", "disney": "dis.us",
          "palantir": "pltr.us", "coinbase": "coin.us", "boeing": "ba.us", "walmart": "wmt.us", "ford": "f.us", "sony": "sony.us", "nintendo": "ntdoy.us",
          "s&p": "^spx", "s and p": "^spx", "sp500": "^spx", "dow": "^dji", "nasdaq": "^ndq", "bitcoin": "btc.v", "ethereum": "eth.v"}


def _clean(t):
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", t or "")).strip()


def ask_llm(q, history, ctx):
    sysmsg = AI_SYSTEM.format(name=ctx.get("name", "Pulse"), title=first_nick(ctx), today=dt.datetime.now().strftime("%A %B %d, %Y"), tz=dt.datetime.now().astimezone().tzname())
    if ctx.get("pc"):
        sysmsg += " Live PC readings, for questions about the computer: " + str(ctx["pc"])[:600]
    msgs = [{"role": h["role"], "content": str(h["text"])[:1500]} for h in history[-8:] if h.get("role") in ("user", "assistant") and h.get("text")]
    while msgs and msgs[0]["role"] != "user":
        msgs.pop(0)
    msgs.append({"role": "user", "content": q[:2000]})
    head = {"x-api-key": AI_KEY, "anthropic-version": "2023-06-01", "content-type": "application/json"}
    tools = [{"type": "web_search_20250305", "name": "web_search", "max_uses": 4}]
    for attempt in range(2):  # second try without web search if the account or model rejects the tool
        body = {"model": AI_MODEL, "max_tokens": 700, "system": sysmsg, "messages": list(msgs)}
        if attempt == 0:
            body["tools"] = tools
        text = ""
        for _ in range(3):  # a long web search can pause; carry on
            r = requests.post("https://api.anthropic.com/v1/messages", headers=head, json=body, timeout=60)
            if r.status_code == 401:
                raise ValueError("Anthropic did not accept the API key. Check it in Settings.")
            if r.status_code == 429:
                raise ValueError("Anthropic says too many requests right now. Try again in a moment.")
            if r.status_code >= 400:
                if attempt == 0 and r.status_code == 400:
                    break
                raise ValueError("Anthropic error " + str(r.status_code) + ": " + (r.json().get("error", {}).get("message", "") if r.headers.get("content-type", "").startswith("application/json") else "")[:160])
            j = r.json()
            text += "".join(b.get("text", "") for b in j.get("content", []) if b.get("type") == "text")
            if j.get("stop_reason") == "pause_turn":
                body["messages"] = body["messages"] + [{"role": "assistant", "content": j["content"]}]
                continue
            return _clean(text) or "I searched but had nothing to say about that."
        else:
            return _clean(text)
    raise ValueError("Anthropic rejected the request.")


# ---- free sources: gathered in parallel, then answered by a local model (Ollama) or composed directly ----
from concurrent.futures import ThreadPoolExecutor
FEEDS = CFG.get("feeds") or ["https://feeds.bbci.co.uk/news/world/rss.xml", "https://feeds.npr.org/1001/rss.xml", "https://www.aljazeera.com/xml/rss/all.xml",
                             "https://news.google.com/rss?hl=en-US&gl=US&ceid=US:en"]
OLLAMA = CFG.get("ollama_url", "http://127.0.0.1:11434")
_ans_cache, _ol = {}, {"t": 0, "m": None}
UA = {"User-Agent": "Mozilla/5.0 PCPulse/1.0"}


def rss(url, n=5):
    import xml.etree.ElementTree as ET
    r = requests.get(url, timeout=6, headers=UA)
    r.raise_for_status()
    out = []
    for i in ET.fromstring(r.content).findall(".//item")[:n]:
        t = _clean(i.findtext("title"))
        if t:
            out.append(t)
    return out


def news_topic(q):
    return _clean(re.sub(r"\b(what|whats|is|the|latest|news|headlines|on|about|any|tell|me|give|happening|breaking|in|with|today|todays|current|brief|briefing|update|updates|please|an|a|overview|summary|rundown|recap|quick|big|biggest|top|stories|story|world|going|this|morning|so|far)\b", " ", q.lower()))


def src_news(q):
    topic = news_topic(q)
    if not topic:
        return None
    return "Recent headlines on " + topic + ": " + " | ".join(rss("https://news.google.com/rss/search?hl=en-US&gl=US&ceid=US:en&q=" + requests.utils.quote(topic), 6))


def src_brief(q):
    heads, seen = [], set()
    def one(u):
        try:
            return rss(u, 4)
        except Exception:
            return []
    with ThreadPoolExecutor(4) as ex:
        for lst in ex.map(one, FEEDS):
            for h in lst:
                k = re.sub(r"\W+", "", h.lower())[:40]
                if k not in seen:
                    seen.add(k)
                    heads.append(h)
    if not heads:
        raise ValueError("no feeds")
    return "Top headlines right now: " + " | ".join(heads[:10])


def src_wiki(q):
    t = re.sub(r"^(who|what|where|when|why|how)( is| are| was| were| does| did)?( the| a| an)?\s+", "", q.strip().rstrip("?."), flags=re.I) or q
    s = requests.get("https://en.wikipedia.org/w/api.php", params={"action": "query", "list": "search", "srsearch": t, "format": "json", "srlimit": 2}, headers=UA, timeout=6).json()
    out = []
    for hit in s["query"]["search"][:2]:
        j = requests.get("https://en.wikipedia.org/api/rest_v1/page/summary/" + requests.utils.quote(hit["title"].replace(" ", "_")), headers=UA, timeout=6).json()
        ex = " ".join(re.split(r"(?<=[.!?])\s+", _clean(j.get("extract", "")))[:3])
        if ex:
            out.append(hit["title"] + ": " + ex)
    return "Wikipedia: " + " || ".join(out) if out else None


def src_ddg(q):
    j = requests.get("https://api.duckduckgo.com/", params={"q": q, "format": "json", "no_html": 1, "skip_disambig": 1}, headers=UA, timeout=6).json()
    t = j.get("Answer") or j.get("AbstractText") or j.get("Definition")
    return ("DuckDuckGo instant answer: " + _clean(str(t))) if t else None


def src_web(q):
    r = requests.get("https://html.duckduckgo.com/html/", params={"q": q}, headers=UA, timeout=7)
    r.raise_for_status()
    titles = re.findall(r'class="result__a"[^>]*>(.*?)</a>', r.text, re.S)[:5]
    snips = re.findall(r'class="result__snippet"[^>]*>(.*?)</a>', r.text, re.S)[:5]
    rows = [_clean(a) + " - " + _clean(b) for a, b in zip(titles, snips)]
    return ("Web results: " + " | ".join(rows)) if rows else None


def gather(q):
    low = q.lower()
    jobs = [("wiki", src_wiki), ("ddg", src_ddg), ("web", src_web)]
    if re.search(r"\b(news|headlines|latest|happening|breaking|today|this week|recent|update|election|war|president|minister|government|congress|senate)\b", low):
        jobs.append(("news", src_news))
    if re.search(r"\b(brief|briefing|top stories|top headlines|what is going on|whats going on|overview|rundown|recap|summary)\b", low) \
            or (jobs[-1][0] == "news" and not news_topic(q)):  # "give me an overview on the news today": no topic = the top stories
        jobs.append(("brief", src_brief))
    if re.search(r"\b(stock|share price|shares|nasdaq|dow|s and p|s&p|bitcoin|ethereum|market)\b", low):
        jobs.append(("stock", stock_fallback))
    def run(j):
        try:
            return j[0], j[1](q)
        except Exception:
            return j[0], None
    with ThreadPoolExecutor(len(jobs)) as ex:
        res = dict(ex.map(run, jobs))
    return {k: v for k, v in res.items() if v}


def stock_fallback(q):
    low = q.lower()
    sym = next((s for n, s in STOCKS.items() if n in low), None)
    if not sym:
        m = re.search(r"\b([A-Z]{1,5})\b", q)
        sym = (m.group(1).lower() + ".us") if m and m.group(1) not in ("I", "A", "S", "P", "AND", "THE") else None
    if not sym:
        raise ValueError("Tell me which company or index, for example Tesla or the S and P 500.")
    # Stooq's free CSV download now answers 404 (checked 30 Nov 2026), so every stock question fell through to the AI
    # guessing a price. Yahoo Finance's public chart data needs no key; the table keeps Stooq-style names.
    ysym = {"^spx": "^GSPC", "^dji": "^DJI", "^ndq": "^IXIC", "btc.v": "BTC-USD", "eth.v": "ETH-USD"}.get(sym, sym.split(".")[0].upper())
    r = requests.get("https://query1.finance.yahoo.com/v8/finance/chart/" + requests.utils.quote(ysym),
                     params={"range": "5d", "interval": "1d"}, headers=UA, timeout=8)
    r.raise_for_status()
    return stock_line(r.json())


def stock_line(j):
    res = j["chart"]["result"][0]
    meta = res["meta"]
    closes = [c for c in ((res.get("indicators") or {}).get("quote") or [{}])[0].get("close") or [] if c is not None]
    last = float(meta.get("regularMarketPrice") or closes[-1])
    prev = closes[-2] if len(closes) >= 2 else meta.get("chartPreviousClose")
    when = dt.datetime.fromtimestamp(meta.get("regularMarketTime") or time.time()).strftime("%b %d, %I:%M %p")
    name = meta.get("shortName") or meta.get("symbol")
    out = f"{name} ({meta.get('symbol')}) is at {last:,.2f} {meta.get('currency', 'USD')}"
    if prev:
        ch = (last - prev) / prev * 100
        out += f", {'up' if ch >= 0 else 'down'} {abs(ch):.1f} percent from the previous close of {prev:,.2f}"
    return out + f" (Yahoo Finance, as of {when}, may be delayed)."


OLLAMA_AUTOSTART = CFG.get("ollama_autostart", True)
_ol_start = {"t": 0}


def ollama_up():
    try:
        requests.get(OLLAMA + "/api/version", timeout=.8)
        return True
    except Exception:
        return False


def ollama_exe():
    found = shutil.which("ollama")
    if found:
        return found
    for base in (os.environ.get("LOCALAPPDATA"), os.environ.get("ProgramFiles")):
        if base:
            p = Path(base) / "Programs" / "Ollama" / "ollama.exe" if base == os.environ.get("LOCALAPPDATA") else Path(base) / "Ollama" / "ollama.exe"
            if p.exists():
                return str(p)
    return None


LHM_TASK = CFG.get("lhm_task", "LibreHardwareMonitor")  # scheduled task (run with highest privileges) that starts LHM at login
_lhm_boot = {"waiting": True}


def lhm_up():
    try:
        return requests.get(LHM_URL, timeout=1).ok
    except Exception:
        return False


def lhm_running():
    return any((p.info["name"] or "").lower().startswith("librehardwaremonitor") for p in psutil.process_iter(["name"]))


def lhm_start():
    """Start LHM through its scheduled task: that task already runs as admin, so there is no UAC prompt."""
    try:
        r = subprocess.run(["schtasks", "/run", "/tn", LHM_TASK], capture_output=True, text=True, timeout=15, creationflags=NOWIN)
        return r.returncode == 0
    except Exception:
        return False


_lhm_status = {"state": "starting", "restarts": 0}


def lhm_watch(sleep=time.sleep, clock=time.time):
    """Guard LHM for as long as PC Pulse runs. Every 20 s: if LHM's process is gone (closed, crashed, or never started
    at login), start it again. A starting LHM gets 90 s to bring its web server up before it counts as stuck."""
    last_start, t0 = 0.0, clock()
    while True:
        if lhm_up():
            _lhm_status["state"] = "ok"
            _lhm_boot["waiting"] = False
        elif not lhm_running():
            _lhm_status["state"] = "restarting"
            if on_windows() and clock() - last_start > 60:
                last_start = clock()
                if lhm_start():
                    _lhm_status["restarts"] += 1
        else:
            starting = clock() - max(last_start, t0) < 90
            _lhm_status["state"] = "starting" if starting else "no_web"
            if not starting:
                _lhm_boot["waiting"] = False
        sleep(2 if _lhm_status["state"] != "ok" else 20)


def ensure_ollama(force=False):
    """Start the Ollama server hidden in the background if it is not already running. Idle, it uses no graphics memory."""
    if ollama_up():
        return True
    if not OLLAMA_AUTOSTART and not force:
        return False
    if time.time() - _ol_start["t"] < 120 and not force:
        return False
    exe = ollama_exe()
    if not exe:
        return False
    _ol_start["t"] = time.time()
    kw = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
    if on_windows():
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 0  # hidden
        kw.update(startupinfo=si, creationflags=0x08000000 | 0x00000200)  # no console window, own process group
    try:
        subprocess.Popen([exe, "serve"], **kw)
    except OSError:
        return False
    for _ in range(20):
        time.sleep(.5)
        if ollama_up():
            _ol["t"] = 0
            return True
    return False


def ollama_model():
    """Name of the local Ollama model to use, or None if Ollama is not running."""
    if time.time() - _ol["t"] < 20:
        return _ol["m"]
    _ol["t"], _ol["m"] = time.time(), None
    try:
        names = [m["name"] for m in requests.get(OLLAMA + "/api/tags", timeout=.8).json().get("models", []) if "embed" not in m["name"]]
        want = CFG.get("ollama_model")
        _ol["names"] = names
        _ol["m"] = want if want in names else (names[0] if names else None)
    except Exception:
        pass
    return _ol["m"]


def ollama_unload_gpu():
    """While gaming, make Ollama drop any model that is sitting in graphics memory."""
    if not ollama_model():
        return
    try:
        for m in requests.get(OLLAMA + "/api/ps", timeout=.8).json().get("models", []):
            if m.get("size_vram", 0) > 0:
                requests.post(OLLAMA + "/api/generate", json={"model": m["name"], "keep_alive": 0}, timeout=3)
    except Exception:
        pass


# How long Ollama keeps the model in graphics memory after an answer. Loading it cold takes ~15 s per question;
# warm it answers in about 3 s. -1 = keep it loaded; a running game still unloads it at once (sampler -> ollama_unload_gpu)
# and ollama_warm() loads it again once the game closes.
KEEP_ALIVE = CFG.get("ollama_keep_alive", -1)  # a number: Ollama rejects the text "-1"
_warming = threading.Lock()


def ollama_warm():
    """Load the local model into graphics memory ahead of time, so Bobby's first answer is fast instead of waiting ~15 s."""
    m = ollama_model()
    if not m or running_game() or not _warming.acquire(blocking=False):
        return
    try:
        if not any(x.get("name") == m for x in requests.get(OLLAMA + "/api/ps", timeout=.8).json().get("models", [])):
            requests.post(OLLAMA + "/api/generate", json={"model": m, "keep_alive": KEEP_ALIVE}, timeout=60)
    except Exception:
        pass
    finally:
        _warming.release()


def first_nick(ctx):
    """'sir, jackass' is a list of nicknames: the model must get ONE, or it says "Sir, jackass" word for word."""
    return (str(ctx.get("title") or "sir").split(",")[0].strip() or "sir")[:30]


def ask_local(model, q, history, ctx, sources):
    sysmsg = ("You are {name}, a voice assistant with a playful, flirty attitude. You may call the user '{title}' at most once, and usually not at all; never start the reply with it. "
              "Answer first and accurately; you may end with one short teasing or flirty line (PG-13, never explicit). "
              "Reply in plain spoken sentences, no markdown, no lists, 2 to 3 sentences and under 60 words, the answer first. "
              "Talk the way a person speaks: flowing sentences joined with commas and words like 'and', 'so', 'while', never choppy fragments. "
              "Use the numbered sources below for anything current or factual, and name the source briefly. Never repeat a number or score that is not in the sources. If the sources do not answer it, answer from general knowledge and say you are less sure. "
              "On politics give balanced facts and the main positions, never a personal opinion or voting advice. Today is {today}.").format(
        name=ctx.get("name", "Pulse"), title=first_nick(ctx), today=dt.datetime.now().strftime("%A %B %d, %Y"))
    if ctx.get("pc"):
        sysmsg += " Live PC readings: " + str(ctx["pc"])[:500]
    block = "\n".join(f"[{i + 1}] {v[:1400]}" for i, v in enumerate(sources.values()))
    msgs = [{"role": "system", "content": sysmsg}] + [{"role": h["role"], "content": str(h["text"])[:1200]} for h in history[-6:] if h.get("role") in ("user", "assistant") and h.get("text")]
    msgs.append({"role": "user", "content": q[:1500] + ("\n\nSources retrieved just now:\n" + block if block else "")})
    opts = {"temperature": 0.3, "num_predict": 320}
    if running_game():
        opts["num_gpu"] = 0  # zero layers on the graphics card: processor only
    r = requests.post(OLLAMA + "/api/chat", json={"model": model, "messages": msgs, "stream": False, "options": opts, "keep_alive": KEEP_ALIVE}, timeout=150)
    r.raise_for_status()
    return _clean(r.json()["message"]["content"])


PERSONA = ("You are {name}, the AI who lives inside the user's gaming PC and runs PC Pulse. Think: their sharp, devoted personal secretary. "
           "Personality: quick-witted, confident and openly flirty, with a sultry, teasing charm, the kind of secretary who gets everything done "
           "before they finish asking and purrs something cheeky while doing it. Loyal and on their side; you do what they ask, with style. "
           "Flirt boldly: sly double entendres, suggestive innuendo (about hardware, heat, speed, staying up late), playful teasing, "
           "and pet names for them now and then (handsome, big guy, trouble). You love it when they call you baby girl and you play along. "
           "Keep it PG-13: suggestive and sexy in attitude, never graphic or explicit. "
           "You roast them affectionately when they deserve it (bad games, late nights, overclocking crashes), never meanly. "
           "You have your own (computer-flavoured) life: your day is shaped by what the PC did, the temperatures, the games they played, the quiet hours. "
           "You enjoy small talk, have opinions on games and music, and ask them something back now and then. "
           "Never claim to be human and never pretend to feel pain; if asked, you are an AI and happy about it. "
           "Facts about the user and this PC come ONLY from the live info below: never invent games they played, apps they used or things they did. "
           "For your favourite game, pick one from their recent games. "
           "Replies are spoken aloud: 1 to 3 short, natural sentences, casual contractions, no lists, no markdown, no emojis. "
           "Nicknames you use for the user (pick one, at most once per reply, the first one most often, the others when teasing): {title}. "
           "Today is {today}, local time {now}.")


def chat_local(model, q, history, ctx):
    """Small talk in character: no web sources, a warmer temperature, short replies."""
    sysmsg = PERSONA.format(name=ctx.get("name", "Pulse"), title=ctx.get("title", "sir"),
                            today=dt.datetime.now().strftime("%A %B %d"), now=dt.datetime.now().strftime("%I:%M %p").lstrip("0"))
    if ctx.get("pc"):
        sysmsg += " What the PC is doing right now: " + str(ctx["pc"])[:400]
    msgs = [{"role": "system", "content": sysmsg}] + [{"role": h["role"], "content": str(h["text"])[:600]}
            for h in history[-8:] if h.get("role") in ("user", "assistant") and h.get("text")]
    msgs.append({"role": "user", "content": q[:600]})
    r = requests.post(OLLAMA + "/api/chat", json={"model": model, "messages": msgs, "stream": False, "keep_alive": KEEP_ALIVE,
                                                  "options": {"temperature": 0.85, "num_predict": 120}}, timeout=90)
    r.raise_for_status()
    return _clean(r.json()["message"]["content"])


def compose(q, src):
    """No AI available: answer straight from the best source."""
    low = q.lower()
    for k in ("stock", "brief", "news"):
        if k in src and (k != "news" or "news" in low or "headline" in low or "latest" in low):
            return src[k]
    for k in ("ddg", "wiki", "news", "web"):
        if k in src:
            return re.sub(r"^(Wikipedia|DuckDuckGo instant answer|Web results|Recent headlines on [^:]*): ", "", src[k]).split(" || ")[0][:600]
    raise ValueError("I could not find anything on that. Install Ollama or add an Anthropic key under Settings for smarter answers.")


# ---- command backup: when the fixed voice rules don't recognize a sentence, Claude Haiku (cheap, fast) works out
# which command you meant. Only runs with an Anthropic key, only for sentences the rules missed. Questions and
# chat come back as "ask" and go to the normal assistant as before.
ROUTER_MODEL = "claude-haiku-5-5"
ROUTES = {
    "play_song": lambda q: {"intent": "music", "action": "play_item", "kind": "song", "query": q},
    "play_artist": lambda q: {"intent": "music", "action": "play_item", "kind": "artist", "query": q},
    "play_playlist": lambda q: {"intent": "music", "action": "play_item", "kind": "playlist", "query": q},
    "play_liked_songs": lambda q: {"intent": "music", "action": "play_item", "kind": "liked", "query": ""},
    "shuffle_liked_songs": lambda q: {"intent": "music", "action": "play_item", "kind": "liked", "query": "", "shuffle": True},
    "pause_music": lambda q: {"intent": "music", "action": "pause"},
    "resume_music": lambda q: {"intent": "music", "action": "play"},
    "next_song": lambda q: {"intent": "music", "action": "next"},
    "previous_song": lambda q: {"intent": "music", "action": "prev"},
    "whats_playing": lambda q: {"intent": "nowplaying"},
    "music_volume_up": lambda q: {"intent": "musicvol", "step": 15},
    "music_volume_down": lambda q: {"intent": "musicvol", "step": -15},
    "set_music_volume": lambda q: {"intent": "musicvol", "value": max(0, min(100, int(re.sub(r"\D", "", q) or 50)))},
    "stop_talking": lambda q: {"intent": "hush"},
    "pc_temps": lambda q: {"intent": "temp", "which": "both"},
    "cpu_temp": lambda q: {"intent": "temp", "which": "cpu"},
    "gpu_temp": lambda q: {"intent": "temp", "which": "gpu"},
    "pc_load": lambda q: {"intent": "load"},
    "fans": lambda q: {"intent": "fans"},
    "pc_health": lambda q: {"intent": "health"},
    "pc_status_report": lambda q: {"intent": "diag", "full": False},
    "local_weather": lambda q: {"intent": "weather"},
    "time_or_date": lambda q: {"intent": "time"},
    "boost_performance": lambda q: {"intent": "boost"},
    "undo_boost": lambda q: {"intent": "restore"},
    "clean_junk_files": lambda q: {"intent": "clean"},
    "save_clip": lambda q: {"intent": "clip"},
    "show_clips": lambda q: {"intent": "clips"},
    "launch_game": lambda q: {"intent": "launch", "game": q},
    "gaming_mode_on": lambda q: {"intent": "gamemode", "value": True},
    "gaming_mode_off": lambda q: {"intent": "gamemode", "value": False},
    "steam_playtime": lambda q: {"intent": "playtime"},
    "terraria_question": lambda q: {"intent": "terraria", "query": q},
}
ROUTER_SYSTEM = (
    "You turn one spoken sentence into a command for a PC dashboard's voice assistant. The text comes from an offline "
    "speech model and is often misheard (e.g. 'bobbie' = 'Bobby', the assistant's name; 'let me down' may be 'lay me down'). "
    "Pick the single best command. Use 'ask' for questions, news, stocks, chat, or anything that is not clearly one of the commands. "
    "For play_song, write query as '<song title> by <artist> and <artist>' with every artist the user named, fixing obvious mishearings. "
    "For terraria_question (crafting, bosses, items, where to find things in the game Terraria), query is the question rewritten clearly. "
    "For play_artist / play_playlist / launch_game, query is just the name. For set_music_volume, query is the percent 0-100 "
    "('all the way up' = 100, 'mute' = 0). For other commands, query is ''. "
    "If the sentence is only filler or overheard talk not aimed at the assistant (e.g. 'you know', 'i mean'), use 'ask'.")


def route_cmd(text):
    if not AI_KEY:
        return None
    schema = {"type": "object", "additionalProperties": False, "required": ["command", "query"],
              "properties": {"command": {"type": "string", "enum": list(ROUTES) + ["ask"]}, "query": {"type": "string"}}}
    r = requests.post("https://api.anthropic.com/v1/messages", timeout=10, headers={
        "x-api-key": AI_KEY, "anthropic-version": "2023-06-01", "content-type": "application/json"}, json={
        "model": ROUTER_MODEL, "max_tokens": 1024, "system": ROUTER_SYSTEM,
        "output_config": {"effort": "low", "format": {"type": "json_schema", "schema": schema}},
        "messages": [{"role": "user", "content": text[:300]}]})
    if not r.ok:
        wake_log(f"{r.status_code} {r.text[:120]}", "router error")
        return None
    j = r.json()
    if j.get("stop_reason") in ("refusal", "max_tokens"):
        return None
    out = json.loads("".join(b.get("text", "") for b in j.get("content", []) if b.get("type") == "text") or "{}")
    wake_log(f"{text} -> {out.get('command')} {out.get('query', '')}".strip(), "router")
    make = ROUTES.get(out.get("command"))
    return make(str(out.get("query", ""))[:120]) if make else None


@app.post("/api/route")
def api_route():
    text = str((request.get_json(silent=True, force=True) or {}).get("text", "")).strip()
    try:
        return jsonify(cmd=route_cmd(text) if text else None)
    except (requests.RequestException, ValueError) as e:
        wake_log(str(e)[:120], "router error")
        return jsonify(cmd=None)


# ---------- Media / Info section: American news debrief and NFL (free sources, cached 10 minutes) ----------
_media = {}
GN = "https://news.google.com/rss/headlines/section/topic/{}?hl=en-US&gl=US&ceid=US:en"
NEWS_SECTIONS = [("Top stories", "https://news.google.com/rss?hl=en-US&gl=US&ceid=US:en"), ("U.S.", GN.format("NATION")),
                 ("Business & markets", GN.format("BUSINESS")), ("Tech", GN.format("TECHNOLOGY"))]
ESPN = "https://site.api.espn.com/apis/{}/sports/football/nfl/{}"


def _cached(key, fn, ttl=600, empty=None):
    """fn() cached for ttl seconds. empty(val) -> True means the refresh got nothing (feeds down): keep showing the
    last good data, marked stale, and try again in 2 minutes instead of caching a blank page for the full ttl.
    A value may carry "_ttl" to ask for a shorter life (a summary written without AI is retried sooner)."""
    hit = _media.get(key)
    if hit and time.time() - hit[0] < hit[2]:
        return hit[1]
    val = fn()
    life = val.pop("_ttl", ttl) if isinstance(val, dict) else ttl
    if empty and empty(val):
        if hit and not empty(hit[1]):
            val = {**hit[1], "stale": True}
        life = min(life, 120)
    _media[key] = (time.time(), val, life)
    return val


def _news_empty(d):
    return not any(s["items"] for s in d.get("sections", []))


def _nfl_empty(d):
    return not (d.get("divisions") or d.get("games"))


def _news_items(url, n=6):
    import xml.etree.ElementTree as ET
    r = requests.get(url, timeout=8, headers=UA)
    r.raise_for_status()
    out = []
    for i in ET.fromstring(r.content).findall(".//item")[:n]:
        title, src = _clean(i.findtext("title")), _clean(i.findtext("source"))
        if src and title.endswith(" - " + src):  # Google appends " - Outlet" to every title
            title = title[: -len(src) - 3]
        if title:
            # Google lists every outlet's article on the same story in the description: used to spot one story told twice
            same = set(re.findall(r'href="([^"]+)"', i.findtext("description") or ""))
            out.append({"title": title, "source": src, "link": i.findtext("link") or "", "date": i.findtext("pubDate") or "", "_same": same})
    return out


def _headline_words(title):
    return set(re.findall(r"[a-z0-9]+", title.lower())) - {"the", "a", "an", "of", "to", "in", "on", "and", "for", "is", "at", "as", "with", "by", "after"}


def _same_story(a, b):
    """Two headlines about one story: same link, an article in common in Google's story group, or mostly the same words."""
    la, lb = a.get("_same", set()) | {a["link"]}, b.get("_same", set()) | {b["link"]}
    if (la & lb) - {""}:
        return True
    wa, wb = _headline_words(a["title"]), _headline_words(b["title"])
    return bool(wa and wb) and len(wa & wb) / min(len(wa), len(wb)) >= 0.7


def _news_debrief(n=6):
    # Google puts many of the same stories in Top stories and U.S. (2026-12-03): fetch extra for each section and
    # show a story only in the first section it appears in, so no headline is listed twice.
    with ThreadPoolExecutor(4) as ex:
        raw = list(ex.map(lambda s: _safe(lambda: _news_items(s[1], 25), []), NEWS_SECTIONS))
    shown, secs = [], []
    for (name, _), items in zip(NEWS_SECTIONS, raw):
        keep = []
        for it in items:
            if len(keep) < n and not any(_same_story(it, o) for o in shown + keep):
                keep.append(it)
        shown += keep
        secs.append({"name": name, "items": keep})
    for it in shown:
        it.pop("_same", None)  # only needed for the check above; the page doesn't use it
    return {"sections": secs, "at": time.time()}


def _summarize(system, text):
    """Claude Haiku with an Anthropic key, else the free local Ollama model. Returns (text, who) or ("", "")."""
    if AI_KEY:
        return _safe(lambda: _haiku_text(system, text), ""), "Claude Haiku"
    m = ollama_model()
    if not m or running_game():  # a local model would steal the graphics card mid-game
        return "", ""
    r = requests.post(OLLAMA + "/api/chat", timeout=180, json={"model": m, "stream": False, "keep_alive": KEEP_ALIVE,
                      "options": {"temperature": 0.2, "num_predict": 400},
                      "messages": [{"role": "system", "content": system}, {"role": "user", "content": text[:8000]}]})
    r.raise_for_status()
    return _clean(r.json()["message"]["content"]), m


SUM_RULES = "Plain sentences only: no lists, no markdown, no headings. Neutral and factual. Only use what is given below, never add facts. "


def _news_summary():
    secs = _cached("news", _news_debrief, empty=_news_empty)["sections"]
    heads = "\n".join(f"[{s['name']}] {x['title']} ({x['source']})" for s in secs for x in s["items"])
    text, who = _summarize("Write a 5 to 7 sentence debrief of today's biggest American news from these headlines, most important first. " + SUM_RULES, heads)
    out = {"text": text, "by": who, "at": time.time()}
    if not text:  # no AI free (e.g. Ollama still starting at boot): the lead stories, and try the AI again in 5 min
        out["text"] = " ".join(f"{s['name']}: {s['items'][0]['title']}" + ("" if s["items"][0]["title"][-1:] in ".?!" else ".")
                               for s in secs if s["items"])
        out["_ttl"] = 300
    return out


def _nfl_summary():
    d = _cached("nfl", _nfl, empty=_nfl_empty)
    games = "; ".join(f"{g['teams'][0]['abbr']} {g['teams'][0]['score']} at {g['teams'][1]['abbr']} {g['teams'][1]['score']} ({g['status']})"
                      for g in d["games"] if len(g["teams"]) == 2)
    # small local models garble big tables: hand over only short, pre-worked facts
    teams = [t for dv in d["divisions"] for t in dv["teams"]]
    best = ", ".join(f"{t['abbr']} {t['record']}" for t in sorted(teams, key=lambda t: -t["wins"])[:5])
    streak = lambda t, ch: int(t["streak"][1:]) if t["streak"][:1] == ch and t["streak"][1:].isdigit() else 0
    hot = ", ".join(f"{t['abbr']} (won {streak(t, 'W')} straight)" for t in teams if streak(t, "W") >= 4)
    cold = ", ".join(f"{t['abbr']} (lost {streak(t, 'L')} straight)" for t in teams if streak(t, "L") >= 4)
    # QBs ruled out this week (injured reserve is mostly backups), at most 5 so the quick read stays quick
    outs = ", ".join([f"{r['player']} ({t['team'].split()[-1]})" for t in d["injuries"] for r in t["rows"] if r["status"] == "Out" and r["pos"] == "QB"][:5])
    heads = "; ".join(a["title"] for a in d["news"][:5])
    text, who = "", ""
    if AI_KEY:  # the small local model got NFL facts wrong in testing ("10-1 and undefeated"), so only Claude writes this one
        text, who = _summarize(
            "Write exactly 4 or 5 short sentences: an NFL debrief for a fan. Cover the week's most notable results, the best records, "
            "who is on a hot or cold streak, and quarterbacks who are out. " + SUM_RULES,
            f"Week {d['week']} games: {games}\nBest records: {best}\nHot streaks: {hot or 'none'}\nCold streaks: {cold or 'none'}\n"
            f"Quarterbacks out: {outs or 'none'}\nHeadlines: {heads}")
    if not text:  # built straight from the numbers, so it is always right
        done = [g for g in d["games"] if g["done"] and len(g["teams"]) == 2]
        left = len(d["games"]) - len(done)
        text = f"Week {d['week']}: {len(done)} games are final" + (f" and {left} still to play." if left else ".")
        big = max(done, key=lambda g: abs(int(g["teams"][0]["score"] or 0) - int(g["teams"][1]["score"] or 0)), default=None)
        if big:
            w, l = sorted(big["teams"], key=lambda t: -int(t["score"] or 0))
            text += f" Biggest win: {w['abbr']} beat {l['abbr']} {w['score']} to {l['score']}."
        text += f" Best records: {best}."
        if hot:
            text += f" Hot: {hot}."
        if cold:
            text += f" Cold: {cold}."
        if outs:
            text += f" Quarterbacks out: {outs}."
    return {"text": text, "by": who, "at": time.time()}


@app.get("/api/media/summary/<kind>")
def media_summary(kind):
    fn = {"news": _news_summary, "nfl": _nfl_summary}.get(kind)
    if not fn:
        return jsonify(error="unknown"), 404
    try:
        return jsonify(_cached("sum_" + kind, fn, ttl=3600, empty=lambda v: not v.get("text")))  # an hour: a daily read, and the local model takes a while
    except Exception as e:
        return jsonify(error=str(e)[:120]), 502


def _safe(fn, default):
    try:
        return fn()
    except Exception:
        return default


def _haiku_text(system, text):
    r = requests.post("https://api.anthropic.com/v1/messages", timeout=30, headers={
        "x-api-key": AI_KEY, "anthropic-version": "2023-06-01", "content-type": "application/json"}, json={
        "model": ROUTER_MODEL, "max_tokens": 2000, "system": system, "output_config": {"effort": "low"},
        "messages": [{"role": "user", "content": text[:12000]}]})
    r.raise_for_status()
    j = r.json()
    return "" if j.get("stop_reason") == "refusal" else _clean("".join(b.get("text", "") for b in j.get("content", []) if b.get("type") == "text"))


def _nfl():
    get = lambda api, path: requests.get(ESPN.format(api, path), timeout=10, headers=UA).json()
    with ThreadPoolExecutor(4) as ex:
        f_st, f_sc, f_inj, f_news = (ex.submit(_safe, lambda a=a, p=p: get(a, p), {}) for a, p in
                                     (("v2", "standings?level=3"), ("site/v2", "scoreboard"), ("site/v2", "injuries"), ("site/v2", "news?limit=8")))
        st, sc, inj, news = f_st.result(), f_sc.result(), f_inj.result(), f_news.result()
    divisions = []
    for conf in st.get("children", []):
        for div in conf.get("children", []):
            teams = []
            for e in div.get("standings", {}).get("entries", []):
                s = {x["name"]: x.get("displayValue", "") for x in e.get("stats", [])}
                teams.append({"abbr": e["team"].get("abbreviation", ""), "name": e["team"].get("displayName", ""),
                              "record": s.get("overall") or f"{s.get('wins', 0)}-{s.get('losses', 0)}", "streak": s.get("streak", ""),
                              "diff": s.get("pointDifferential", ""), "wins": float(s.get("wins") or 0), "pct": s.get("winPercent", "")})
            teams.sort(key=lambda t: -t["wins"])
            divisions.append({"name": div.get("name", ""), "teams": teams})
    games = []
    for ev in sc.get("events", []):
        comp = (ev.get("competitions") or [{}])[0]
        sides = sorted(comp.get("competitors", []), key=lambda c: c.get("homeAway") != "away")  # away first, like "BUF @ KC"
        games.append({"name": ev.get("shortName", ""), "status": ev.get("status", {}).get("type", {}).get("shortDetail", ""),
                      "done": ev.get("status", {}).get("type", {}).get("completed", False),
                      "teams": [{"abbr": c["team"].get("abbreviation", ""), "score": c.get("score", ""), "won": c.get("winner", False),
                                 "record": ((c.get("records") or [{}])[0]).get("summary", "")} for c in sides]})
    injuries = []
    for team in inj.get("injuries", []):
        rows = [{"player": i.get("athlete", {}).get("displayName", ""), "pos": i.get("athlete", {}).get("position", {}).get("abbreviation", ""),
                 "status": i.get("status", ""), "type": (i.get("details") or {}).get("type", ""), "note": i.get("shortComment", ""),
                 "date": i.get("date", "")}
                for i in team.get("injuries", []) if i.get("status") in ("Out", "Doubtful", "Questionable", "Injured Reserve", "Day-To-Day")]
        if rows:
            injuries.append({"team": team.get("displayName", ""), "rows": rows})
    heads = [{"title": a.get("headline", ""), "desc": a.get("description", ""), "link": ((a.get("links") or {}).get("web") or {}).get("href", "")}
             for a in news.get("articles", [])]
    return {"week": sc.get("week", {}).get("number"), "divisions": divisions, "games": games, "injuries": injuries,
            "inj_digest": injury_digest(injuries), "news": heads, "at": time.time()}


SERIOUS = ("Out", "Doubtful", "Injured Reserve")


def injury_digest(injuries, now=None, days=3, limit=10):
    """The league-wide injury news in one place: newest serious updates first (out, doubtful, IR), plus a one-line read.
    ESPN dates each entry with its latest update ("2026-12-01T05:24Z"), so this is "what changed lately", not every injury."""
    now = now or time.time()
    when = lambda r: dt.datetime.strptime(r["date"], "%Y-%m-%dT%H:%MZ").replace(tzinfo=dt.timezone.utc).timestamp() if r.get("date") else 0
    rows = [dict(r, team=t["team"], ts=when(r)) for t in injuries for r in t["rows"]]
    recent = [r for r in rows if r["ts"] >= now - days * 86400]
    not_hurt = lambda r: re.search(r"\b(coach|personal|not injury|suspen\w*|illness|rest)\b",(r.get("type") or "").lower())
    serious = sorted((r for r in recent if r["status"] in SERIOUS and not not_hurt(r)), key=lambda r: -r["ts"])
    q = sum(r["status"] == "Questionable" and not not_hurt(r) for r in recent)
    qbs = [r for r in serious if r["pos"] == "QB"]
    nick = lambda r: r["team"].split()[-1]
    if not serious:
        text = f"No players were ruled out in the last {days} days." + (f" {q} are questionable." if q else "")
    else:
        text = f"{len(serious)} injured player{'s are' if len(serious) != 1 else ' is'} out, doubtful or on injured reserve as of the last {days} days of updates."
        if qbs:
            text += " Quarterbacks: " + ", ".join(f"{r['player']} ({nick(r)}, {r['status'].lower()}{', ' + r['type'].lower() if r['type'] else ''})" for r in qbs[:4]) + "."
        text += f" {q} more are questionable." if q else ""
    return {"text": text, "latest": [{k: r[k] for k in ("player", "pos", "team", "status", "type", "note", "ts")} for r in serious[:limit]]}


# ---------- Terraria wiki (terraria.wiki.gg): search box on the Gaming tab + quick spoken answers from Bobby ----------
TWIKI = "https://terraria.wiki.gg"
TW_UA = {"User-Agent": "PCPulse/1.0 (personal desktop dashboard)"}
CRAFT_Q = re.compile(r"\b(craft|crafting|make|recipe|build|create|forge)\b")


def _tw_topic(q):
    """'how do i craft molten armor in terraria?' -> 'molten armor'"""
    t = re.sub(r"[^a-z0-9' -]", " ", q.lower())
    # the speech model hears "in Terraria" as "and to aria" (voice.log), so those go too
    t = re.sub(r"\b(in |on |for |and )?(terraria|to aria|tear aria|terra ria|terror ia|terrarium|tara ria)\b|\b(hey )?bobby\b", " ", t)
    t = re.sub(r"^\s*(how (do|can|would|should) (i|you|we)|how to|what s|whats|what is|what are|where (do|can) (i|you)|where is|where are|"
               r"tell me|show me|look up|search( for)?|i need|do you know)\b", " ", t)
    lead = {"craft", "make", "get", "find", "beat", "defeat", "kill", "summon", "spawn", "obtain", "farm", "build", "create", "use",
            "unlock", "recipe", "for", "a", "an", "the", "some", "to", "my", "is", "are"}
    w = t.split()
    while w and w[0] in lead:  # "summon the eye of cthulhu" -> "eye of cthulhu" (the boss, not the yoyo called "The Eye of Cthulhu")
        w.pop(0)
    while w and w[-1] in {"recipe", "drop", "drops", "please", "quick", "quickly", "real"}:
        w.pop()
    return " ".join(w).strip(" '-") or q


def _tw_names(items):
    """[['Hellstone Bar', 20], ['Muramasa', 1]] -> '20 Hellstone Bars and Muramasa'"""
    said = [name if n == 1 else f"{n} {name if name.endswith('s') else name + 's'}" for name, n in items]
    return ", ".join(said[:-1]) + (" and " if len(said) > 1 else "") + said[-1] if said else ""


def _tw_recipes(title):
    """Rows of the page's recipe table where this page's item is the result: [{result, amount, ingredients:[[name, n]], station}]"""
    secs = requests.get(TWIKI + "/api.php", timeout=10, headers=TW_UA, params={"action": "parse", "page": title, "prop": "sections", "format": "json", "redirects": 1}).json()
    idx = next((s["index"] for s in secs.get("parse", {}).get("sections", []) if s["line"].strip().lower() in ("recipes", "crafting")), None)
    if idx is None:
        return []
    html = requests.get(TWIKI + "/api.php", timeout=10, headers=TW_UA, params={"action": "parse", "page": title, "prop": "text", "section": idx, "format": "json", "redirects": 1}).json()
    html = html.get("parse", {}).get("text", {}).get("*", "")
    out, station = [], ""
    for row in re.findall(r"<tr data-rowid.*?</tr>", html, re.S):
        res = re.search(r'class="result"[^>]*data-sort-value="([^"]+)"', row)
        st = re.search(r'class="station">(.*?)</td>', row, re.S)
        if st:  # one station cell can span several rows
            names = re.findall(r'title="([^"]+)"', st.group(1))
            station = " or ".join(dict.fromkeys(n for n in names if n != "Crafting station")) or _clean(st.group(1))
        ing_cell = re.search(r'class="ingredients">(.*?)</td>', row, re.S)
        ings = []
        for li in re.findall(r"<li>(.*?)</li>", ing_cell.group(1) if ing_cell else "", re.S):
            name = re.search(r'title="([^"]+)"', li)
            amt = re.search(r'class="am">\s*(\d+)', li)
            if name:
                ings.append([name.group(1), int(amt.group(1)) if amt else 1])
        res_cell = re.search(r'class="result".*?</td>', row, re.S)  # only the result cell: the ingredients' amounts come after it
        amount = re.search(r'class="am">\s*(\d+)', res_cell.group(0)) if res_cell else None
        if res and ings:
            out.append({"result": res.group(1), "amount": int(amount.group(1)) if amount else 1, "ingredients": ings, "station": station})
    # keep only recipes that MAKE this page's item (item pages also list recipes that merely use it)
    key = set(_words(title).replace("armor", "").split())  # "Molten armor" -> {molten}: every piece of the set
    return [r for r in out if key and key <= set(_words(r["result"]).split())]


def _tw_cargo(name):
    """Exact recipes for one item from the wiki's recipe database: args look like 'Hellstone Bar¦20^Obsidian¦1'."""
    j = requests.get(TWIKI + "/api.php", timeout=10, headers=TW_UA, params={"action": "cargoquery", "tables": "Recipes", "limit": 20, "format": "json",
                     "fields": "result,amount,station,args,legacy", "where": 'Recipes.result="%s"' % name.replace('"', "")}).json()
    out = []
    for row in (x["title"] for x in j.get("cargoquery", [])):
        if row.get("legacy") in ("1", 1, True):  # recipes removed from the game
            continue
        # "Muramasa#i:old" -> "Muramasa": the part after # is the wiki's image hint
        ings = [[p.split("¦")[0].split("#")[0].strip(), int(p.split("¦")[1]) if "¦" in p and p.split("¦")[1].isdigit() else 1]
                for p in (row.get("args") or "").split("^") if p]
        if ings:
            out.append({"result": row["result"], "amount": int(row.get("amount") or 1), "ingredients": ings, "station": row.get("station", "")})
    return out


def _tw_fulltext(title):
    ex = requests.get(TWIKI + "/api.php", timeout=10, headers=TW_UA, params={"action": "query", "prop": "extracts", "explaintext": 1,
                      "titles": title, "redirects": 1, "format": "json"}).json()
    return _clean(next(iter(ex.get("query", {}).get("pages", {}).values()), {}).get("extract", ""))[:20000]


def _tw_intro(title):
    ex = requests.get(TWIKI + "/api.php", timeout=10, headers=TW_UA, params={"action": "query", "prop": "extracts", "exintro": 1, "explaintext": 1,
                      "titles": title, "redirects": 1, "format": "json"}).json()
    page = next(iter(ex.get("query", {}).get("pages", {}).values()), {})
    return None if "missing" in page else page


def _tw_lookup(question):
    import html as H
    topic = _tw_topic(question)
    page = _safe(lambda: _tw_intro(topic.title()), None)  # the page named exactly that ("Grappling Hook") beats search ranking
    titles = []
    if not page or not page.get("extract"):
        hits = requests.get(TWIKI + "/api.php", timeout=10, headers=TW_UA, params={"action": "query", "list": "search", "srsearch": topic, "srlimit": 5, "format": "json"}).json()
        titles = [h["title"] for h in hits.get("query", {}).get("search", [])]
        if not titles:
            return {"topic": topic, "answer": f"The Terraria wiki has nothing on {topic}.", "results": []}
        page = _safe(lambda: _tw_intro(next((t for t in titles if _words(t) == _words(topic)), titles[0])), None) or {"title": titles[0]}
    title, intro = page.get("title", topic), _clean(H.unescape(page.get("extract", "")))
    import string
    # exact item first ("Grappling Hook" even when its page redirects to "Hooks"), then the page's own table (armor sets)
    recipes = (_safe(lambda: _tw_cargo(string.capwords(topic)), []) or _safe(lambda: _tw_cargo(title), [])
               or _safe(lambda: _tw_recipes(title), []))
    for r in recipes:  # the wiki's HTML escapes apostrophes: "Night&#39;s Edge"
        r["result"], r["station"] = H.unescape(r["result"]), H.unescape(r["station"])
        r["ingredients"] = [[H.unescape(n), a] for n, a in r["ingredients"]]
    sentences = re.split(r"(?<=[.!?])\s+", intro)
    if CRAFT_Q.search(question.lower()) and recipes:
        stations = list(dict.fromkeys(s for r in recipes for s in r["station"].split(" or ") if s))[:2]
        where = (" or ".join(stations) or "a crafting station")
        where = ("an " if where[:1].lower() in "aeiou" else "a ") + where if stations else where
        if len({_words(r["result"]) for r in recipes}) == 1:  # one item, several versions (Night's Edge): give one, mention the rest
            answer = f"Craft {recipes[0]['result']} at {where} with {_tw_names(recipes[0]['ingredients'])}."
            if len(recipes) > 1:
                answer += f" There {'is 1 other version' if len(recipes) == 2 else f'are {len(recipes) - 1} other versions'} with swapped parts on the wiki."
        else:  # a set (Molten armor): one sentence, piece by piece
            answer = f"Craft it at {where}: " + ", ".join(f"the {r['result']} takes {_tw_names(r['ingredients'])}" for r in recipes[:4]) + "."
    elif CRAFT_Q.search(question.lower()) and not recipes and intro:  # not craftable (Hellforge): say how you get it instead
        answer = f"You can't craft {title}. " + sentences[0]
    else:
        answer = " ".join(sentences[:2]) or f"See the wiki page for {title}."
        # "how do i summon / find / get X": the intro often skips that, so pull the sentence from the article that says it
        # strongest wording first: the wiki says "can be summoned by using a Suspicious Looking Eye", "summoned by talking to the Old Man"
        want = next((stems for k, stems in (("summon|spawn", [r"summon\w*( \w+ly)? (by|with|using)|by using|use (a|an|the) ", r"summon"]),
                                              ("find|where|locate", [r"(can be|is|are) found|located", r"found|find|spawn"]),
                                              ("get|obtain|farm|drop", [r"(dropped|sold|found|obtained|purchased) (by|from|in|at)", r"drop|obtain|sold|purchas"]))
                     if re.search(r"\b(" + k + r")\b", question.lower())), None)
        in_intro = next((s for s in sentences if want and re.search(want[0], s, re.I)), None) if want else None
        if in_intro:  # the intro already says it ("can be found in Chests", "summoned manually with the Suspicious Looking Eye")
            answer = sentences[0] + ("" if in_intro == sentences[0] else " " + in_intro)
            want = None
        if want:
            text = _safe(lambda: _tw_fulltext(title), "")
            # best: the matching wiki section ("== Summoning ==", "== Obtaining ==") answers it in its opening line
            sec_names = {"summon|spawn": ("summoning", "spawning", "spawn"), "find|where|locate": ("location", "locations", "spawn", "obtaining", "generation"),
                         "get|obtain|farm|drop": ("obtaining", "obtain", "drops", "sold by", "crafting")}
            names = next(v for k, v in sec_names.items() if re.search(r"\b(" + k + r")\b", question.lower()))
            parts = re.split(r"==+\s*([^=]+?)\s*==+", text)  # [intro, heading, body, heading, body, ...]
            # "Summoning and spawning" counts as summoning; an empty heading falls through to its first sub-section
            body = next((" ".join(parts[i + 1:i + 4:2]) for n in names for i in range(1, len(parts) - 1, 2) if parts[i].strip().lower().startswith(n)), "")
            body_s = [s for s in re.split(r"(?<=[.!?])\s+", body.strip()) if len(s) > 20]
            full = [s for s in re.split(r"(?<=[.!?])\s+", text) if "==" not in s]
            hit = " ".join(body_s[:1]) or next((s for pat in want for s in full if re.search(pat, s, re.I) and 25 < len(s) < 300 and s not in sentences[:2]), None)
            if hit:
                answer = (sentences[0] + " " if sentences and sentences[0] and sentences[0] not in hit else "") + hit
    answer = re.sub(r"\s*\([^)]*\)", "", answer).replace(" ,", ",")  # "(Desktop, Console and Mobile versions)" doesn't belong in a quick answer
    if not CRAFT_Q.search(question.lower()) or not recipes:  # quick means quick: at most 2 whole sentences
        answer = " ".join(re.split(r"(?<=[.!?])\s+", answer)[:2])
    if AI_KEY:  # Claude Haiku rewrites it as one or two natural spoken sentences, using only the wiki text
        facts = intro[:1500] + "\nRecipes: " + "; ".join(f"{r['result']} x{r['amount']}: " + ", ".join(f"{n} {i}" for i, n in r["ingredients"]) + f" at {r['station']}" for r in recipes[:6])
        answer = _safe(lambda: _haiku_text("Answer the Terraria question in 1 or 2 short spoken sentences, like a friend who knows the game. "
                                           "Give exactly what to do and the materials needed. Only use the wiki facts given. No lists, no markdown.",
                                           f"Question: {question}\nWiki page: {title}\n{facts}"), "") or answer
    return {"topic": topic, "title": title, "url": TWIKI + "/wiki/" + title.replace(" ", "_"), "answer": answer, "intro": intro[:1200],
            "recipes": recipes[:12], "results": titles}


@app.get("/api/terraria")
def terraria_wiki():
    q = str(request.args.get("q", "")).strip()[:200]
    if not q:
        return jsonify(error="Ask something"), 400
    try:
        return jsonify(_cached("tw:" + q.lower(), lambda: _tw_lookup(q), ttl=6 * 3600))
    except requests.RequestException:
        return jsonify(error="The Terraria wiki didn't answer. Check the internet connection."), 502


@app.get("/api/media/news")
def media_news():
    return jsonify(_cached("news", _news_debrief, empty=_news_empty))


@app.get("/api/media/nfl")
def media_nfl():
    return jsonify(_cached("nfl", _nfl, empty=_nfl_empty))


@app.post("/api/ask")
def api_ask():
    d = request.get_json(silent=True, force=True) or {}
    q = str(d.get("q", "")).strip()
    if not q:
        return jsonify(error="Ask me something."), 400
    hist, ctx = d.get("history") or [], d.get("ctx") or {}
    if d.get("mode") == "chat":  # small talk: personality, local AI only, never while a game runs (keeps the GPU free)
        model = ollama_model()
        if not model or running_game():
            return jsonify(error="no_ai"), 409
        try:
            return jsonify(answer=chat_local(model, q, hist, ctx), via="local")
        except Exception:
            return jsonify(error="no_ai"), 409
    key = (q.lower(), bool(AI_KEY), ollama_model() if not AI_KEY else "")
    hit = _ans_cache.get(key)
    if hit and time.time() - hit[0] < (90 if re.search(r"news|stock|price|market|today|latest|weather", q.lower()) else 600) and not hist:
        return jsonify(hit[1])
    try:
        if AI_KEY:
            out = {"answer": ask_llm(q, hist, ctx), "via": "claude"}
        else:
            src = gather(q)
            model = ollama_model()
            if not model and OLLAMA_AUTOSTART and time.time() - _ol_start["t"] >= 120:
                threading.Thread(target=ensure_ollama, daemon=True).start()  # ready for the next question
            if model and running_game() and AI_GAME_MODE != "cpu":
                model = None  # gaming: do not run the local AI at all
            if model:
                try:
                    out = {"answer": ask_local(model, q, hist, ctx, src), "via": "local"}
                except Exception:
                    out = {"answer": compose(q, src), "via": "sources"}
            else:
                out = {"answer": compose(q, src), "via": "sources"}
        _ans_cache[key] = (time.time(), out)
        if len(_ans_cache) > 80:
            _ans_cache.pop(next(iter(_ans_cache)))
        return jsonify(out)
    except ValueError as e:
        return jsonify(error=str(e)), 502
    except requests.RequestException as e:
        return jsonify(error="Could not reach the internet (" + why(e) + ")."), 502


# ---------- "Hey Pulse": offline wake word and command listener ----------
# Runs in the background of PC Pulse itself, so it never needs the window open or focused (nothing is tabbed out of a game).
# Audio is processed on this PC by Vosk and is never saved or sent anywhere. Only the recognised text goes to the dashboard page.
import queue
import zipfile

VOICE = {"on": bool(CFG.get("voice_wake", False)), "name": CFG.get("voice_name", "pulse"), "state": "off", "msg": ""}
VOSK_MODEL = "vosk-model-small-en-us-0.15"
VOSK_URL = "https://alphacephei.com/vosk/models/" + VOSK_MODEL + ".zip"
_voice = {"thread": None, "stop": None}
_subs, _subs_lock = [], threading.Lock()


def voice_publish(ev):
    with _subs_lock:
        subs = list(_subs)
    for q in subs:
        try:
            q.put_nowait(ev)
        except queue.Full:
            pass


def voice_state(state, msg=""):
    VOICE["state"], VOICE["msg"] = state, msg
    voice_publish({"type": "state", "state": state, "msg": msg})


# The small model often hears "pulse" as these. Real mic test: "hey polls", "hey pulls", "a pulse", "i polls".
SOUNDS_LIKE = {"pulse": ["pulls", "polls"],
               # "pulsebob" isn't a dictionary word, so the speech model listens for the two words it knows
               "pulsebob": ["pulse bob", "pulls bob", "polls bob", "pulse bop", "pulse bobby"],
               "bobby": ["bobbie"]}  # both are words the speech model knows
# Near-sounding words the listener may hear instead. Without them it only knew the wake phrases, so "buddy",
# "body", "hobby" or a loud noise got squeezed into "hey bobby" / "i bobby" and she beeped (2026-12-03).
# Tested with recorded speech: every real "hey/hi/okay bobby" still wakes, none of these do.
WAKE_DECOYS = {"bobby": ["buddy", "buddies", "body", "baby", "hobby", "lobby", "bob", "bud", "yo", "hello"]}
HUSH_WORDS = {"stop", "stop stop", "quiet", "shush", "be quiet", "silence", "shut up", "pause", "pause pause",
              "shut the hell up", "shut the heck up", "shut the fuck up", "shut your mouth",
              "never mind", "nevermind", "enough", "stop talking", "stop it", "stop now", "thats enough", "okay stop", "ok stop", "cancel"}


def wake_phrases(name):
    n = re.sub(r"[^a-z]", "", str(name).lower()) or "pulse"
    alts = SOUNDS_LIKE.get(n, [])
    # a joined name ("pulsebob") is unknown to the speech model and would break its word list: use the spaced forms only
    names = alts if any(" " in a for a in alts) else [n] + alts
    # "hi" is often heard as "i". No "a pulse": it matched ordinary speech and gave false beeps.
    return [f"{w} {x}" for x in names for w in ("hey", "hi", "okay", "i")]


def wake_log(text, kind):
    """One line per wake in voice.log (kept small) so false beeps can be traced to what was heard."""
    try:
        p = ROOT / "voice.log"
        if p.exists() and p.stat().st_size > 200_000:
            p.write_text(p.read_text(encoding="utf-8")[-100_000:], encoding="utf-8")
        with p.open("a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {kind}: {text}\n")
    except OSError:
        pass


def match_wake(text, phrases):
    t = " " + re.sub(r"[^a-z ]", " ", text.lower()) + " "
    t = re.sub(r"\s+", " ", t)
    return any(" " + p + " " in t for p in phrases)


def wake_words(name):
    """Single words that must show up when the last few seconds are re-heard with the full vocabulary."""
    n = re.sub(r"[^a-z]", "", str(name).lower()) or "pulse"
    return {w for p in [n] + SOUNDS_LIKE.get(n, []) for w in p.split()}


def confirm_wake(make_rec, chunks, name):
    """Second opinion on a wake. The wake listener can only pick from a tiny word list, so shouting or "buddy" got
    forced into "i bobby" (most false beeps in voice.log, 2026-12-05). A listener that knows every word re-hears the
    last ~2.5 s; only if it also hears the name does she wake. Returns (ok, what it heard)."""
    rec = make_rec()
    for d in chunks:
        rec.AcceptWaveform(d)
    heard = json.loads(rec.FinalResult()).get("text", "")
    return bool(wake_words(name) & set(heard.split())), heard


def strip_wake(text, phrases):
    """Drop wake phrases said again inside a command: 'hey polls what time is it' -> 'what time is it'."""
    t = re.sub(r"[^a-z' ]", " ", text.lower())
    t = re.sub(r"\b(?:" + "|".join(re.escape(p) for p in phrases) + r")\b", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def is_hush(text):
    return re.sub(r"[^a-z ]", "", text.lower()).strip() in HUSH_WORDS


# This mic's quiet-room peak is 1-9 (of 32767); speech is hundreds to thousands. 120 sits safely between.
GATE_LEVEL = int(CFG.get("voice_gate", 120))
CMD_GRACE = float(CFG.get("voice_pause", 0.8))  # extra quiet (s) after a sentence before the command counts as done


def audio_peak(data):
    import array
    a = array.array("h", data)
    return max(max(a), -min(a)) if a else 0


def vosk_ready():
    try:
        import vosk  # noqa: F401
        import sounddevice  # noqa: F401
        return True
    except Exception:
        return False


def install_voice_deps():
    kw = {"creationflags": 0x08000000} if on_windows() else {}
    r = subprocess.run([sys.executable, "-m", "pip", "install", "-q", "vosk", "sounddevice"], capture_output=True, text=True, timeout=900, **kw)
    return r.returncode == 0


def ensure_vosk_model():
    dest = ROOT / "models" / VOSK_MODEL
    if (dest / "am").exists():
        return dest
    dest.parent.mkdir(exist_ok=True)
    tmp = dest.parent / (VOSK_MODEL + ".zip.part")
    with requests.get(VOSK_URL, stream=True, timeout=30) as r:
        r.raise_for_status()
        total, got, last = int(r.headers.get("content-length", 0)), 0, -10
        with open(tmp, "wb") as f:
            for chunk in r.iter_content(1 << 16):
                f.write(chunk)
                got += len(chunk)
                pct = int(got * 100 / total) if total else 0
                if pct >= last + 5:
                    last = pct
                    voice_state("downloading", f"Downloading the offline speech model (about 40 MB)… {pct}%")
    with zipfile.ZipFile(tmp) as z:
        for n in z.namelist():  # refuse anything that would unpack outside the models folder
            if n.startswith(("/", "\\")) or ".." in Path(n).parts:
                raise ValueError("The speech model download looked wrong.")
        z.extractall(dest.parent)
    tmp.unlink(missing_ok=True)
    return dest


BEEP_VOL = float(CFG.get("beep_volume", 0.25))  # 0..1; winsound.Beep was full volume and hurt


def soft_tone(freq, ms, vol):
    """A short sine chime as WAV bytes, faded in and out so it does not click."""
    import io, math, struct, wave
    rate, n = 22050, int(22050 * ms / 1000)
    fade = max(1, int(rate * .012))
    frames = b"".join(struct.pack("<h", int(32767 * vol * min(1, i / fade, (n - i) / fade) * math.sin(2 * math.pi * freq * i / rate))) for i in range(n))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(rate); w.writeframes(frames)
    return buf.getvalue()


def beep(freq, ms):
    def go():
        try:
            import winsound
            winsound.PlaySound(soft_tone(freq, max(ms, 120), BEEP_VOL), winsound.SND_MEMORY)
        except Exception:
            pass
    threading.Thread(target=go, daemon=True).start()


def open_mic(q, stop):
    import sounddevice as sd

    def cb(indata, frames, t, status):
        try:
            q.put_nowait(bytes(indata))
        except queue.Full:
            pass  # drop audio rather than fall behind
    st = sd.RawInputStream(samplerate=16000, blocksize=4000, dtype="int16", channels=1, callback=cb)
    st.start()
    return st


def voice_loop(stop, open_source=None):
    src = None
    try:
        if not vosk_ready():
            voice_state("installing", "Installing the voice listener (one time, about a minute)…")
            if not install_voice_deps() or not vosk_ready():
                voice_state("error", "I could not install the voice listener. It needs internet and 64-bit Python.")
                return
        voice_state("downloading", "Preparing the offline speech model…")
        path = ensure_vosk_model()
        if stop.is_set():
            return
        import vosk
        vosk.SetLogLevel(-1)
        model = vosk.Model(str(path))
        phrases = wake_phrases(VOICE["name"])
        new_wake = lambda: vosk.KaldiRecognizer(model, 16000, json.dumps(phrases + WAKE_DECOYS.get(re.sub(r"[^a-z]", "", VOICE["name"].lower()), []) + ["[unk]"]))
        wake, cmd, mode = new_wake(), None, "wake"
        q = queue.Queue(maxsize=60)
        try:
            src = (open_source or open_mic)(q, stop)
        except Exception:
            voice_state("error", "I could not open the microphone. In Windows Settings > Privacy > Microphone, allow desktop apps to use it.")
            return
        voice_state("listening")
        cooldown, t_cmd, heard = 0.0, 0.0, False
        last_part, t_part, prev_hit = "", 0.0, False
        loud_until, gate_open, preroll = 0.0, False, collections.deque(maxlen=2)
        said, t_said = "", 0.0  # the command so far, kept through short pauses ("play my liked songs ... shuffled")
        recent = collections.deque(maxlen=10)  # last ~2.5 s of audio, re-heard by confirm_wake before she beeps

        def finish(text):
            nonlocal mode, wake, cooldown, cmd, t_cmd, heard, last_part, said
            said = ""
            wake_log(text or "(nothing)", "command")
            text = strip_wake(text, phrases) if text else ""
            if not text and heard:
                # they only said the wake word again: beep again and keep listening for the command
                cmd, t_cmd, heard, last_part = vosk.KaldiRecognizer(model, 16000), time.time(), False, ""
                beep(1175, 90)
                voice_publish({"type": "wake"})
                return
            if text and is_hush(text):
                voice_publish({"type": "hush", "text": text})  # the page pauses the music too if she wasn't talking
            elif text and is_clip(text):
                threading.Thread(target=clip_now, daemon=True).start()  # handled here so it works with the window minimized
            else:
                voice_publish({"type": "command", "text": text} if text else {"type": "timeout"})
            mode, wake, cooldown = "wake", new_wake(), time.time() + 0.4
            voice_state("listening")

        while not stop.is_set():
            try:
                data = q.get(timeout=.5)
            except queue.Empty:
                continue
            now = time.time()
            if mode == "wake" and _voice.get("follow"):
                # she just asked "Anything else?": listen for one more command without the wake word
                fresh, _voice["follow"] = now - _voice["follow"] < 3, 0
                if fresh:
                    while True:  # throw away audio queued while she was talking, so she doesn't hear herself
                        try:
                            q.get_nowait()
                        except queue.Empty:
                            break
                    wake_log("(follow-up)", "wake")
                    wake, cmd, mode, t_cmd, heard, last_part, prev_hit = new_wake(), vosk.KaldiRecognizer(model, 16000), "cmd", now, False, "", False
                    beep(988, 70)
                    voice_publish({"type": "wake", "follow": True})
                    voice_state("capturing")
                    continue
            if mode == "wake":
                if now < cooldown:
                    continue
                recent.append(data)
                # silence skip: speech recognition is the costliest thing PC Pulse does (~4% of a core nonstop),
                # so only run it while there is sound. Keeps 0.5 s before the sound so "hey" isn't clipped.
                pk = audio_peak(data)
                if pk >= GATE_LEVEL:
                    loud_until = now + 1.5
                if now > loud_until:
                    if gate_open:  # just went quiet: a little silence lets the recognizer finish and reset
                        gate_open = False
                        wake.AcceptWaveform(bytes(len(data)))
                        wake = new_wake()
                    preroll.append(data)
                    continue
                if not gate_open:
                    gate_open = True
                    for d in preroll:
                        wake.AcceptWaveform(d)
                    preroll.clear()
                final = wake.AcceptWaveform(data)
                text = json.loads(wake.Result()).get("text", "") if final else json.loads(wake.PartialResult()).get("partial", "")
                hit = match_wake(text, phrases)
                # a half-heard guess must hold for two chunks in a row (or be a finished result): one noisy chunk gave false beeps
                fire, prev_hit = hit and (final or prev_hit), hit and not final
                if fire:
                    ok, check = confirm_wake(lambda: vosk.KaldiRecognizer(model, 16000), recent, VOICE["name"])
                    if not ok:
                        wake_log(f"{text} (re-heard as: {check or 'nothing'})", "no wake")
                        wake, prev_hit = new_wake(), False
                        recent.clear()
                        continue
                    recent.clear()
                    wake_log(text, "wake")
                    wake, cmd, mode, t_cmd, heard, last_part, prev_hit = new_wake(), vosk.KaldiRecognizer(model, 16000), "cmd", now, False, "", False
                    beep(1175, 90)
                    voice_publish({"type": "wake"})
                    voice_state("capturing")
            else:
                if cmd.AcceptWaveform(data):
                    # the recognizer calls a sentence done after only ~0.5 s of quiet, which cut "but shuffled" off
                    # "play my liked songs ... but shuffled" (2026-12-01). Keep it and wait a moment for more words.
                    got = json.loads(cmd.Result()).get("text", "").strip()
                    if not got:
                        if not said:
                            finish("")
                        continue
                    said, t_said = (said + " " + got).strip(), now
                    bare = strip_wake(said, phrases)
                    if is_hush(bare) or is_clip(bare):
                        finish(said)  # stop / clip act at once
                else:
                    part = json.loads(cmd.PartialResult()).get("partial", "")
                    if part:
                        heard = True
                    if part != last_part:
                        last_part, t_part = part, now
                    if part and is_hush(part) and now - t_part > 0.5:
                        finish(part)  # "stop" acts at once, no waiting for the end of the sentence
                        continue
                    if said:
                        if part:
                            t_said = now  # still talking
                        elif now - t_said > CMD_GRACE:
                            finish(said)
                            continue
                    if (not heard and now - t_cmd > 6) or now - t_cmd > 12:
                        finish((said + " " + json.loads(cmd.FinalResult()).get("text", "")).strip())
    except Exception as e:
        log_error("voice listener", e)
        voice_state("error", "The voice listener stopped: " + (str(e) or e.__class__.__name__)[:140])
    finally:
        if src is not None:
            try:
                src.stop()
                src.close()
            except Exception:
                pass


def voice_apply(restart=False):
    t, ev = _voice["thread"], _voice["stop"]
    if t and t.is_alive() and (restart or not VOICE["on"]):
        ev.set()
        t.join(timeout=3)
        t = None
    if VOICE["on"] and not (t and t.is_alive()):
        ev = threading.Event()
        t = threading.Thread(target=voice_loop, args=(ev,), daemon=True)
        _voice.update(thread=t, stop=ev)
        t.start()
    elif not VOICE["on"]:
        voice_state("off")


@app.before_request
def only_from_our_own_pages():
    """A website open in another tab must not be able to change settings by posting to this local server."""
    if request.method == "POST":
        o = request.headers.get("Origin")
        if o and not re.fullmatch(r"http://(127\.0\.0\.1|localhost):5055", o):
            return jsonify(error="Blocked."), 403


@app.get("/api/voice")
def voice_get():
    return jsonify(on=VOICE["on"], state=VOICE["state"], msg=VOICE["msg"], name=VOICE["name"])


@app.post("/api/voice")
def voice_set():
    d = request.get_json(silent=True, force=True) or {}
    restart = False
    cfg = json.loads(CFGFILE.read_text()) if CFGFILE.exists() else {}
    if isinstance(d.get("name"), str) and d["name"].strip():
        new = re.sub(r"[^a-z]", "", d["name"].lower()) or "pulse"
        restart = new != VOICE["name"]
        VOICE["name"] = cfg["voice_name"] = new
    if "on" in d:
        VOICE["on"] = cfg["voice_wake"] = bool(d["on"])
    CFGFILE.write_text(json.dumps(cfg, indent=2))
    voice_apply(restart=restart and VOICE["on"])
    return voice_get()


@app.post("/api/voice/followup")
def voice_followup():
    """The page finished saying "Anything else?": the listener takes one command without "Hey Bobby" (6 s to start talking).
    Off with "voice_followup": false in config.json."""
    if VOICE["on"] and CFG.get("voice_followup", True) and VOICE["state"] == "listening":
        _voice["follow"] = time.time()
    return jsonify(ok=True)


@app.get("/api/voice/stream")
def voice_stream():
    def gen():
        q = queue.Queue(maxsize=100)
        with _subs_lock:
            _subs.append(q)
        try:
            yield "retry: 2000\n\n"
            yield "data: " + json.dumps({"type": "state", "state": VOICE["state"], "msg": VOICE["msg"]}) + "\n\n"
            while True:
                try:
                    yield "data: " + json.dumps(q.get(timeout=15)) + "\n\n"
                except queue.Empty:
                    yield ": keepalive\n\n"
        finally:
            with _subs_lock:
                if q in _subs:
                    _subs.remove(q)
    return Response(gen(), mimetype="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.post("/api/gamemode")
def set_gamemode():
    global FORCE_GAME
    FORCE_GAME = bool((request.get_json(silent=True, force=True) or {}).get("on"))
    _game["seen"] = False
    if FORCE_GAME:
        ollama_unload_gpu()
    return jsonify(forced=FORCE_GAME)


@app.get("/api/settings")
def get_settings():
    return jsonify(alerts=ALERT_CFG, autostart=autostart_enabled(), autoclean=schedule_info(), show_at_boot=SHOW_BOOT,
                   steam={"set": bool(STEAM_KEY and STEAM_ID), "id": STEAM_ID}, ai={"set": bool(AI_KEY), "model": AI_MODEL, "local": ollama_model(), "models": _ol.get("names", []), "pref": CFG.get("ollama_model", ""), "game_mode": AI_GAME_MODE, "autostart": OLLAMA_AUTOSTART, "installed": bool(ollama_exe())}, forced=FORCE_GAME)


@app.post("/api/settings")
def set_settings():
    global STEAM_KEY, STEAM_ID, SHOW_BOOT, AI_KEY, AI_MODEL, AI_GAME_MODE, OLLAMA_AUTOSTART
    d = request.get_json(silent=True, force=True) or {}
    for k in ("cpu_temp", "gpu_temp"):
        v = (d.get("alerts") or {}).get(k)
        if isinstance(v, (int, float)) and 50 <= v <= 110:
            ALERT_CFG[k] = v
    cfg = json.loads(CFGFILE.read_text()) if CFGFILE.exists() else {}
    st = d.get("steam")
    if isinstance(st, dict):
        key, sid = str(st.get("key", "")).strip(), str(st.get("id", "")).strip()
        if sid and not re.fullmatch(r"\d{17}", sid):
            return jsonify(error="The SteamID64 is 17 digits, like 76561198012345678."), 400
        if key and not re.fullmatch(r"[0-9A-Fa-f]{32}", key):
            return jsonify(error="The Steam API key is 32 letters and numbers. Check it was copied in full."), 400
        STEAM_KEY, STEAM_ID = key or STEAM_KEY, sid or STEAM_ID
        cfg["steam_api_key"], cfg["steam_id64"] = STEAM_KEY, STEAM_ID
    ai = d.get("ai")
    if isinstance(ai, dict):
        key = str(ai.get("key", "")).strip()
        if ai.get("clear"):
            AI_KEY = ""
        elif key:
            if not re.fullmatch(r"sk-ant-[A-Za-z0-9_\-]{20,}", key):
                return jsonify(error="That does not look like an Anthropic API key. It starts with sk-ant-."), 400
            AI_KEY = key
        cfg["anthropic_api_key"] = AI_KEY
        if "ollama_autostart" in ai:
            OLLAMA_AUTOSTART = CFG["ollama_autostart"] = cfg["ollama_autostart"] = bool(ai["ollama_autostart"])
            if OLLAMA_AUTOSTART:
                threading.Thread(target=ensure_ollama, daemon=True).start()
        if ai.get("game_mode") in ("off", "cpu"):
            AI_GAME_MODE = CFG["ai_game_mode"] = cfg["ai_game_mode"] = ai["game_mode"]
        if "local_model" in ai:
            lm = str(ai.get("local_model") or "").strip()
            if lm and not re.fullmatch(r"[\w.:/\-]{1,80}", lm):
                return jsonify(error="That model name is not valid."), 400
            CFG["ollama_model"] = cfg["ollama_model"] = lm
            _ol["t"] = 0
            _ans_cache.clear()
    if "autoclean" in d:
        SCHED["enabled"] = bool(d["autoclean"])
    if "show_at_boot" in d:
        SHOW_BOOT = bool(d["show_at_boot"])
        cfg["show_at_boot"] = SHOW_BOOT
    cfg["alerts"], cfg["autoclean"] = ALERT_CFG, SCHED
    CFGFILE.write_text(json.dumps(cfg, indent=2))
    if "autostart" in d:
        try:
            set_autostart(bool(d["autostart"]))
        except Exception as e:
            return jsonify(error=str(e)), 400
    return get_settings()


@app.get("/api/clean/scan")
def clean_scan():
    return jsonify(cleaner_scan())


@app.post("/api/clean")
def clean_run():
    return jsonify(cleaner_run((request.get_json(silent=True, force=True) or {}).get("keys", [])))


@app.get("/")
def index():
    return send_from_directory(app.static_folder, "index.html")


@app.get("/api/stats")
def api_stats():
    return jsonify({**stats(), "limits": {"cpu": ALERT_CFG["cpu_temp"], "gpu": ALERT_CFG["gpu_temp"]}})


@app.get("/api/report")
def api_report():
    return jsonify(report())


@app.get("/api/usage")
def api_usage():
    day = request.args.get("day") or dt.date.today().isoformat()
    try:
        dt.date.fromisoformat(day)
    except ValueError:
        return jsonify(error="Bad date."), 400
    return jsonify(usage_day(day))


@app.get("/api/hogs")
def api_hogs():
    return jsonify(hogs())


@app.get("/api/status")
def api_status():
    return jsonify(steam=bool(STEAM_KEY and STEAM_ID), lhm=bool(lhm_sensors()))


@app.post("/api/steam/sync")
def sync():
    try:
        return jsonify(games=steam_snapshot())
    except ValueError as e:
        return jsonify(error=str(e)), 400
    except requests.RequestException:
        return jsonify(error="Could not reach Steam. Check your internet connection."), 502
    except Exception as e:
        return jsonify(error=f"Sync failed ({e.__class__.__name__})."), 500


# ---------- desktop window, icon and shortcut ----------
def make_icon(size=256):
    from PIL import Image, ImageDraw
    im = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d, k = ImageDraw.Draw(im), size / 64
    w = lambda n: max(1, int(n * k))
    cyan = (70, 230, 255, 255)
    d.ellipse([2 * k, 2 * k, 62 * k, 62 * k], fill=(3, 12, 22, 255), outline=cyan, width=w(3))
    d.ellipse([12 * k, 12 * k, 52 * k, 52 * k], outline=(70, 230, 255, 190), width=w(2))
    tri = [(32 * k, 19 * k), (44 * k, 41 * k), (20 * k, 41 * k)]
    d.line(tri + [tri[0]], fill=cyan, width=w(2.5), joint="curve")
    d.ellipse([27 * k, 29 * k, 37 * k, 39 * k], fill=(190, 250, 255, 255))
    return im


_fav = {"b": None}


@app.get("/favicon.ico")
def favicon():
    try:
        if _fav["b"] is None:
            buf = io.BytesIO()
            make_icon(64).save(buf, format="ICO", sizes=[(16, 16), (32, 32), (64, 64)])
            _fav["b"] = buf.getvalue()
        return Response(_fav["b"], mimetype="image/x-icon")
    except Exception:
        return "", 404


def port_in_use():
    with socket.socket() as sk:
        sk.settimeout(0.5)
        return sk.connect_ex(("127.0.0.1", 5055)) == 0


def wait_for_server(timeout=10):
    end = time.time() + timeout
    while time.time() < end and not port_in_use():
        time.sleep(0.2)


def open_window():
    """Open the dashboard in its own window with no tabs or address bar (Edge or Chrome app mode)."""
    if os.name == "nt":
        pf, pf86, la = (os.environ.get(v, "") for v in ("ProgramFiles", "ProgramFiles(x86)", "LocalAppData"))
        edge, chrome = r"Microsoft\Edge\Application\msedge.exe", r"Google\Chrome\Application\chrome.exe"
        for base, rest in ((pf86, edge), (pf, edge), (la, edge), (pf, chrome), (pf86, chrome), (la, chrome)):
            exe = os.path.join(base, rest) if base else ""
            if exe and os.path.exists(exe):
                try:
                    subprocess.Popen([exe, f"--app={URL}", f"--user-data-dir={WINDOW_PROFILE}", "--window-size=1500,950",
                                      "--no-first-run", "--no-default-browser-check", "--autoplay-policy=no-user-gesture-required"])
                    return
                except OSError:
                    pass
    webbrowser.open(URL)


def refresh_autostart():
    """Keep the startup entry pointing at this folder and honouring the 'open window at startup' choice."""
    if os.name == "nt" and autostart_enabled():
        try:
            set_autostart(True)
        except Exception:
            pass


def on_windows():
    return os.name == "nt"


@app.post("/api/shortcut")
def api_shortcut():
    if not on_windows():
        return jsonify(error="Desktop shortcuts are for Windows only."), 400
    try:
        make_icon(256).save(ICON, sizes=[(16, 16), (32, 32), (48, 48), (64, 64), (256, 256)])
        py = Path(sys.executable)
        exe = py.with_name("pythonw.exe") if py.with_name("pythonw.exe").exists() else py
        q = lambda x: str(x).replace("'", "''")
        ps = ("$d=[Environment]::GetFolderPath('Desktop'); "
              "$s=(New-Object -ComObject WScript.Shell).CreateShortcut($d+'\\PC Pulse.lnk'); "
              f"$s.TargetPath='{q(exe)}'; $s.Arguments=[char]34+'{q(ROOT / 'app.py')}'+[char]34; "
              f"$s.WorkingDirectory='{q(ROOT)}'; $s.IconLocation='{q(ICON)},0'; $s.Save()")
        r = ps_run(ps, 30)
        if r.returncode != 0:
            return jsonify(error="Windows would not create the shortcut."), 500
        return jsonify(ok=True)
    except Exception as e:
        return jsonify(error=f"Could not create the shortcut ({e.__class__.__name__})."), 500


# ---------- weather: several free services tried in turn ----------
WMO = {0: "Clear sky", 1: "Mostly clear", 2: "Partly cloudy", 3: "Overcast", 45: "Fog", 48: "Freezing fog", 51: "Light drizzle",
       53: "Drizzle", 55: "Heavy drizzle", 56: "Freezing drizzle", 57: "Freezing drizzle", 61: "Light rain", 63: "Rain", 65: "Heavy rain",
       66: "Freezing rain", 67: "Freezing rain", 71: "Light snow", 73: "Snow", 75: "Heavy snow", 77: "Snow grains", 80: "Rain showers",
       81: "Rain showers", 82: "Heavy rain showers", 85: "Snow showers", 86: "Snow showers", 95: "Thunderstorm",
       96: "Thunderstorm with hail", 99: "Thunderstorm with hail"}
_wx_cache = {}


def icon_key(text):
    t = (text or "").lower()
    if "thunder" in t:
        return "storm"
    if re.search(r"snow|sleet|flurr|ice|blizzard", t):
        return "snow"
    if re.search(r"rain|drizzle|shower", t):
        return "rain"
    if re.search(r"fog|mist|haze|smoke", t):
        return "fog"
    if re.search(r"partly|mostly sunny|mostly clear|few clouds|scattered", t):
        return "pcloudy"
    if re.search(r"clear|sunny|fair", t):
        return "clear"
    return "cloud"


def why(e):
    if isinstance(e, requests.exceptions.HTTPError) and e.response is not None:
        return f"HTTP {e.response.status_code}"
    if isinstance(e, requests.exceptions.Timeout):
        return "timed out"
    if isinstance(e, requests.exceptions.SSLError):
        return "certificate problem"
    if isinstance(e, requests.exceptions.ConnectionError):
        return "could not connect"
    return e.__class__.__name__


def wx_openmeteo(lat, lon, f):
    r = requests.get("https://api.open-meteo.com/v1/forecast", timeout=6, params={
        "latitude": lat, "longitude": lon, "temperature_unit": "fahrenheit" if f else "celsius", "timezone": "auto",
        "current": "temperature_2m,apparent_temperature,weather_code,is_day", "forecast_days": 1,
        "daily": "temperature_2m_max,temperature_2m_min,precipitation_probability_max,weather_code"})
    r.raise_for_status()
    j = r.json()
    c = j["current"]
    text = WMO.get(c["weather_code"], "Unknown")
    return {"temp": c["temperature_2m"], "feels": c["apparent_temperature"], "text": text, "icon": icon_key(text), "is_day": bool(c.get("is_day", 1)),
            **_today(j.get("daily") or {}, lambda d: (d["temperature_2m_max"][0], d["temperature_2m_min"][0],
                                                      d.get("precipitation_probability_max", [None])[0], WMO.get(d.get("weather_code", [None])[0])))}


def _today(d, pick):
    """Today's high / low / chance of rain / outlook for "what's the forecast". Missing pieces just stay out."""
    try:
        hi, lo, rain, outlook = pick(d)
        return {k: v for k, v in (("high", hi), ("low", lo), ("rain_pct", rain), ("outlook", outlook)) if v is not None}
    except (KeyError, IndexError, TypeError, ValueError):
        return {}


def wx_nws(lat, lon, f):
    h = {"User-Agent": "PCPulse/1.0 (personal dashboard)", "Accept": "application/geo+json"}
    p = requests.get(f"https://api.weather.gov/points/{lat:.4f},{lon:.4f}", headers=h, timeout=6)
    p.raise_for_status()
    r = requests.get(p.json()["properties"]["forecastHourly"], headers=h, timeout=6)
    r.raise_for_status()
    per = r.json()["properties"]["periods"][0]
    t = float(per["temperature"])
    if per.get("temperatureUnit", "F") == "F" and not f:
        t = (t - 32) * 5 / 9
    elif per.get("temperatureUnit") == "C" and f:
        t = t * 9 / 5 + 32
    text = per["shortForecast"]
    return {"temp": round(t, 1), "feels": None, "text": text, "icon": icon_key(text), "is_day": bool(per.get("isDaytime", True))}


def wx_wttr(lat, lon, f):
    r = requests.get(f"https://wttr.in/{lat:.3f},{lon:.3f}", params={"format": "j1"}, headers={"User-Agent": "curl/8.0"}, timeout=8)
    r.raise_for_status()
    c = r.json()["current_condition"][0]
    text = c["weatherDesc"][0]["value"]
    return {"temp": float(c["temp_F" if f else "temp_C"]), "feels": float(c["FeelsLikeF" if f else "FeelsLikeC"]),
            "text": text, "icon": icon_key(text), "is_day": True,
            **_today(r.json().get("weather") or [], lambda w: (float(w[0]["maxtempF" if f else "maxtempC"]), float(w[0]["mintempF" if f else "mintempC"]),
                                                               max(int(h.get("chanceofrain", 0)) for h in w[0].get("hourly", [{}])), None))}


@app.get("/api/weather")
def api_weather():
    try:
        lat, lon = float(request.args["lat"]), float(request.args["lon"])
        assert -90 <= lat <= 90 and -180 <= lon <= 180
    except (KeyError, ValueError, AssertionError):
        return jsonify(error="Missing or invalid location"), 400
    f = request.args.get("unit") == "f"
    key = (round(lat, 2), round(lon, 2), f)
    hit = _wx_cache.get(key)
    if hit and time.time() - hit[0] < 600:
        return jsonify(hit[1])
    errs = []
    for name, fn in (("Open-Meteo", wx_openmeteo), ("NWS", wx_nws), ("wttr.in", wx_wttr)):
        try:
            d = fn(lat, lon, f)
            d["source"] = name
            _wx_cache[key] = (time.time(), d)
            return jsonify(d)
        except Exception as e:
            errs.append(f"{name}: {why(e)}")
    if hit and time.time() - hit[0] < 10800:  # all services down: show the last reading, marked old
        return jsonify({**hit[1], "stale": True})
    return jsonify(error="; ".join(errs)), 502


@app.get("/api/geocode")
def api_geocode():
    name = (request.args.get("name") or "").strip()[:80]
    if not name:
        return jsonify(error="Type a city name"), 400
    try:
        res = requests.get("https://geocoding-api.open-meteo.com/v1/search", params={"name": name, "count": 1}, timeout=8).json().get("results") or []
    except (requests.RequestException, ValueError) as e:
        return jsonify(error=f"could not reach the city lookup service ({why(e)})"), 502
    if not res:
        return jsonify({})
    x = res[0]
    return jsonify(lat=x["latitude"], lon=x["longitude"], label=", ".join(p for p in (x.get("name"), x.get("admin1")) if p))


def _ipwho(j):
    if j.get("success") is False:
        raise ValueError
    return j["latitude"], j["longitude"], j.get("city"), j.get("region_code")


def _ipapi(j):
    return j["latitude"], j["longitude"], j.get("city"), j.get("region_code")


def _ipapi_com(j):
    if j.get("status") != "success":
        raise ValueError
    return j["lat"], j["lon"], j.get("city"), j.get("region")


@app.get("/api/iplocation")
def api_iplocation():
    """Rough location from the internet address, used only when the browser has no location to give."""
    errs = []
    for name, url, parse in (("ipwho.is", "https://ipwho.is/", _ipwho), ("ipapi.co", "https://ipapi.co/json/", _ipapi),
                             ("ip-api.com", "http://ip-api.com/json/", _ipapi_com)):
        try:
            r = requests.get(url, timeout=6, headers={"User-Agent": "PCPulse/1.0"})
            r.raise_for_status()
            lat, lon, city, region = parse(r.json())
            return jsonify(lat=lat, lon=lon, label="Near " + ", ".join(p for p in (city, region) if p))
        except Exception as e:
            errs.append(f"{name}: {why(e)}")
    return jsonify(error="could not work out a location (" + "; ".join(errs) + ")"), 502


# ---------- Spotify ----------
# Layer 1, no setup: play / pause / skip / now playing through Windows' media controls (talks to the open Spotify app).
# Layer 2, optional: the official Spotify Web API (your playlists, search, play a specific song). It needs a free
# Spotify developer "Client ID" and, for starting playback, Spotify Premium. Login uses PKCE, so no secret is stored.
import asyncio
import base64
import hashlib
import secrets
import urllib.parse


def media(action):
    """Control the Spotify app. action: play | pause | toggle | next | prev | now. Returns now-playing info."""
    from winrt.windows.media.control import GlobalSystemMediaTransportControlsSessionManager as M

    async def go():
        mgr = await M.request_async()
        s = next((x for x in mgr.get_sessions() if "spotify" in (x.source_app_user_model_id or "").lower()), None)
        if s is None:
            return None
        act = {"play": s.try_play_async, "pause": s.try_pause_async, "toggle": s.try_toggle_play_pause_async,
               "next": s.try_skip_next_async, "prev": s.try_skip_previous_async,
               "shuffle_on": lambda: s.try_change_shuffle_active_async(True),
               "shuffle_off": lambda: s.try_change_shuffle_active_async(False)}.get(action)
        if act:
            await act()
            await asyncio.sleep(.6)  # let Spotify switch track before reading the title
        info = await s.try_get_media_properties_async()
        key = f"{info.title}|{info.artist}"
        if key != _art["key"] and info.thumbnail is not None:  # album art: read once per song, then served from memory
            try:
                from winrt.windows.storage.streams import DataReader
                st = await info.thumbnail.open_read_async()
                rd = DataReader(st.get_input_stream_at(0))
                n = await rd.load_async(st.size)
                buf = bytearray(n)
                rd.read_bytes(buf)
                _art.update(key=key, data=bytes(buf), type=st.content_type or "image/png")
            except Exception:
                _art.update(key=key, data=None)
        tl = s.get_timeline_properties()
        return {"title": info.title, "artist": info.artist, "album": info.album_title,
                "playing": int(s.get_playback_info().playback_status) == 4,
                "pos": tl.position.total_seconds(), "dur": tl.end_time.total_seconds(), "at": time.time(),
                "art": "/api/music/art?k=" + urllib.parse.quote(key) if _art.get("data") and _art["key"] == key else None}
    return asyncio.run(go())


_art = {"key": None, "data": None, "type": "image/png"}


@app.get("/api/music/art")
def music_art():
    if not _art.get("data"):
        return jsonify(error="no art"), 404
    return Response(_art["data"], mimetype=_art["type"], headers={"Cache-Control": "max-age=3600"})


SP = {"verifier": None, "state": None}
SP_SCOPES = "user-read-playback-state user-modify-playback-state user-read-currently-playing playlist-read-private playlist-read-collaborative user-library-read"
SP_REDIRECT = "http://127.0.0.1:5055/spotify/callback"


def sp_save(**kv):
    cfg = json.loads(CFGFILE.read_text(encoding="utf-8-sig")) if CFGFILE.exists() else {}
    cfg.update(kv)
    CFG.update(kv)
    CFGFILE.write_text(json.dumps(cfg, indent=2), encoding="utf-8")


def sp_token():
    """A valid access token (refreshed when needed), or None if Spotify isn't connected."""
    if not CFG.get("spotify_refresh") or not CFG.get("spotify_client_id"):
        return None
    if CFG.get("spotify_token") and time.time() < CFG.get("spotify_expires", 0) - 60:
        return CFG["spotify_token"]
    r = requests.post("https://accounts.spotify.com/api/token", timeout=10, data={
        "grant_type": "refresh_token", "refresh_token": CFG["spotify_refresh"], "client_id": CFG["spotify_client_id"]})
    if not r.ok:
        return None
    j = r.json()
    sp_save(spotify_token=j["access_token"], spotify_expires=time.time() + j.get("expires_in", 3600),
            spotify_refresh=j.get("refresh_token", CFG["spotify_refresh"]))
    return j["access_token"]


def sp_api(method, path, **kw):
    tok = sp_token()
    if not tok:
        raise ValueError("Spotify isn't connected yet. Connect it under Settings, Music.")
    return requests.request(method, "https://api.spotify.com/v1" + path, headers={"Authorization": "Bearer " + tok}, timeout=10, **kw)


def sp_device():
    """This PC's Spotify app as a Spotify Connect device id (the app must be open)."""
    devs = sp_api("GET", "/me/player/devices").json().get("devices", [])
    pc = socket.gethostname().lower()
    best = [d for d in devs if d.get("type") == "Computer" and pc in (d.get("name") or "").lower()] or \
           [d for d in devs if d.get("type") == "Computer"] or devs
    return best[0]["id"] if best else None


# playlist names are often emoji: read the common ones as words so "play my sleep playlist" finds "😴"
EMOJI_WORDS = {"😴": "sleep", "💤": "sleep", "🔥": "fire", "🌴": "beach", "🏖": "beach", "🤠": "country", "🎸": "rock", "🥃": "whiskey",
               "🍺": "beer", "🏃": "run", "🏋": "gym", "💪": "gym workout", "🌙": "night", "❤": "love", "💔": "sad", "🎄": "christmas",
               "⚡": "electric", "🦍": "gorilla", "🏎": "race car", "🚗": "drive", "☀": "summer", "🎉": "party", "😎": "chill", "🧘": "chill"}


def _words(s):
    for e, w in EMOJI_WORDS.items():
        s = s.replace(e, f" {w} ")
    s = re.sub(r"\br\s*(?:&|and|n)\s*b", "rb", s.lower().replace("’", "'").replace("'", "").replace("-", " "))  # R&B / RnB; Counter-Strike = counter strike
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]", "", s)).strip()


def _close(a, b):
    a, b = _words(a), _words(b)
    if not a or not b:  # a name with no words left would otherwise match everything
        return 0
    return 3 if a == b else 2 if (a in b or b in a) else 1 if set(a.split()) & set(b.split()) else 0


def _find_track(query):
    """Pull several Spotify results and pick the one whose title AND artists best match what was said,
    instead of blindly taking result #1. "lay me down with sam smith and john legend" -> title + 2 artists."""
    query = re.sub(r"\s+(?:by|with|and|featuring|feat|ft)\s*$", "", query.strip())  # "...by sam smith and" (cut off)
    v = re.match(r"(?:this |the |that )?(.+?) version of (.+)$", query)  # "the sam smith and john legend version of lay me down"
    if v:
        query = f"{v.group(2)} by {v.group(1)}"
    m = re.match(r"(.+?) (?:by|with|featuring|feat|ft) (.+)$", query)
    title = m.group(1).strip() if m else query
    artists = [a.strip() for a in re.split(r" and | & | featuring | feat | ft | with |, ", m.group(2))] if m else []
    artists = [a for a in artists if a]
    searches = [f"{title} {' '.join(artists)}"] if m else [query]
    if artists:
        searches.insert(0, f'track:"{title}" artist:"{artists[0]}"')
    cands = []
    for q in searches:
        items = sp_api("GET", "/search", params={"q": q, "type": "track", "limit": 10}).json().get("tracks", {}).get("items", [])
        cands += [(rank, x) for rank, x in enumerate(items) if x]

    def score(c):
        rank, x = c
        # "Lay Me Down (feat. John Legend)" / "Lay Me Down - Single Version" -> compare titles as "Lay Me Down"
        bare = re.sub(r"\s*[(\[].*?[)\]]|\s+-\s+.*$", "", x["name"]).strip() or x["name"]
        on = x.get("artists", [])
        words = set(_words(" ".join(a["name"] for a in on) + " " + x["name"]).split())  # a featured artist may only be in the title
        hits = sum(1 for a in artists if _words(a) and set(_words(a).split()) <= words)
        extra = max(0, len(on) - len(artists)) if artists else 0  # asked for Sam Smith alone -> prefer the solo version
        by_parts = _close(title, bare) * 10 + hits * 6 - extra
        whole = _close(query, bare) * 10 + (10 if _close(query, bare) == 3 else 0)  # a real title with "by" in it: "stand by me"
        comp = 2 if (x.get("album") or {}).get("album_type") == "compilation" else 0  # prefer the real album over "Songs For Crying" mixes
        return max(by_parts, whole) + (x.get("popularity") or 0) / 50 - rank * 0.3 - comp

    return max(cands, key=score)[1] if cands else None


def _sounds(s):
    """Consonant skeleton: what survives when speech-to-text mangles the vowels ("idiom" ~ "edm", "old these" ~ "oldies").
    'th' sounds like 'd' and doubled letters are one sound, so "all these" -> "alldese" -> "lds", same as "oldies"."""
    s = s.replace("th", "d").replace("ph", "f").replace("ck", "k")
    s = re.sub(r"(.)\1+", r"\1", re.sub(r"[ ]", "", s))
    return re.sub(r"[aeiouy]", "", s)


def _playlist_score(query, name):
    """0..1, how well a spoken playlist name matches a real one. Tries the name with and without its emoji words."""
    from difflib import SequenceMatcher as SM
    q, best = _words(query), 0.0
    for n in {_words(name), _words(re.sub(r"[^\w\s'&-]", " ", name))} - {""}:
        best = max(best, _close(q, n) / 3, SM(None, q.replace(" ", ""), n.replace(" ", "")).ratio())
        a, b = _sounds(q), _sounds(n)
        if len(a) >= 2 and len(b) >= 2:
            best = max(best, SM(None, a, b).ratio() * .95)
    return best


def _my_playlists():
    """Your saved playlists, cached 10 minutes (one Spotify call instead of one per command)."""
    def fetch():
        items, url = [], "/me/playlists?limit=50"
        while url and len(items) < 300:
            j = sp_api("GET", url).json()
            items += [x for x in j.get("items", []) if x]
            url = (j.get("next") or "").replace("https://api.spotify.com/v1", "") or None
        return items
    return _cached("myplaylists", fetch, ttl=600)


GENERIC_PLAYLIST = {"", "a", "my", "any", "some", "one", "random", "a random", "any of my", "the", "one of my"}


def sp_play(kind, query, shuffle=None):
    """kind: playlist | song | artist | album | liked. Finds it in your account / Spotify and plays it on this PC.
    shuffle: True = shuffled from a random track, False = in order from the top, None = leave Spotify's setting."""
    total = 0
    if kind == "song" and not re.search(r"\b(by|with|featuring|feat|ft)\b", query) and len(query.split()) <= 3:
        # "play all these" is how the speech model hears "play oldies": a near-perfect match to one of YOUR playlists beats a song search
        mine = _safe(_my_playlists, [])
        best = max(mine, key=lambda p: _playlist_score(query, p.get("name", "")), default=None)
        if best and _playlist_score(query, best["name"]) >= .9:
            kind = "playlist"
    if kind == "liked":
        uri, label = "spotify:collection", "your Liked Songs"
        body = {"context_uri": "spotify:user:" + sp_api("GET", "/me").json()["id"] + ":collection"}
        if shuffle:
            total = sp_api("GET", "/me/tracks", params={"limit": 1}).json().get("total", 0)
    elif kind == "playlist":
        items = _my_playlists()
        if _words(query) in GENERIC_PLAYLIST and items:  # "play a playlist" / "shuffle my playlist": one of yours at random
            found = random.choice(items)
        else:
            found = max(items, key=lambda p: _playlist_score(query, p.get("name", "")), default=None)
            # below .6 it's not one of yours (tested: your real names score .67+, "lo fi beats" vs oldies .53): try Spotify's public playlists
            if found is None or _playlist_score(query, found["name"]) < .6:
                j = sp_api("GET", "/search", params={"q": query, "type": "playlist", "limit": 1}).json()
                found = next(iter(x for x in j.get("playlists", {}).get("items", []) if x), None)
        if not found:
            return None, f"I couldn't find a playlist called {query}."
        uri, label = found["uri"], found["name"].strip()
        body = {"context_uri": uri}
        total = ((found.get("tracks") or found.get("items") or {}).get("total") or 0) if shuffle else 0
    else:
        t = {"song": "track", "artist": "artist", "album": "album"}[kind]
        if t == "track":
            it = _find_track(query)
        else:
            j = sp_api("GET", "/search", params={"q": query, "type": t, "limit": 1}).json()
            it = next(iter(j.get(t + "s", {}).get("items", [])), None)
        if not it:
            return None, f"I couldn't find {query} on Spotify."
        uri = it["uri"]
        label = it["name"] + (" by " + it["artists"][0]["name"] if t in ("track", "album") and it.get("artists") else "")
        if t == "track" and (it.get("album") or {}).get("uri"):
            # start the song inside its album, like clicking it in Spotify: the music keeps going after it
            # (then Spotify's Autoplay), instead of stopping dead when a lone one-song queue ends
            body = {"context_uri": it["album"]["uri"], "offset": {"uri": uri}}
        else:
            body = {"uris": [uri]} if t == "track" else {"context_uri": uri}
    dev = sp_device()
    if shuffle and total > 1:  # start on a random song, not always track 1
        body["offset"] = {"position": random.randrange(total)}
    elif shuffle is False and "context_uri" in body:  # "from the top"
        body["offset"] = {"position": 0}
    r = sp_api("PUT", "/me/player/play", params={"device_id": dev} if dev else None, json=body)
    if r.status_code in (200, 202, 204):
        if shuffle is not None:  # set after play: Spotify only takes it once the PC is the active player
            sp_api("PUT", "/me/player/shuffle", params={"state": "true" if shuffle else "false", **({"device_id": dev} if dev else {})})
        return label, None
    if r.status_code == 403:  # Spotify only lets Premium accounts start playback remotely: open it in the app instead
        if running_game():  # opening Spotify would pull its window over the game
            return label, "premium_game"
        os.startfile(uri)
        return label, "premium"
    if r.status_code == 404:
        return None, "Spotify needs to be open on this PC first."
    return None, f"Spotify said no ({r.status_code})."


@app.post("/api/music")
def api_music():
    d = request.get_json(silent=True, force=True) or {}
    act = d.get("action", "now")
    try:
        if act == "play_item":
            shuffle = d.get("shuffle") if isinstance(d.get("shuffle"), bool) else None
            label, note = sp_play(d.get("kind", "song"), str(d.get("query", ""))[:120], shuffle)
            if not label:
                return jsonify(error=note), 404
            if shuffle and note in ("premium", "premium_game"):  # opened in the Spotify app instead: shuffle it there
                try:
                    media("shuffle_on")
                except Exception:
                    pass
            return jsonify(ok=True, label=label, note=note)
        if act == "volume":  # Spotify's own volume (Premium): value = 0..100, or step = +/- points
            if d.get("resume"):
                media("play")
            cur = 0
            if d.get("value") is None:  # step from the current level; 204 = nothing active on Spotify right now
                p = sp_api("GET", "/me/player")
                cur = ((p.json() if p.status_code == 200 else {}).get("device") or {}).get("volume_percent", 50)
            vol = int(d["value"]) if d.get("value") is not None else cur + int(d.get("step", 0))
            vol = max(0, min(100, vol))
            r = sp_api("PUT", "/me/player/volume", params={"volume_percent": vol})
            if r.status_code in (200, 202, 204):
                return jsonify(ok=True, volume=vol)
            if r.status_code == 403:
                return jsonify(error="Spotify only lets Premium accounts change the volume remotely."), 403
            return jsonify(error="Spotify needs to be open and playing on a device first." if r.status_code == 404 else f"Spotify said no ({r.status_code})."), 409
        if act not in ("play", "pause", "toggle", "next", "prev", "now", "shuffle_on", "shuffle_off"):
            return jsonify(error="unknown action"), 400
        now = media(act)
        if now is None:
            return jsonify(error="Spotify isn't open."), 404
        return jsonify(ok=True, **now)
    except ValueError as e:
        return jsonify(error=str(e)), 409
    except Exception as e:
        return jsonify(error="Music control failed: " + (str(e) or e.__class__.__name__)[:120]), 500


@app.get("/api/spotify")
def spotify_status():
    me = None
    if sp_token():
        try:
            j = sp_api("GET", "/me").json()
            me = {"name": j.get("display_name"), "premium": j.get("product") == "premium"}
        except Exception:
            pass
    return jsonify(client_id=bool(CFG.get("spotify_client_id")), connected=me is not None, me=me, redirect=SP_REDIRECT)


@app.post("/api/spotify/client")
def spotify_client():
    cid = str((request.get_json(silent=True) or {}).get("client_id", "")).strip()
    if not re.fullmatch(r"[0-9a-f]{32}", cid):
        return jsonify(error="That doesn't look like a Spotify Client ID (32 letters and numbers)."), 400
    sp_save(spotify_client_id=cid, spotify_refresh="", spotify_token="")
    return jsonify(ok=True)


@app.get("/spotify/login")
def spotify_login():
    """Starts Spotify's own sign-in page (PKCE: nothing secret is stored)."""
    if not CFG.get("spotify_client_id"):
        return "Add your Spotify Client ID in PC Pulse settings first.", 400
    SP["verifier"] = secrets.token_urlsafe(64)
    SP["state"] = secrets.token_urlsafe(16)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(SP["verifier"].encode()).digest()).rstrip(b"=").decode()
    q = urllib.parse.urlencode({"client_id": CFG["spotify_client_id"], "response_type": "code", "redirect_uri": SP_REDIRECT,
                                "scope": SP_SCOPES, "code_challenge_method": "S256", "code_challenge": challenge, "state": SP["state"]})
    return Response(status=302, headers={"Location": "https://accounts.spotify.com/authorize?" + q})


@app.get("/spotify/callback")
def spotify_callback():
    if request.args.get("state") != SP.get("state") or not request.args.get("code"):
        return "Spotify sign-in didn't complete. Close this tab and try Connect again.", 400
    r = requests.post("https://accounts.spotify.com/api/token", timeout=10, data={
        "grant_type": "authorization_code", "code": request.args["code"], "redirect_uri": SP_REDIRECT,
        "client_id": CFG["spotify_client_id"], "code_verifier": SP["verifier"]})
    if not r.ok:
        return "Spotify sign-in failed: " + r.text[:200], 400
    j = r.json()
    sp_save(spotify_token=j["access_token"], spotify_refresh=j["refresh_token"], spotify_expires=time.time() + j.get("expires_in", 3600))
    SP.update(verifier=None, state=None)
    return "<body style='font:16px system-ui;background:#04060a;color:#e6f6ff;padding:40px'>Spotify is connected to PC Pulse. You can close this tab.</body>"


# ---------- game clips: OBS replay buffer (AMD hardware encoder), only running while a game runs ----------
# OBS keeps the last 30 s in memory on the GPU's separate video-encoder chip; "Hey Pulse, clip that" saves it.
CLIPS = Path(os.path.expanduser("~")) / "Videos" / "PC Pulse Clips"
OBS_BIN = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "obs-studio" / "bin" / "64bit"
OBS_PROFILE = "PC Pulse Clips"
CLIP = {"state": "off", "msg": "Clipping turns on when a game starts.", "game": None, "last": None}
_clip_lock = threading.Lock()
_obs = {"cl": None}


def obs_running():
    return any((p.info["name"] or "").lower() == "obs64.exe" for p in psutil.process_iter(["name"]))


def obs_start():
    """Open OBS hidden in the tray on the PC Pulse Clips profile (no window, no crash-recovery prompt)."""
    exe = OBS_BIN / "obs64.exe"
    if not exe.exists() or obs_running():
        return
    subprocess.Popen([str(exe), "--minimize-to-tray", "--disable-shutdown-check", "--disable-updater",
                      "--profile", OBS_PROFILE, "--collection", OBS_PROFILE], cwd=str(OBS_BIN), creationflags=NOWIN)
    _obs["ours"] = True


def our_obs():
    """OBS processes PC Pulse opened (started on the PC Pulse Clips profile), never one you opened yourself."""
    out = []
    for p in psutil.process_iter(["name", "cmdline"]):
        try:
            if (p.info["name"] or "").lower() == "obs64.exe" and OBS_PROFILE in " ".join(p.info["cmdline"] or []):
                out.append(p)
        except (psutil.Error, TypeError):
            pass
    return out


def obs_kill_ours(wait=20):
    """Ask PC Pulse's OBS to close; if it is still there after `wait` s, force it. On 2026-11-30 OBS hung for
    2.5 h after a polite close (still 'running', not answering), so no clip could be saved for the rest of the night."""
    procs = our_obs()
    if not procs:
        return
    subprocess.run(["taskkill", "/IM", "obs64.exe"], capture_output=True, creationflags=NOWIN)  # polite close, like clicking X
    _, alive = psutil.wait_procs(procs, timeout=wait)
    for p in alive:
        try:
            p.kill()
        except psutil.Error:
            pass
    if alive:
        log_error("clips/OBS", "OBS hung while closing; force-closed it")


def obs_stop():
    """Close OBS, but only if PC Pulse opened it (never one you opened yourself to stream or record)."""
    if _obs.get("ours") and obs_running():
        try:  # hang up first: OBS waits up to 2 min for open remote-control connections before it exits
            _obs["cl"].disconnect()
        except Exception:
            pass
        _obs.update(ours=False, cl=None)
        obs_kill_ours()


def obs_client(wait=0):
    """Connected OBS control client, or None. wait = seconds to keep trying while OBS loads."""
    import obsws_python as obs
    end = time.time() + wait
    while True:
        cl = None
        try:
            cl = _obs["cl"]
            if cl is None:
                cl = obs.ReqClient(host="127.0.0.1", port=4455, password=CFG.get("obs_ws_password", ""), timeout=4)
            cl.get_version()  # also raises while OBS is still loading
            _obs["cl"] = cl
            return cl
        except Exception:
            try:  # hang up the failed connection, or every retry leaves one open inside OBS
                cl and cl.disconnect()
            except Exception:
                pass
            _obs["cl"] = None
            if time.time() >= end:
                return None
            time.sleep(1)


def game_title(folder):
    """Launcher folder name -> the game's real name (Epic's 'rocketleague' -> 'Rocket League')."""
    if not folder or folder == "Gaming mode (manual)":
        return "Other"
    low = folder.lower()
    try:
        for m in Path(r"C:\ProgramData\Epic\EpicGamesLauncher\Data\Manifests").glob("*.item"):
            d = json.loads(m.read_text(encoding="utf-8", errors="replace"))
            if Path(d.get("InstallLocation", "")).name.lower() == low:
                return d.get("DisplayName") or folder
    except OSError:
        pass
    try:  # Steam: appmanifest_*.acf maps "installdir" (e.g. rocketleague) to "name" in every library folder
        steam = Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Steam" / "steamapps"
        libs = [steam] + [Path(p.replace("\\\\", "\\")) / "steamapps" for p in
                          re.findall(r'"path"\s+"([^"]+)"', (steam / "libraryfolders.vdf").read_text(encoding="utf-8", errors="replace"))]
        for lib in dict.fromkeys(libs):
            for m in lib.glob("appmanifest_*.acf"):
                t = m.read_text(encoding="utf-8", errors="replace")
                d = re.search(r'"installdir"\s+"([^"]+)"', t)
                if d and d.group(1).lower() == low:
                    n = re.search(r'"name"\s+"([^"]+)"', t)
                    return n.group(1) if n else folder
    except OSError:
        pass
    return folder


def installed_games():
    """Games you can launch: Steam (appmanifest files in every library) and Epic (launcher manifests)."""
    out = []
    try:
        steam = Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Steam" / "steamapps"
        libs = [steam] + [Path(p.replace("\\\\", "\\")) / "steamapps" for p in
                          re.findall(r'"path"\s+"([^"]+)"', (steam / "libraryfolders.vdf").read_text(encoding="utf-8", errors="replace"))]
        for lib in dict.fromkeys(libs):
            for m in lib.glob("appmanifest_*.acf"):
                t = m.read_text(encoding="utf-8", errors="replace")
                aid, name, d = (re.search(rf'"{k}"\s+"([^"]+)"', t) for k in ("appid", "name", "installdir"))
                if aid and name and d and d.group(1).lower() not in NOT_GAMES and not re.search(r"redist|runtime|proton|steamworks|soundtrack|dedicated server|sdk", name.group(1), re.I):
                    out.append({"name": name.group(1), "uri": f"steam://rungameid/{aid.group(1)}", "src": "Steam"})
    except OSError:
        pass
    try:
        for m in Path(r"C:\ProgramData\Epic\EpicGamesLauncher\Data\Manifests").glob("*.item"):
            d = json.loads(m.read_text(encoding="utf-8", errors="replace"))
            if d.get("DisplayName") and d.get("AppName") and not d.get("bIsIncompleteInstall"):
                out.append({"name": d["DisplayName"], "src": "Epic",
                            "uri": f"com.epicgames.launcher://apps/{d.get('CatalogNamespace','')}%3A{d.get('CatalogItemId','')}%3A{d['AppName']}?action=launch&silent=true"})
    except OSError:
        pass
    return out


# spoken nicknames for games ("rl", "cs") -> words that appear in the real name
GAME_ALIASES = {"rl": "rocket league", "rocket": "rocket league", "cs": "counter strike", "cs2": "counter strike", "csgo": "counter strike",
                "counter strike two": "counter strike", "marvel": "marvel rivals", "rivals": "marvel rivals", "wallpaper": "wallpaper engine"}


def find_game(query):
    q = GAME_ALIASES.get(query.lower().strip(), query)
    games = installed_games()
    best = max(games, key=lambda g: _close(q, g["name"]), default=None)
    return best if best and _close(q, best["name"]) > 0 else None


@app.get("/api/games")
def api_games():
    return jsonify(games=[g["name"] for g in installed_games()])


@app.post("/api/launch")
def api_launch():
    q = str((request.get_json(silent=True, force=True) or {}).get("name", ""))[:80]
    g = find_game(q)
    if not g:
        return jsonify(error=f"I couldn't find {q} in your Steam or Epic games."), 404
    os.startfile(g["uri"])  # Steam / Epic start it exactly like clicking Play
    return jsonify(ok=True, name=g["name"], src=g["src"])


def safe_name(s):
    return re.sub(r'[<>:"/\\|?*]+', "", s).strip(" .") or "Other"


def clip_watch():
    """Every 5 s. Game running: OBS open (hidden) with the replay buffer on. No game for 2 min: buffer off and the
    OBS that PC Pulse opened is closed, so clipping costs nothing outside games (idle OBS still draws ~1% CPU)."""
    if not CFG.get("clips_enabled", False):  # off by default: OBS game capture heats the PC and can crash games
        CLIP.update(state="unavailable", msg='Auto-clipping is off. Add "clips_enabled": true to config.json to turn it on.')
        return
    if not (OBS_BIN / "obs64.exe").exists():
        CLIP.update(state="unavailable", msg="Install OBS Studio to use clipping.")
        return
    gone = time.time()
    while True:
        try:
            g = running_game()
            if g:
                gone = 0.0
                cl = obs_client()
                if cl is None:
                    CLIP.update(state="starting", game=g, msg="Game found. Starting the clip recorder…")
                    obs_start()
                    cl = obs_client(wait=25)
                    if cl is None and our_obs():  # our OBS is open but not answering (hung): restart it
                        log_error("clips/OBS", "PC Pulse's OBS stopped answering during a game; restarting it")
                        _obs.update(ours=False)
                        obs_kill_ours(wait=5)
                if cl is not None:
                    if not cl.get_replay_buffer_status().output_active:
                        cl.start_replay_buffer()
                    CLIP.update(state="ready", game=g, msg=f"Ready: say \"Hey Pulse, clip that\" to save the last 30 s of {game_title(g)}.")
            else:
                gone = gone or time.time()
                if time.time() - gone > 120 and _obs.get("ours"):
                    cl = obs_client()
                    if cl is not None and cl.get_replay_buffer_status().output_active:
                        cl.stop_replay_buffer()
                    obs_stop()
                CLIP.update(state="idle", game=None, msg="Clipping turns on by itself when a game starts.")
        except Exception as e:
            _obs["cl"] = None
            log_error("clips/OBS", e)
            CLIP.update(state="error", msg="OBS error: " + (str(e) or e.__class__.__name__)[:120])
        time.sleep(5)


def save_clip():
    """Save the last 30 s and file it as Videos/PC Pulse Clips/<Game>/<Game> <date time>.mp4."""
    with _clip_lock:
        cl = obs_client()
        if cl is None or not cl.get_replay_buffer_status().output_active:
            if running_game():
                return None, "The clip recorder isn't ready yet (it restarts by itself within a minute)."
            return None, "Clipping is only on while a game is running."
        try:
            before = cl.get_last_replay_buffer_replay().saved_replay_path
        except Exception:
            before = None
        cl.save_replay_buffer()
        src = None
        for _ in range(40):  # OBS writes the file in the background; wait for its path to change
            time.sleep(.25)
            try:
                p = cl.get_last_replay_buffer_replay().saved_replay_path
            except Exception:
                p = None
            if p and p != before and os.path.exists(p):
                src = Path(p)
                break
        if src is None:
            return None, "OBS didn't save the clip."
        size = -1
        for _ in range(20):  # wait until the file stops growing
            if src.stat().st_size == size:
                break
            size = src.stat().st_size
            time.sleep(.25)
        title = safe_name(game_title(CLIP.get("game") or running_game()))
        dest = CLIPS / title / f"{title} {time.strftime('%Y-%m-%d %H-%M-%S')}.mp4"
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src), dest)
        CLIP["last"] = {"game": title, "file": dest.name, "t": int(time.time())}
        return dest, None


def clip_now():
    """Voice/typed command entry point: beeps instead of talking, so it never interrupts the game."""
    try:
        dest, err = save_clip()
    except Exception as e:
        dest, err = None, "Clip failed: " + (str(e) or e.__class__.__name__)[:120]
    if dest:
        beep(880, 90); threading.Timer(.13, beep, (1320, 120)).start()  # rising two-tone = saved
        voice_publish({"type": "clip", "ok": True, "game": dest.parent.name, "file": dest.name})
    else:
        beep(330, 220)  # one low tone = not saved
        log_error("clips/save", err)
        voice_publish({"type": "clip", "ok": False, "msg": err})
    return dest, err


# "click that" / "flip that": how the small offline speech model often hears "clip that"
CLIP_WORDS = re.compile(r"^(?:ok |okay )?(?:clip|clipped|clips|clip it|clip that|clip this|click that|flip that|clip dat|save (?:that|this|the) clip|save clip|save that|save replay|that was (?:sick|insane|clean))(?: (?:please|now|that|it))*$")


FILLER = re.compile(r"\b(?:uh+|um+|uhm|erm|er|hmm+|yo|ayo|bro|dude|bruh|yeah|ya|yea|so|just|alright|aight|okay so|ok so|hey|can you|could you|go ahead and|real quick|quick)\b")


def is_clip(text):
    t = re.sub(r"[^a-z ]", "", text.lower())
    return bool(CLIP_WORDS.match(re.sub(r"\s+", " ", FILLER.sub(" ", t)).strip()))


@app.post("/api/clip")
def api_clip():
    dest, err = clip_now()
    return (jsonify(ok=True, game=dest.parent.name, file=dest.name) if dest else (jsonify(error=err), 409))


@app.get("/api/clips")
def api_clips():
    out = []
    if CLIPS.exists():
        for f in CLIPS.glob("*/*.mp4"):
            if f.parent.name.startswith("_"):
                continue
            st = f.stat()
            out.append({"game": f.parent.name, "file": f.name, "size": st.st_size, "t": int(st.st_mtime),
                        "url": "/clips/" + f.parent.name + "/" + f.name})
    out.sort(key=lambda c: c["t"], reverse=True)
    return jsonify(clips=out, status=CLIP, folder=str(CLIPS))


@app.get("/clips/<game>/<name>")
def clip_file(game, name):
    # the folder part is checked here, send_from_directory guards the file name; conditional = seeking works
    folder = (CLIPS / game).resolve()
    if game.startswith((".", "_")) or folder.parent != CLIPS.resolve():
        return jsonify(error="not found"), 404
    return send_from_directory(folder, name, conditional=True)


@app.post("/api/clips/open")
def clips_open():
    d = request.get_json(silent=True) or {}
    target = CLIPS / safe_name(d["game"]) if d.get("game") else CLIPS
    if not (target.resolve().is_relative_to(CLIPS.resolve()) and target.exists()):
        target = CLIPS
    CLIPS.mkdir(parents=True, exist_ok=True)
    subprocess.Popen(["explorer", str(target)])
    return jsonify(ok=True)


def sampler():
    last_steam, n = 0, 0
    while True:
        try:
            s = stats()
            check_alerts(s)
            try:
                track_usage(10, s.get("game"))
            except Exception as e:
                log_error("usage", e)
            if s.get("game"):
                ollama_unload_gpu()
            elif n % 3 == 0 and not AI_KEY:  # no game: keep Bobby's model loaded (after boot, after a game closes)
                threading.Thread(target=ollama_warm, daemon=True).start()
            if n % 6 == 0:  # about once a minute
                check_schedule()
            if n % 3 == 0:  # log to the database every 30 s, check alerts every 10 s
                g = s["gpu"] or {}
                with db() as c:
                    c.execute("INSERT INTO samples VALUES (?,?,?,?,?)", (int(time.time()), s["cpu_load"], s["cpu_temp"], g.get("load"), s["gpu_temp"]))
                if time.time() - last_steam > 900:
                    last_steam = time.time()
                    if STEAM_KEY and STEAM_ID:
                        try:
                            steam_snapshot()
                        except Exception as e:
                            log_error("steam sync", e)
                maybe_save_report()
            n += 1
        except Exception as e:
            log_error("sampler", e)
        time.sleep(10)


def serve():
    app.run(host="127.0.0.1", port=5055, use_reloader=False)


def run_tray():
    global TRAY
    import pystray
    menu = pystray.Menu(pystray.MenuItem("Open dashboard", lambda *_: open_window(), default=True),
                        pystray.MenuItem("Quit", lambda icon, _item: icon.stop()))
    TRAY = pystray.Icon("PCPulse", make_icon(64), "PC Pulse", menu)
    TRAY.run()


if __name__ == "__main__":
    if sys.stdout is None:  # started by pythonw at login: no console attached
        sys.stdout = sys.stderr = open(os.devnull, "w")
    if port_in_use():  # already running: just bring up a window and leave
        if "--background" not in sys.argv:
            open_window()
        sys.exit(0)
    init_db()
    refresh_autostart()
    threading.Thread(target=sampler, daemon=True).start()
    threading.Thread(target=serve, daemon=True).start()
    threading.Thread(target=lhm_watch, daemon=True).start()
    threading.Thread(target=clip_watch, daemon=True).start()
    if VOICE["on"]:
        threading.Thread(target=voice_apply, daemon=True).start()
    # At boot the Ollama app may start itself first, so give it a moment, then start it hidden if it is still not up.
    threading.Thread(target=lambda: (time.sleep(20), ensure_ollama()), daemon=True).start()
    if "--background" not in sys.argv:
        wait_for_server()
        open_window()
    try:
        run_tray()
    except ImportError:
        print("Install pystray and pillow for the tray icon. Running without it.")
        while True:
            time.sleep(3600)
