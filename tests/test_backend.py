"""Backend logic: wake word / hush / clip matching, crash_check, the LibreHardwareMonitor watchdog, health thresholds,
the shared live-readings cache and Bobby's prompt nickname. Nothing here touches the real PC: no process is started,
nothing is deleted, no setting is written. Network and sensors are replaced with fakes."""
import sqlite3
import time
import unittest
from unittest import mock

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # the project folder, where app.py lives
import app  # noqa: E402


class Wake(unittest.TestCase):
    def test_phrases(self):
        p = app.wake_phrases("bobby")
        self.assertIn("hey bobby", p)
        self.assertIn("i bobby", p)        # "hi" is often heard as "i"
        self.assertIn("hey bobbie", p)
        self.assertNotIn("a bobby", p)     # removed on purpose: gave false beeps
        self.assertIn("hey pulse bob", app.wake_phrases("PulseBob"))
        self.assertIn("hey polls", app.wake_phrases("pulse"))

    def test_match_and_strip(self):
        p = app.wake_phrases("bobby")
        self.assertTrue(app.match_wake("[unk] hey bobby [unk]", p))
        self.assertTrue(app.match_wake("i bobby", p))
        self.assertFalse(app.match_wake("hey bob", p))
        self.assertEqual(app.strip_wake("hey bobby what time is it", p), "what time is it")
        self.assertEqual(app.strip_wake("hey bobby", p), "")

    def test_wake_needs_second_opinion(self):
        """The full-vocabulary re-check must hear the name itself: 'buddy' squeezed into 'i bobby' is turned away."""
        class Rec:
            def __init__(self, heard): self.heard = heard
            def AcceptWaveform(self, d): return False
            def FinalResult(self): return '{"text": "' + self.heard + '"}'
        self.assertEqual(app.confirm_wake(lambda: Rec("hey bobby"), [b"x"], "Bobby"), (True, "hey bobby"))
        self.assertTrue(app.confirm_wake(lambda: Rec("okay bobbie"), [b"x"], "bobby")[0])
        for fake in ("hey buddy", "my body", "baby girl", "diamond lobby", ""):
            self.assertFalse(app.confirm_wake(lambda: Rec(fake), [b"x"], "bobby")[0], fake)

    def test_hush_and_clip(self):
        for t in ("stop", "shut up", "shut the hell up", "pause", "stop talking", "never mind"):
            self.assertTrue(app.is_hush(t), t)
        self.assertFalse(app.is_hush("pause the music"))
        for t in ("clip that", "click that", "uh clip that please", "save that clip"):
            self.assertTrue(app.is_clip(t), t)
        self.assertFalse(app.is_clip("clip art"))


class CrashCheck(unittest.TestCase):
    NOW = 1_800_000_000
    DAY = 86400

    def test_none(self):
        self.assertEqual(app.crash_check([], 0, self.NOW)["status"], "ok")

    def test_old_only(self):
        r = app.crash_check([self.NOW - 20 * self.DAY], 0, self.NOW)
        self.assertEqual(r["status"], "ok")
        self.assertIn("None in the last 7 days", r["detail"])

    def test_recent(self):
        self.assertEqual(app.crash_check([self.NOW - self.DAY], 0, self.NOW)["status"], "warn")
        self.assertEqual(app.crash_check([self.NOW - i * self.DAY for i in (1, 2, 3)], 0, self.NOW)["status"], "bad")

    def test_acknowledged_are_hidden(self):
        times = [self.NOW - i * self.DAY for i in (1, 2, 3)]
        r = app.crash_check(times, ack=self.NOW - 12 * 3600, now=self.NOW)  # ack covers the 3 crashes
        self.assertEqual(r["status"], "ok")
        self.assertIn("3 you marked as explained are hidden", r["detail"])
        r = app.crash_check(times + [self.NOW - 3600], ack=self.NOW - 12 * 3600, now=self.NOW)  # a new one after the ack counts
        self.assertEqual(r["status"], "warn")


class Stop(Exception):
    pass


class LhmWatch(unittest.TestCase):
    """Drives lhm_watch with a fake clock: each sleep() advances time and records the state, then the loop is stopped."""

    def run_watch(self, up, running, steps, start_ok=True):
        t = [1000.0]
        states, starts = [], []

        def sleep(s):
            states.append(app._lhm_status["state"])
            t[0] += s
            if len(states) >= steps:
                raise Stop

        def start():
            starts.append(t[0])
            return start_ok
        app._lhm_status.update(state="starting", restarts=0)
        app._lhm_boot["waiting"] = True
        with mock.patch.object(app, "lhm_up", side_effect=lambda: up(t[0])), \
                mock.patch.object(app, "lhm_running", side_effect=lambda: running(t[0])), \
                mock.patch.object(app, "lhm_start", side_effect=start), mock.patch.object(app, "on_windows", return_value=True):
            with self.assertRaises(Stop):
                app.lhm_watch(sleep=sleep, clock=lambda: t[0])
        return states, starts

    def test_ok(self):
        states, starts = self.run_watch(lambda t: True, lambda t: True, 3)
        self.assertEqual(states, ["ok"] * 3)
        self.assertEqual(starts, [])
        self.assertFalse(app._lhm_boot["waiting"])

    def test_gone_restarts_at_most_once_a_minute(self):
        states, starts = self.run_watch(lambda t: False, lambda t: False, 40)  # 40 x 2 s = 80 s
        self.assertEqual(set(states), {"restarting"})
        self.assertEqual(len(starts), 2)  # at 0 s and after 60 s, not every 2 s
        self.assertEqual(app._lhm_status["restarts"], 2)

    def test_open_but_no_web_server(self):
        states, starts = self.run_watch(lambda t: False, lambda t: True, 50)  # 100 s
        self.assertEqual(states[0], "starting")       # gets 90 s to bring its web server up
        self.assertEqual(states[-1], "no_web")
        self.assertEqual(starts, [])                   # never restarted while its process is alive
        self.assertFalse(app._lhm_boot["waiting"])

    def test_recovers(self):
        states, _ = self.run_watch(lambda t: t >= 1010, lambda t: False, 8)
        self.assertEqual(states[0], "restarting")
        self.assertEqual(states[-1], "ok")


class TempCheck(unittest.TestCase):
    def check(self, temps, limit=85):
        con = sqlite3.connect(":memory:")
        con.execute("CREATE TABLE samples(ts INT, cpu_load REAL, cpu_temp REAL, gpu_load REAL, gpu_temp REAL)")
        now = int(time.time())
        con.executemany("INSERT INTO samples VALUES (?,?,?,?,?)", [(now - i * 30, 0, 0, 0, v) for i, v in enumerate(temps)])
        with mock.patch.object(app, "db", return_value=con):
            return app.temp_check("GPU", "gpu_temp", limit)["status"]

    def test_thresholds(self):
        self.assertEqual(self.check([50] * 1399 + [85, 85]), "warn")   # the real case: 2 of 1,401 readings touched the limit
        self.assertEqual(self.check([50] * 980 + [86] * 20), "bad")     # sustained: 2% at the limit
        self.assertEqual(self.check([50] * 999 + [91]), "bad")          # overshoot by 5+
        self.assertEqual(self.check([50] * 1000), "ok")
        self.assertEqual(self.check([50] * 10), "unknown")              # not enough data yet


class StatsCache(unittest.TestCase):
    def test_shared_reading(self):
        calls = []
        with mock.patch.object(app, "_read_stats", side_effect=lambda: calls.append(1) or {"cpu_load": len(calls)}):
            app._stats.update(t=0.0, v=None)
            a, b = app.stats(), app.stats()
            self.assertEqual(len(calls), 1)  # two callers within 1.5 s share one reading
            self.assertIs(a, b)
            app._stats["t"] -= 2
            app.stats()
            self.assertEqual(len(calls), 2)
        app._stats.update(t=0.0, v=None)


class CpuLoad(unittest.TestCase):
    def test_new_threads_see_real_load(self):
        """Each web request runs on a new thread; the old per-thread psutil reading gave those 0%."""
        import threading
        from collections import namedtuple
        T = namedtuple("T", "user system idle")
        seq = iter([T(10, 10, 80), T(20, 20, 160)])  # +20 busy, +80 idle -> 20%
        out = []
        with mock.patch.object(app.psutil, "cpu_times", side_effect=lambda: next(seq)):
            app._cpu["prev"] = None
            app._cpu["prev"] = app.psutil.cpu_times()
            t = threading.Thread(target=lambda: out.append(app.cpu_load()))
            t.start(); t.join()
        self.assertEqual(out, [20.0])
        app._cpu["prev"] = None


class ErrorLog(unittest.TestCase):
    def test_route_crash_is_logged_once(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d, mock.patch.object(app, "ERRLOG", Path(d) / "errors.log"), \
                mock.patch.object(app, "report", side_effect=KeyError("boom")):
            app._err_seen.clear()
            c = app.app.test_client()
            r1, r2 = c.get("/api/report"), c.get("/api/report")
            self.assertEqual(r1.status_code, 500)
            self.assertIn("errors.log", r1.get_json()["error"])
            lines = (Path(d) / "errors.log").read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 1)  # the same error twice in an hour: written once
            self.assertIn("/api/report: KeyError", lines[0])
            self.assertEqual(c.get("/no-such-page").status_code, 404)  # normal 404s are not errors


class WeeklyReport(unittest.TestCase):
    def test_other_notes_do_not_block_it(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "overnight-review-2026-11-30.md").write_text("notes")
            with mock.patch.object(app, "REPORTS", Path(d)), mock.patch.object(app, "report", return_value={
                    "tracked_days": 7, "source": "tracked", "games": [], "total_hours": 0, "cpu_peak": None, "gpu_peak": None, "cpu_avg": None, "gpu_avg": None}):
                app.maybe_save_report()
            self.assertEqual(len(list(Path(d).glob("week-*.md"))), 1)


class CrashExplain(unittest.TestCase):
    T = 1796088744  # 30 Nov 2026, 9:32 PM local-ish; only differences matter
    RL = {"t": T, "app": "RocketLeague.exe", "module": "KERNELBASE.dll", "code": "00000001"}

    def test_names_and_pick(self):
        self.assertEqual(app.app_name("RocketLeague.exe"), "Rocket League")
        self.assertEqual(app.app_name("FortniteClient-Win64-Shipping.exe"), "Fortnite Client")
        other = {"t": self.T + 50, "app": "Discord.exe", "module": "x.dll"}
        self.assertIs(app.pick_crash([self.RL, other], "why did rocket league is crash"), self.RL)
        self.assertIs(app.pick_crash([self.RL, other], "why did my game crash"), other)  # no name: newest
        self.assertIsNone(app.pick_crash([], "x"))

    def test_gpu_hang_tonight(self):
        """The real 30 Nov crash: WER LiveKernelEvent 141 seconds later, GPU at 100% and 84 C before it."""
        samples = [(self.T - 30 * i, 20, 58, 100, 84) for i in range(1, 20)]
        s = app.explain_crash([self.RL], [{"t": self.T + 5, "code": "141"}], samples, "rocket league")
        self.assertIn("Rocket League crashed at", s)
        self.assertIn("graphics card froze", s)
        self.assertIn("peaked at 84 degrees", s)
        self.assertIn("capping the frame rate", s)

    def test_hang_from_game_log_only(self):
        s = app.explain_crash([self.RL], [], [], "", "Critical: appError called: ... removed (reason DEVICE_HUNG (0x887A0006)")
        self.assertIn("graphics card froze", s)

    def test_other_causes(self):
        self.assertIn("bug in the game's own code", app.explain_crash([dict(self.RL, module="RocketLeague.exe")], [], []))
        self.assertIn("graphics driver", app.explain_crash([dict(self.RL, module="atidxx64.dll")], [], []))
        self.assertIn("error code 00000001", app.explain_crash([self.RL], [{"t": self.T - 3600, "code": "141"}], []))  # hang an hour off: unrelated
        self.assertIn("don't see any", app.explain_crash([], [], []))


class FollowUp(unittest.TestCase):
    """After "Anything else?" the page asks the listener for one more command without the wake word."""

    def test_only_when_listening_and_enabled(self):
        c = app.app.test_client()
        hdr = {"Origin": "http://127.0.0.1:5055"}
        with mock.patch.dict(app.VOICE, {"on": True, "state": "listening"}), mock.patch.dict(app._voice, {"follow": 0}):
            c.post("/api/voice/followup", headers=hdr)
            self.assertGreater(app._voice["follow"], 0)
        with mock.patch.dict(app.VOICE, {"on": True, "state": "capturing"}), mock.patch.dict(app._voice, {"follow": 0}):
            c.post("/api/voice/followup", headers=hdr)  # already taking a command: leave it alone
            self.assertEqual(app._voice["follow"], 0)
        with mock.patch.dict(app.VOICE, {"on": True, "state": "listening"}), mock.patch.dict(app._voice, {"follow": 0}), \
                mock.patch.dict(app.CFG, {"voice_followup": False}):
            c.post("/api/voice/followup", headers=hdr)
            self.assertEqual(app._voice["follow"], 0)

    def test_listener_takes_a_command_without_wake_word(self):
        """Drives voice_loop with fake audio and a fake recognizer: no wake word is ever said."""
        import json, sys, types, threading
        stop = threading.Event()
        events = []

        class Rec:
            def __init__(self, model, rate, grammar=None):
                self.wake = grammar is not None
            def AcceptWaveform(self, d):
                return not self.wake and d == b"CMD"
            def Result(self):
                return json.dumps({"text": "" if self.wake else "what time is it"})
            def PartialResult(self):
                return json.dumps({"partial": ""})
            def FinalResult(self):
                return self.Result()

        fake_vosk = types.SimpleNamespace(SetLogLevel=lambda n: None, Model=lambda p: None, KaldiRecognizer=Rec)

        def source(q, stop_ev):
            def feed():
                q.put(b"\0" * 8000)                 # quiet: still in wake mode
                time.sleep(.1)
                app._voice["follow"] = time.time()  # the page just finished "Anything else?"
                q.put(b"\0" * 8000)                 # next chunk switches to command mode (and is dropped)
                time.sleep(.1)
                q.put(b"CMD")                        # the follow-up command
                for _ in range(12):                  # quiet after it: the short pause wait runs out
                    time.sleep(.1)
                    q.put(b"\0" * 8000)
                time.sleep(.2)
                stop_ev.set()
            threading.Thread(target=feed, daemon=True).start()
            return types.SimpleNamespace(stop=lambda: None, close=lambda: None)

        with mock.patch.dict(sys.modules, {"vosk": fake_vosk}), mock.patch.object(app, "vosk_ready", return_value=True), \
                mock.patch.object(app, "ensure_vosk_model", return_value=Path(".")), mock.patch.object(app, "beep"), \
                mock.patch.object(app, "wake_log"), mock.patch.object(app, "voice_publish", side_effect=events.append), \
                mock.patch.object(app, "voice_state"):
            app.voice_loop(stop, open_source=source)
        self.assertIn({"type": "wake", "follow": True}, events)
        self.assertIn({"type": "command", "text": "what time is it"}, events)

    def test_short_pause_does_not_cut_the_command_off(self):
        """'play my liked songs ... but shuffled': the recognizer ends a sentence at the pause; both halves must arrive together."""
        import json, sys, types, threading
        stop = threading.Event()
        events = []
        halves = {b"A": "play my liked songs", b"B": "but shuffled"}

        class Rec:
            def __init__(self, model, rate, grammar=None):
                self.wake, self.last = grammar is not None, ""
            def AcceptWaveform(self, d):
                self.last = halves.get(d, "")
                return not self.wake and d in halves
            def Result(self):
                return json.dumps({"text": "" if self.wake else self.last})
            def PartialResult(self):
                return json.dumps({"partial": ""})
            def FinalResult(self):
                return json.dumps({"text": ""})

        fake_vosk = types.SimpleNamespace(SetLogLevel=lambda n: None, Model=lambda p: None, KaldiRecognizer=Rec)

        def source(q, stop_ev):
            def feed():
                q.put(b"\0" * 8000)
                time.sleep(.1)
                app._voice["follow"] = time.time()
                q.put(b"\0" * 8000)
                time.sleep(.1)
                q.put(b"A")
                for _ in range(4):                   # ~0.4 s pause, shorter than the wait
                    time.sleep(.1)
                    q.put(b"\0" * 8000)
                q.put(b"B")
                for _ in range(12):
                    time.sleep(.1)
                    q.put(b"\0" * 8000)
                time.sleep(.2)
                stop_ev.set()
            threading.Thread(target=feed, daemon=True).start()
            return types.SimpleNamespace(stop=lambda: None, close=lambda: None)

        with mock.patch.dict(sys.modules, {"vosk": fake_vosk}), mock.patch.object(app, "vosk_ready", return_value=True), \
                mock.patch.object(app, "ensure_vosk_model", return_value=Path(".")), mock.patch.object(app, "beep"), \
                mock.patch.object(app, "wake_log"), mock.patch.object(app, "voice_publish", side_effect=events.append), \
                mock.patch.object(app, "voice_state"):
            app.voice_loop(stop, open_source=source)
        self.assertIn({"type": "command", "text": "play my liked songs but shuffled"}, events)


class Prompts(unittest.TestCase):
    def test_first_nick(self):
        self.assertEqual(app.first_nick({"title": "sir, jackass"}), "sir")
        self.assertEqual(app.first_nick({"title": ""}), "sir")
        self.assertEqual(app.first_nick({}), "sir")

    def test_terraria_topic(self):
        self.assertEqual(app._tw_topic("how do i craft molten armor and to aria"), "molten armor")
        self.assertEqual(app._tw_topic("how do i summon the eye of cthulhu in terraria?"), "eye of cthulhu")

    def test_news_topic(self):
        self.assertEqual(app.news_topic("give me an overview on the news today"), "")
        self.assertEqual(app.news_topic("whats the latest news on tesla"), "tesla")


if __name__ == "__main__":
    unittest.main()
