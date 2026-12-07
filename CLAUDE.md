# PC Pulse: notes for Claude

A personal Windows dashboard + voice assistant ("Bobby", she/her). The person you're helping is probably not a
programmer: explain in plain English, do the technical work for them, and keep changes small and working.

## How it's built
- **`app.py`**: the whole backend (Python + Flask), served only on http://localhost:5055 (127.0.0.1, never exposed).
  Organised in `# ---------- section ----------` blocks: sensors, steam, screen time, optimizer/boost, temperature alerts,
  start with Windows, cleaner, weekly auto-clean, PC health, crash help, routes, "ask anything" AI, media/news,
  Terraria wiki, the "Hey Bobby" wake-word listener (Vosk, offline), desktop window, weather, Spotify, game clips (OBS).
- **`static/index.html`**: the whole front end in one file (CSS, HTML, JS). Bobby's command parser is `parseCmd`
  between `/*PARSE_START*/` and `/*PARSE_END*/`; replies happen in `run(c)` / `handle()`.
  Effects levels: `body[data-fx=full|low|off]`, chosen in `level()` / `applyFx()`.
- **`Start PC Pulse.bat`**: installs `requirements.txt` and starts `pythonw app.py` (no console window).
  PC Pulse opens itself as an app-mode Edge/Chrome window using the `window-profile/` folder.
- **Created on first run, personal, never share:** `config.json` (API keys, Spotify tokens, settings), `pulse.db`
  (history), `voice.log` (what the wake listener heard: useful for wake-word bugs), `errors.log`, `reports/`,
  `models/` (speech model download), `window-profile/` (browser profile with cookies).
  `config.example.json` shows the format.

## Running and checking
- Start: `Start PC Pulse.bat`, or `python app.py` (console shows errors). Restart after `app.py` changes; a page
  refresh is enough for `index.html` changes.
- Tests: `python -m unittest discover -s tests`. `test_bobby_parse.py` runs `parseCmd` in headless Edge.
  `tests/replay_voice_log.py` replays every command in `voice.log` through the real pipeline.
- Check UI changes in the running app (http://localhost:5055), not just by reading code.

## House rules
- Safety first: the cleaner only touches its fixed folder whitelist; boost changes are reversible; nothing runs as admin
  silently; nothing listens on anything but 127.0.0.1; audio for the wake word stays on the PC.
- Off-by-default for anything heavy (animations, always-listening).
- Comments say *why* (often with a date and the real-world bug that caused the change). Keep that style.
- Never put keys or personal details in code: they belong in `config.json`.
- To share PC Pulse with someone else, copy the folder **without** the personal files listed above.

## GitHub
- Original copy: https://github.com/coltbob/pc-pulse (public: anyone can download it; only the owner can change it).
- `.gitignore` is an **allow-list**: everything is ignored except the program files it names. When you add a new
  program file or folder, add a `!/name` line for it, or it won't be uploaded. Never un-ignore the personal files above.
- Owner uploading changes: commit with a plain-English message and push to `main`.
- A friend's own copy: getting updates = `git pull` from the original (merge their own edits, keep `config.json` etc.).
  If they want their own GitHub copy, fork it rather than pushing to the original.

