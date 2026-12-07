"""Bobby's command matching (parseCmd in static/index.html), run in headless Edge. Cases are real voice.log lines
plus the everyday commands from her help text, so a fix for one phrase can't quietly break another."""
import unittest

from js_harness import edge, run_parse

# phrase -> (intent, {expected fields})
CASES = {
    # fixed in this review (all from voice.log)
    "i'm game and now": ("gamemode", {"value": True}),
    "i'm giving now": ("gamemode", {"value": True}),
    "gaming now": ("gamemode", {"value": True}),
    "what's the forecasts today": ("weather", {}),
    "how has your day been today": ("chat", {}),
    "as a day been man": ("chat", {}),
    "as your day ban": ("chat", {}),
    "download overwatch": ("install", {"game": "overwatch"}),
    "play my music": ("music", {"action": "play"}),
    "resume my music turned other way up": ("musicvol", {"value": 100, "resume": True}),
    "refer to be as jackass": ("nick", {"only": "jackass"}),
    "what is the buffalo bills record in week twelve": ("nfl", {"team": "bills"}),
    "did the niners win": ("nfl", {"team": "niners"}),
    "why did rocket league is crash": ("crash", {"said": "why did rocket league is crash"}),  # real voice.log line, 30 Nov
    "what made fortnite close": ("crash", {}),
    "close rocket league": ("unknown", {}),
    "whats the latest nfl injury report": ("injuries", {"team": ""}),
    "whos injured on the bills": ("injuries", {"team": "bills"}),
    "show me the injury report": ("injuries", {}),  # was read as a system "report" check
    "show me the injuries tab": ("nav", {"zone": "zmedia"}),
    "play lay me down by sam smith featuring john legend at fifty percent volume":
        ("music", {"action": "play_item", "kind": "song", "query": "lay me down by sam smith featuring john legend", "volume": 50}),
    "fifty percent volume": ("volume", {"value": 0.5}),
    "how do i craft molten armor and to aria": ("terraria", {}),
    # already worked: must keep working
    "i'm gaming now": ("gamemode", {"value": True}),
    "turn i'm gaming now off": ("gamemode", {"value": False}),
    "what's today's forecast": ("weather", {}),
    "what's the temperature today": ("weather", {}),
    "what's my gp you temperature": ("temp", {"which": "gpu"}),
    "what is my cpu temperature": ("temp", {"which": "cpu"}),
    "give me an overview on the news today": ("news", {}),
    "pause the current song": ("music", {"action": "pause"}),
    "kill the music": ("music", {"action": "pause"}),
    "resume the music": ("music", {"action": "play"}),
    "skip the song": ("music", {"action": "next"}),
    "play": ("music", {"action": "play"}),
    "play the music": ("music", {"action": "play"}),
    "play my gas playlist on spotify": ("music", {"action": "play_item", "kind": "playlist", "query": "gas"}),
    "play lay me down by sam smith and john legend": ("music", {"action": "play_item", "kind": "song", "query": "lay me down by sam smith and john legend"}),
    "shuffle my like songs": ("music", {"action": "play_item", "kind": "liked", "shuffle": True}),
    "play all my liked songs from the top": ("music", {"action": "play_item", "kind": "liked", "shuffle": False}),
    "flame i liked songs": ("music", {"action": "play_item", "kind": "liked"}),
    "shuffle all these playlist": ("music", {"action": "play_item", "kind": "playlist", "query": "all these", "shuffle": True}),
    "resume the music and turn it all the way up": ("musicvol", {"value": 100, "resume": True}),
    "turn the music to twenty five percent": ("musicvol", {"value": 25}),
    "turn the music volume tear sixty percent": ("musicvol", {"value": 60}),
    "turn the music down": ("musicvol", {"step": -15}),
    "resume the music at fifty percent volume": ("musicvol", {"value": 50, "resume": True}),
    "launch rocket league": ("launch", {"game": "rocket league"}),
    "launch deadlock": ("launch", {"game": "deadlock"}),
    "don't call me sir again only jackass": ("nick", {"remove": "sir", "only": "jackass"}),
    "stop prompting dammit": ("hush", {}),
    "what's your favorite color": ("chat", {}),
    "how's your day to day": ("chat", {}),
    "have the weather up here time": ("weather", {}),
    "make sure i'm and gaming mode": ("gamemode", {"value": True}),
    "diagnostics": ("diag", {}),
    "how are the fans": ("fans", {}),
    "is my pc safe": ("health", {}),
    "run a quick scan": ("healthscan", {}),
    "what did i play this week": ("playtime", {}),
    "sync steam": ("sync", {}),
    "boost my pc": ("boost", {}),
    "scan for junk": ("cleanscan", {}),
    "set cpu alert to 85": ("alert", {"which": "cpu", "value": 85}),
    "what time is it": ("time", {}),
    "how is tesla stock": ("stock", {}),
    "clip that": ("clip", {}),
    "show my clips": ("clips", {}),
    "what's playing": ("music", {"action": "now"}),
    "play the bills game": ("music", {"action": "play_item"}),  # "play ..." stays music, not an NFL question
    "download the latest drivers": ("unknown", {}),            # not a game: goes to the normal assistant
}


@unittest.skipUnless(edge(), "Microsoft Edge is needed to run the page's JavaScript")
class ParseCmd(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.got = dict(zip(CASES, run_parse(list(CASES))))

    def test_cases(self):
        for phrase, (intent, fields) in CASES.items():
            with self.subTest(phrase=phrase):
                got = self.got[phrase]
                self.assertEqual(got["intent"], intent, got)
                for k, v in fields.items():
                    self.assertEqual(got.get(k), v, got)


# several commands in one breath -> intents in order; [] = one command, not split
CHAINS = {
    "shuffle my all these playlist at fifty percent volume and to launch deadlock": ["music", "launch"],  # 2026-12-03
    "shuffle my oldies playlist and launch deadlock": ["music", "launch"],
    "play my gas playlist and launch rocket league": ["music", "launch"],
    "play my gas playlist and launch rocket league and turn on game mode": ["music", "launch", "gamemode"],
    "launch rocket league and terraria": ["launch", "launch"],
    "pause the music and turn on game mode": ["music", "gamemode"],
    "whats the weather and how are the bills doing": ["weather", "nfl"],
    "why did rocket league crash and what time is it": ["crash", "time"],
    "play simon and garfunkel": [],      # a band, not two commands
    "play rock and roll": [],
    "how are the cpu and gpu temps": [],  # one question
    "whats the weather": [],
    "resume the music and turn it all the way up": [],  # voice.log: one combined command (music volume 100, resume)
}


@unittest.skipUnless(edge(), "Microsoft Edge is needed to run the page's JavaScript")
class SplitCmds(unittest.TestCase):
    def test_chains(self):
        for phrase, got in zip(CHAINS, run_parse(list(CHAINS), fn="splitCmds")):
            with self.subTest(phrase=phrase):
                self.assertEqual([c["intent"] for c in got], CHAINS[phrase])
        g = run_parse(["play my gas playlist and launch rocket league"], fn="splitCmds")[0]
        self.assertEqual((g[0]["query"], g[0]["kind"], g[1]["game"]), ("gas", "playlist", "rocket league"))


if __name__ == "__main__":
    unittest.main()
