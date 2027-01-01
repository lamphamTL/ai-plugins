"""Status line, tested as a subprocess.

Each test runs statusline.py with HOME set to a temp folder, optionally holding
a fake session file under ~/.claude/token-usage/sessions, feeds Claude Code's
status line payload on stdin, and checks the exact rendered text.
"""
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

STATUSLINE = Path(__file__).resolve().parents[1] / "scripts" / "statusline.py"
SESSION = "sess-1"
ANSI = re.compile(r"\x1b\[[0-9;]*m")

# No prompt cache numbers: the session has no file, or one from before they were stored.
PREFIX = (
    "[Sonnet 4.6] sid:sess-1 in:10(1010) out:20 cache(r/w):– "
    "hit:– ctx:42%(1.0K)"
)
PROMPT_TOKENS = {"input": 500, "cache_read": 90_000, "cache_write": 9_500}


class StatusLineTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.sessions_dir = self.home / ".claude/token-usage/sessions"

    def write_session_file(self, session_id=SESSION, **fields):
        self.sessions_dir.mkdir(parents=True, exist_ok=True)
        doc = {
            "session_id": session_id,
            "project": "myproj",
            "updated": "2026-12-30T10:00:00Z",
            "prompt_id": "p1",
            "prompt_spend": 0,
            "main_spend": 0,
            "session_spend": 0,
            "agents_spend": 0,
            "agent_count": 0,
            "agents": [],
            **fields,
        }
        (self.sessions_dir / f"{session_id}.json").write_text(json.dumps(doc))

    def render(self, session_id=SESSION, raw=False):
        payload = {
            "session_id": session_id,
            "model": {"display_name": "Sonnet 4.6"},
            "context_window": {
                "used_percentage": 42.2,
                "current_usage": {
                    "input_tokens": 10,
                    "output_tokens": 20,
                    "cache_read_input_tokens": 900,
                    "cache_creation_input_tokens": 100,
                },
            },
        }
        result = subprocess.run(
            [sys.executable, str(STATUSLINE)],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            env={**os.environ, "HOME": str(self.home)},
            check=True,
        )
        return result.stdout if raw else ANSI.sub("", result.stdout)

    def test_shows_prompt_session_and_agent_spend(self):
        self.write_session_file(prompt_spend=1.52, main_spend=11.27, session_spend=12.37,
                                agents_spend=1.1, agent_count=2)
        self.assertEqual(
            self.render(),
            PREFIX + " prompt $1.52 session $12.37 (including 2 agents $1.10)\n",
        )

    def test_one_agent_is_singular(self):
        self.write_session_file(prompt_spend=0.2, main_spend=0.5, session_spend=0.8,
                                agents_spend=0.3, agent_count=1)
        self.assertEqual(
            self.render(),
            PREFIX + " prompt $0.20 session $0.80 (including 1 agent $0.30)\n",
        )

    def test_leaves_out_agent_part_when_there_are_no_agents(self):
        self.write_session_file(prompt_spend=0.061, main_spend=3.4, session_spend=3.4)
        self.assertEqual(self.render(), PREFIX + " prompt $0.06 session $3.40\n")

    def test_shows_no_spend_when_the_session_has_no_file_yet(self):
        self.assertEqual(self.render(), PREFIX + "\n")

    def test_ignores_other_sessions_files(self):
        self.write_session_file(session_id="other", prompt_spend=9, session_spend=99)
        self.assertEqual(self.render(), PREFIX + "\n")

    # --- prompt cache hit ---------------------------------------------------

    def cache_part(self):
        line = self.render()
        return line[line.index("cache(r/w)"):line.index(" ctx:")]

    def test_shows_the_prompt_cache_hit_the_tracker_stored(self):
        self.write_session_file(prompt_tokens=PROMPT_TOKENS, prompt_cache_hit_pct=90)
        self.assertEqual(self.cache_part(), "cache(r/w):90000/9500 hit:90%")

    def test_shows_a_dash_for_a_prompt_the_tracker_skipped(self):
        self.write_session_file(prompt_tokens=PROMPT_TOKENS, prompt_cache_hit_pct=None)
        self.assertEqual(self.cache_part(), "cache(r/w):90000/9500 hit:–")

    def test_works_the_hit_out_from_prompt_tokens_when_no_rate_is_stored(self):
        self.write_session_file(prompt_tokens=PROMPT_TOKENS)
        self.assertEqual(self.cache_part(), "cache(r/w):90000/9500 hit:90%")

    def test_hit_is_green_only_at_the_notification_threshold(self):
        green, yellow = "\033[32m", "\033[33m"
        self.write_session_file(prompt_tokens=PROMPT_TOKENS, prompt_cache_hit_pct=90)
        self.assertIn(f"{green}90%", self.render(raw=True))
        self.write_session_file(prompt_tokens=PROMPT_TOKENS, prompt_cache_hit_pct=89)
        self.assertIn(f"{yellow}89%", self.render(raw=True))


if __name__ == "__main__":
    unittest.main()
