# PC Pulse

A dashboard for your gaming PC: temperatures, PC health, Steam playtime, a safe junk cleaner, game clips,
Spotify controls and **Bobby**, a voice assistant you talk to by saying "Hey Bobby". Windows 10 or 11.

<p align="center">
  <a href="https://github.com/coltbob/pc-pulse/archive/refs/heads/main.zip"><img src="docs/download-button.svg" alt="Download PC Pulse" width="360"></a>
</p>

## How to install (4 easy steps, about 5 minutes)

### Step 1. Download it
Click the green **Download PC Pulse** button above. A file called **`pc-pulse-main.zip`** goes to your **Downloads** folder.

### Step 2. Unzip it
Open your **Downloads** folder. **Right-click** `pc-pulse-main.zip`, choose **Extract All…**, then click **Extract**.
A new folder opens. Keep this folder: PC Pulse lives in it.

### Step 3. Start PC Pulse
In that folder (open the `pc-pulse-main` folder inside it if you see one), double-click **`Start PC Pulse`**.

- If a blue box says **"Windows protected your PC"**: click **More info**, then **Run anyway**.
  It shows that because PC Pulse is homemade, not because anything is wrong.
- If a black window says **"PC Pulse needs Python"**: press any key. It installs Python for you (1 to 2 minutes).
  If Windows asks "Do you want to allow this app to make changes?", click **Yes**.
- The first time, it then installs a few small things. Wait about 1 minute.

### Step 4. Done!
The PC Pulse window opens by itself. To open it again later, double-click `Start PC Pulse` again,
or click the gear icon (top right) in PC Pulse > **Add desktop shortcut**.

### Something went wrong?
| You see | Do this |
|---|---|
| "404" or "page not found" when clicking Download | Sign in to GitHub and accept the invite email you got from GitHub first. |
| "Python could not be installed automatically" | It opens python.org: click **Download Python**, open the file and click **Install**. Restart your PC, then do Step 3 again. |
| "Install failed" | Take a photo of the black window and send it to whoever shared PC Pulse with you, or ask Claude. |
| Nothing opens | Look by the clock (bottom right) for the PC Pulse icon. Right-click it > Open. |

Want temps, Steam stats, "Hey Bobby" or to change PC Pulse with Claude? Read **[START HERE.md](START%20HERE.md)**.

---

## Full details

Local dashboard (Jarvis-style) for PC stats, health checks, Steam playtime, temperature alerts, a reversible game boost and a safe cleaner. Runs only on your machine (127.0.0.1) with a tray icon.

## Setup details (Windows)
1. Install Python (python.org), then double-click `Start PC Pulse.bat`. It installs the requirements and starts the app.
2. **CPU temps and fan speeds:** run LibreHardwareMonitor as administrator, then Options > Remote Web Server > Run (port 8085). In the same menu turn on Run On Windows Startup and Start Minimized. NVIDIA GPU stats work without it (nvidia-smi).
3. **Steam playtime:** in the dashboard, open Settings > Steam, paste your API key (steamcommunity.com/dev/apikey) and your 17-digit SteamID64, press Save and sync. Set your Steam profile's Game details to Public. The details are saved in `config.json` on your PC.
4. In Settings, tick **Start PC Pulse when Windows starts**. Leave **Open the window at startup** ticked to see the dashboard at boot, or untick it to start quietly in the tray.
5. Optional: press **Add desktop shortcut** in Settings for a desktop icon that opens PC Pulse (starts it if it is not running).

## Desktop window
PC Pulse opens in its own window with no tabs or address bar, using Microsoft Edge (or Chrome) in app mode, so nothing extra to install. Closing the window leaves PC Pulse running in the tray; right-click the tray icon to open the window again or quit. Running it a second time just opens another window.

## Visual effects
Boot sequence, drifting particles that react to the cursor, 3D tilt and glare on panels, chrome gauges, a reticle that locks onto clickable things, and a live ticker. They are off by default: tick **Cool animations** in Settings > Visual effects (or say "turn on animations"). They pause while a game runs, while the window is minimized, and if the CPU or GPU runs hot (80 °C / 78 °C).

## Dashboard
- **Top:** live clock, date and local weather (Open-Meteo, no account). PC Pulse fetches the weather itself, so browser extensions can't block it. Location comes from your browser if you allow it, otherwise a rough guess from your internet address (ipwho.is). Press "change" to type a city instead. Needs internet.
- **CPU and GPU temperature gauges** sit at the top. Fans and all other sensors are in their own panel, with other temperatures tucked into a collapsible list.
- **PC health** gives an overall rating and a list of checks:
  - Thermals: 7-day CPU and GPU peaks and averages, idle-temperature trend week over week (needs about 2 weeks of data), fan check.
  - Security: Windows Defender status, definition age, detected threats, last scan, firewall. A "Run Defender quick scan" button starts a scan (may need administrator). This reads Windows Security reports and cannot prove a PC is malware-free.
  - Hardware: drive health and wear (SMART data from Windows), free disk space, hardware error reports and unexpected shutdowns in the last 30 days. Some items need administrator rights; anything Windows will not report shows as "No data".

## Temperature alerts
Defaults: CPU 90 C, GPU 85 C. You get a Windows notification and a banner after three readings in a row (about 30 seconds) over the limit, then nothing more for 10 minutes. Change limits in Settings.

## Weekly auto-clean
On by default: every Monday at 11:00 AM on your PC's own clock it cleans temp files only. If the PC is off then, it runs the next time PC Pulse starts. Turn it off in Settings. Other days or times: edit `autoclean` in `config.json`.

## Cleaner
Scan first, then tick what to clean. It only touches a fixed list of folders: %TEMP%, Windows\Temp, crash dumps and error reports, thumbnail and icon cache, plus (unticked by default) Chrome and Edge cache and the Recycle Bin. Files changed in the last hour and files in use are skipped, and links and junctions are never followed. Deletion is permanent.

## Notes
- Steam only updates playtime after a game closes. The app snapshots it every 15 minutes and works out weekly hours from the differences, exact after 7 days. Until then it shows Steam's 2-week totals.
- A weekly report is saved to `reports/` automatically once there is a week of history.
- Boost changes your power plan, turns on Game Mode and closes only processes you tick. Browsers, system and Steam processes are never offered. Restore brings back the previous plan.
- Quit from the tray icon (right-click). Close and reopen the browser tab any time at http://localhost:5055

## Assistant (voice and typed commands)

The bar under the two big gauges is the assistant. Type a command, or press the microphone and speak.
Examples: "diagnostics", "full diagnostics", "what is my CPU temperature", "how are the fans", "is my PC safe",
"run a quick scan", "what did I play this week", "sync Steam", "boost my PC", "restore", "scan for junk" then "clean" then "confirm",
"set CPU alert to 85", "turn off weekly clean", "turn on start with Windows", "effects light", "what's the weather",
"set city to Denver", "show gaming", "mute", "help". Deleting files always asks you to say or type "confirm" first.

- **Voice:** a natural woman's voice already on your computer (Aria, Jenny, Sonia or similar). Open PC Pulse in Microsoft Edge for the
  most natural "Natural" voices, or add one in Windows Settings > Time and language > Speech. Pick voice, speed and pitch under gear icon > Assistant.
  She calls you "sir" by default. Change it under "Call me".
- **Interrupting:** type, press the mic, or just talk and she stops. Press the mic once and she keeps listening until you press it again
  (or say "stop listening"). Say "stop" or "quiet" at any time.
- **Ask about anything** (three levels, best one available is used automatically):
  1. **Anthropic API key** (smartest, paid per use, billed apart from a Claude subscription): gear icon > Assistant. She searches the web herself.
  2. **Free local AI:** install Ollama (ollama.com), then run `ollama pull llama3.1:8b` in a terminal. PC Pulse detects it. It reads live
     sources (Wikipedia, DuckDuckGo, Google News and BBC/NPR/Al Jazeera feeds, stock quotes) and answers from them. Runs on your PC.
  3. **Nothing installed:** she reads the best matching source directly (headlines, a stock close, a Wikipedia summary).
  Say "brief me" for a spoken news roundup. Add your own news feeds with a `"feeds": ["https://.../rss.xml"]` list in config.json.
  She keeps context across follow-ups, and caches repeat answers for a short time.
- **Microphone:** uses the browser's speech recognition, which sends your voice to an online service (Google or Microsoft).
  Typed commands stay on your PC. "Always listen" only reacts to sentences containing the assistant's name.
- **Greeting and spoken alerts:** both can be switched off in gear icon > Assistant.

## Effects

The cursor has a bright dot, a ring that snaps onto buttons, a light trail, and a spotlight that lights the glass panels and
moves their shadows. Backdrop has drifting lights, depth particles that react to the cursor and clicks. If it costs too much
GPU, set Effects to Light or Off (Auto already lightens while a Steam game runs).

## Settings, gaming and Ollama

- The gear icon (top right) opens Assistant and Settings. Clean up is its own section on the main page.
- **Gaming:** while a game runs (Steam, Epic, GOG, Riot, EA or Ubisoft folders), the local AI never uses the graphics card and any model
  in graphics memory is unloaded. Default is "Pause local AI" (web sources only). You can choose "CPU only" instead.
  For other games, tick "I'm gaming now" in the Game boost box, or say "gaming mode on". Set Effects to Off if you want the dashboard itself to cost nothing.
- **Ollama:** the local AI needs the Ollama server running. PC Pulse starts it hidden in the background about 20 seconds after it starts, if it is
  not already running (switch off under gear > Assistant). Idle, it uses no graphics memory.

## "Hey Pulse" (always listening, even in games)

Turn it on under the gear > Assistant > "Always listen for Hey Pulse". The first time, PC Pulse installs two small Python packages
(vosk, sounddevice) and downloads a 40 MB offline speech model, so it needs internet once. After that:

- It listens in the background inside PC Pulse. It never opens, focuses or draws over a window, so a game is not tabbed out or interrupted.
  You get a short beep when it hears you, then say your command ("Hey Pulse" ... beep ... "what's my CPU temperature").
- Recognition is offline. Audio is processed on this PC, not saved and not sent anywhere. Normal talk is ignored; only the wake phrase starts it.
- Windows must allow it: Settings > Privacy and security > Microphone > "Let desktop apps access your microphone" = On.
- She answers out loud through the PC Pulse window, which can stay minimized. While a game runs, the local AI is paused (see Gaming above),
  so game-time answers are PC commands, headlines, stock quotes and Wikipedia.
- Cost: the wake listener is a small always-on task (a few percent of one CPU core). Switch it off in the same place if you ever notice it.
- It uses a small speech model, so it can mishear. Speak clearly after the beep. Rename her under Assistant and the wake phrase follows.

## Pulse orb and effects

A glowing orb sits bottom-left. It breathes when idle, turns green when listening, amber when thinking, and when she speaks, rings emit from
its box following the rhythm of her words. Extra moving parts (radar sweep, edge data columns, scan line, orbiting dots) use only cheap
animations and all switch off automatically while a game runs, or when Effects is set to Light or Off.
