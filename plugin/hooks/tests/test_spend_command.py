"""/claude-assistant:spend, tested by running its script as a subprocess.

HOME points at a temp folder holding a fake session file under
~/.claude/token-usage/sessions/, and the test checks the exact text printed.
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "skills" / "spend" / "spend.py"


class SpendCommand(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.sessions = self.home / ".claude" / "token-usage" / "sessions"

    def tearDown(self):
        self._tmp.cleanup()

    def write_session(self, doc):
        self.sessions.mkdir(parents=True, exist_ok=True)
        (self.sessions / f"{doc['session_id']}.json").write_text(json.dumps(doc))

    def run_spend(self, *args, cwd=None):
        env = {**os.environ, "HOME": str(self.home)}
        result = subprocess.run(
            [sys.executable, str(SCRIPT), *args],
            env=env, cwd=cwd or self.home, capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def test_no_session_file(self):
        self.assertEqual(
            self.run_spend("sess-1"),
            "No spend recorded yet for session sess-1.\n",
        )

    def test_session_without_agents(self):
        self.write_session({
            "session_id": "sess-1", "project": "ai-plugins",
            "updated": "2026-12-30T10:00:00Z", "prompt_id": "p2",
            "prompt_spend": 0.4213, "main_spend": 3.5, "session_spend": 3.5,
            "agents_spend": 0.0, "agent_count": 0, "agents": [],
        })
        self.assertEqual(
            self.run_spend("sess-1"),
            "Session sess-1 (ai-plugins)\n"
            "Last prompt  $0.42\n"
            "Main thread  $3.50\n"
            "Session      $3.50\n",
        )

    def test_session_with_running_and_finished_agents(self):
        self.write_session({
            "session_id": "sess-2", "project": "ai-plugins",
            "updated": "2026-12-30T10:00:00Z", "prompt_id": "p7",
            "prompt_spend": 1.52, "main_spend": 11.27, "session_spend": 12.37,
            "agents_spend": 1.1, "agent_count": 2,
            "agents": [
                {"agent_id": "a1", "agent_type": "Explore", "description": "find files",
                 "model": "claude-sonnet-4-6", "status": "finished", "spend": 0.6},
                {"agent_id": "a2", "agent_type": "general-purpose",
                 "description": "write the tests", "model": "claude-opus-4-5",
                 "status": "running", "spend": 0.5},
            ],
        })
        self.assertEqual(
            self.run_spend("sess-2"),
            "Session sess-2 (ai-plugins)\n"
            "Last prompt  $1.52\n"
            "Main thread  $11.27\n"
            "Agents (2)   $1.10\n"
            "  Explore          find files       claude-sonnet-4-6  finished  $0.60\n"
            "  general-purpose  write the tests  claude-opus-4-5    running   $0.50 so far\n"
            "Session      $12.37\n",
        )

    def _session(self, session_id, project, updated, spend):
        return {
            "session_id": session_id, "project": project, "updated": updated,
            "prompt_id": "p1", "prompt_spend": spend, "main_spend": spend,
            "session_spend": spend, "agents_spend": 0.0, "agent_count": 0, "agents": [],
        }

    def test_without_session_id_uses_latest_session_of_current_project(self):
        self.write_session(self._session("old", "ai-plugins", "2026-12-30T09:00:00Z", 1.0))
        self.write_session(self._session("new", "ai-plugins", "2026-12-30T11:00:00Z", 2.0))
        self.write_session(self._session("other", "elsewhere", "2026-12-30T12:00:00Z", 3.0))
        worktree = self.home / "ai-plugins" / ".claude" / "worktrees" / "wt1"
        worktree.mkdir(parents=True)
        expected = (
            "Session new (ai-plugins)\n"
            "Last prompt  $2.00\n"
            "Main thread  $2.00\n"
            "Session      $2.00\n"
        )
        self.assertEqual(self.run_spend(cwd=worktree), expected)
        self.assertEqual(self.run_spend("${CLAUDE_SESSION_ID}", cwd=worktree), expected)

    def test_without_session_id_and_no_session_for_project(self):
        self.write_session(self._session("other", "elsewhere", "2026-12-30T12:00:00Z", 3.0))
        project = self.home / "ai-plugins"
        project.mkdir()
        self.assertEqual(
            self.run_spend(cwd=project),
            "No spend recorded yet for project ai-plugins.\n",
        )


if __name__ == "__main__":
    unittest.main()
