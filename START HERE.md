# PC Pulse: start here

PC Pulse is a dashboard for your gaming PC: temperatures, fans, PC health, Steam playtime, a safe junk cleaner,
game clips, Spotify controls and **Bobby**, a voice assistant you talk to with "Hey Bobby".
Everything runs on your own PC. Nothing is shared with whoever gave you this copy.

Windows 10 or 11 only.

---

## 1. Install it (about 5 minutes)

1. **Get the files**, one of these ways:
   - **From GitHub** (lets you get updates later): accept the invite email from GitHub, then either
     - on https://github.com/coltbob/pc-pulse press the green **Code** button > **Download ZIP**, or
     - better, if you use Claude Desktop: in the Code tab ask Claude *"clone github.com/coltbob/pc-pulse into my Documents folder"*.
   - **From a zip someone sent you.**

   **Unzip** it somewhere you'll keep it, for example `Documents\PC Pulse`.
   (Right-click the zip > Extract All. Don't run it from inside the zip.)
2. **Install Python** from https://www.python.org/downloads/
   On the first install screen, **tick "Add python.exe to PATH"** before pressing Install.
3. Double-click **`Start PC Pulse.bat`** in the folder.
   The first time it installs what it needs (about a minute), then the PC Pulse window opens.
   If Windows shows "Windows protected your PC", press **More info > Run anyway**. That appears because
   the file is homemade, not because anything is wrong.

To open it again later: double-click `Start PC Pulse.bat`, or in PC Pulse press the gear icon > **Add desktop shortcut**.
Closing the window keeps it running in the tray (bottom-right, by the clock). Right-click the tray icon to quit.

## 2. Optional extras

All of these are in the gear icon (top right) > Settings / Assistant.

| Want | Do this |
|---|---|
| CPU temperatures and fan speeds | Install **LibreHardwareMonitor** (free), run it as administrator, then Options > Remote Web Server > Run. Also tick Run On Windows Startup. NVIDIA graphics cards work without it. |
| Steam playtime | Paste your Steam API key (steamcommunity.com/dev/apikey) and your 17-digit Steam ID in Settings > Steam. Set your Steam profile's game details to Public. |
| "Hey Bobby" voice | Tick **Always listen for "Hey Bobby"**. It downloads a small offline speech model once. Windows Settings > Privacy > Microphone must allow desktop apps. |
| Smart answers from Bobby | Free: install **Ollama** (ollama.com), then in a terminal run `ollama pull llama3.1:8b`. Or paste an Anthropic API key (paid per use). Without either she still does PC commands, news headlines and Wikipedia. |
| Cool animations | Tick **Cool animations** in Settings > Visual effects. |
| Start with Windows | Tick **Start PC Pulse when Windows starts**. |

Your keys and settings are saved in `config.json` in this folder. **Don't share that file**: it has your keys in it.
If you pass PC Pulse on to someone else, ask Claude to make a clean share copy (see below).

## 3. Change it with Claude

You can change anything about PC Pulse by asking Claude: new features, a different look, renaming Bobby, fixing something.

1. Install **Claude Desktop** (claude.ai/download) and sign in.
2. Open the **Code** tab and choose this PC Pulse folder as the project folder.
3. Ask in plain English, for example:
   - "Rename Bobby to Jarvis and give him a male voice"
   - "Add a panel that shows my internet speed"
   - "Make the dashboard purple"
   - "Bobby keeps mishearing me, check voice.log and fix it"

Claude reads `CLAUDE.md` in this folder first, which explains how PC Pulse is built, so it knows where everything is.
After a change, close PC Pulse from the tray and start it again (or refresh the window for look-only changes).

**Tip:** before big changes, copy the whole folder somewhere as a backup.

## 4. Getting updates

If you got PC Pulse from GitHub with Claude (the "clone" option), ask Claude:
*"Get the latest PC Pulse from GitHub and keep my own changes."*
Claude merges the new version with whatever you changed yourself. Your settings and keys are never touched.
If you downloaded a ZIP instead, download the new ZIP and copy your `config.json` and `pulse.db` into the new folder.

