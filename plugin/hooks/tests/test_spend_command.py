"""The spend command, tested through each host's UserPromptSubmit hooks.

Each test runs every UserPromptSubmit command registered in the host's hook
config (plugin/hooks/claude.json or codex.json) as a subprocess, with HOME set
to a temp folder holding fake session files and the hook payload on stdin. It
checks the block decision and the exact text shown to the user.
"""
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

PLUGIN = Path(__file__).resolve().parents[2]
ROOT_VAR = {"claude": "CLAUDE_PLUGIN_ROOT", "codex": "PLUGIN_ROOT"}
CONFIG_DIR = {"claude": ".claude", "codex": ".codex"}
COMMAND = {"claude": "/spend", "codex": "$spend"}

NO_AGENTS = {
    "session_id": "sess-1", "project": "ai-plugins",
    "updated": "2026-12-30T10:00:00Z", "prompt_id": "p2",
    "prompt_spend": 0.4213, "main_spend": 3.5, "session_spend": 3.5,
    "agents_spend": 0.0, "agent_count": 0, "agents": [],
}
NO_AGENTS_TEXT = (
    "Session sess-1 (ai-plugins)\n"
    "Last prompt  $0.42\n"
    "Main thread  $3.50\n"
    "Session      $3.50"
)
WITH_AGENTS = {
    "session_id": "sess-2", "project": "ai-plugins",
    "updated": "2026-12-30T10:00:00Z", "prompt_id": "p7",
    "prompt_spend": 1.52, "main_spend": 11.27, "session_spend": 12.37,
    "agents_spend": 1.1, "agent_count": 3,
    "agents": [
        {"agent_id": "a1", "agent_type": "Explore", "description": "find files",
         "model": "claude-sonnet-4-6", "status": "finished", "spend": 0.6},
        {"agent_id": "a2", "agent_type": "general-purpose",
         "description": "write the tests", "model": "claude-opus-4-5",
         "status": "running", "spend": 0.45},
        {"agent_id": "a3", "agent_type": "auto-review", "description": None,
         "model": "gpt-5.5", "status": "finished", "spend": 0.05},
    ],
}
WITH_AGENTS_TEXT = (
    "Session sess-2 (ai-plugins)\n"
    "Last prompt  $1.52\n"
    "Main thread  $11.27\n"
    "Agents (3)   $1.10\n"
    "  Explore          find files       claude-sonnet-4-6  finished  $0.60\n"
    "  general-purpose  write the tests  claude-opus-4-5    running   $0.45 so far\n"
    "  auto-review                       gpt-5.5            finished  $0.05\n"
    "Session      $12.37"
)


class SpendCommand(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.cwd = self.home / "proj"
        self.cwd.mkdir()

    def write_session(self, host, doc):
        sessions = self.home / CONFIG_DIR[host] / "token-usage" / "sessions"
        sessions.mkdir(parents=True, exist_ok=True)
        (sessions / f"{doc['session_id']}.json").write_text(json.dumps(doc))

    def submit(self, host, prompt, session_id="sess-1"):
        """Run the host's UserPromptSubmit commands; return their non-empty JSON outputs."""
        config = json.loads((PLUGIN / "hooks" / f"{host}.json").read_text())
        payload = json.dumps({
            "session_id": session_id, "cwd": str(self.cwd),
            "hook_event_name": "UserPromptSubmit", "prompt": prompt,
        })
        env = {**os.environ, "HOME": str(self.home), ROOT_VAR[host]: str(PLUGIN)}
        outputs = []
        for group in config["hooks"]["UserPromptSubmit"]:
            for hook in group["hooks"]:
                result = subprocess.run(
                    hook["command"], shell=True, input=payload, env=env,
                    cwd=self.cwd, capture_output=True, text=True, timeout=30,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                if result.stdout.strip():
                    outputs.append(json.loads(result.stdout))
        return outputs

    def assert_blocked(self, host, prompt, text, session_id="sess-1"):
        outputs = self.submit(host, prompt, session_id)
        self.assertEqual(len(outputs), 1, outputs)
        out = outputs[0]
        self.assertEqual(out["decision"], "block")
        self.assertEqual(out["reason"], text)

    def test_bare_command_shows_breakdown_without_agents(self):
        self.write_session("claude", NO_AGENTS)
        self.assert_blocked("claude", "/spend", NO_AGENTS_TEXT)

    def test_bare_command_lists_running_and_finished_agents(self):
        self.write_session("claude", WITH_AGENTS)
        self.assert_blocked("claude", "/spend", WITH_AGENTS_TEXT, session_id="sess-2")

    def test_bare_command_with_surrounding_whitespace_and_plugin_prefix(self):
        self.write_session("claude", NO_AGENTS)
        for prompt in ("  /spend \n", "/claude-assistant:spend", " /claude-assistant:spend\t"):
            with self.subTest(prompt=prompt):
                self.assert_blocked("claude", prompt, NO_AGENTS_TEXT)

    def test_command_with_extra_text_shows_only_the_warning(self):
        self.write_session("claude", NO_AGENTS)
        for prompt in ("/spend for the last hour", "/claude-assistant:spend  please\nnow"):
            with self.subTest(prompt=prompt):
                self.assert_blocked(
                    "claude", prompt,
                    "/spend takes no instructions. Type /spend on its own.",
                )

    def test_codex_shows_the_same_breakdown_for_the_same_data(self):
        self.write_session("codex", WITH_AGENTS)
        for prompt in ("$spend", "  $spend\n", "$codex-assistant:spend"):
            with self.subTest(prompt=prompt):
                self.assert_blocked("codex", prompt, WITH_AGENTS_TEXT, session_id="sess-2")
        self.write_session("codex", NO_AGENTS)
        self.assert_blocked("codex", "$spend", NO_AGENTS_TEXT)

    def test_each_host_reads_only_its_own_session_file(self):
        self.write_session("claude", NO_AGENTS)
        self.assert_blocked("codex", "$spend", "No spend recorded yet for this session.")

    def test_codex_command_with_extra_text_shows_only_the_warning(self):
        self.write_session("codex", NO_AGENTS)
        # Codex expands a $skill mention anywhere in the prompt, so any prompt
        # naming the skill is caught, not just one starting with it.
        for prompt in ("$spend  now please", "please $spend", "show $codex-assistant:spend."):
            with self.subTest(prompt=prompt):
                self.assert_blocked(
                    "codex", prompt,
                    "$spend takes no instructions. Type $spend on its own.",
                )

    def test_unrelated_prompts_pass_through(self):
        self.write_session("claude", NO_AGENTS)
        self.write_session("codex", NO_AGENTS)
        prompts = ("how much did I spend today?", "/spending", "spend", "/spend-report",
                   "$spendthrift", "explain the /spend command", "")
        for host in ("claude", "codex"):
            for prompt in prompts:
                with self.subTest(host=host, prompt=prompt):
                    self.assertEqual(self.submit(host, prompt), [])

    def test_git_intent_dispatch_still_runs(self):
        (self.cwd / "static-dispatch.json").write_text(json.dumps(
            {"rule": [{"pattern": "^commit$", "command": "echo committed"}]}))
        self.assertEqual(
            self.submit("codex", "commit"),
            [{"continue": False, "systemMessage": "exited with code 0"}],
        )

    def test_claude_block_message_leaves_out_the_typed_prompt(self):
        self.write_session("claude", NO_AGENTS)
        [out] = self.submit("claude", "/spend")
        self.assertEqual(out["hookSpecificOutput"], {
            "hookEventName": "UserPromptSubmit", "suppressOriginalPrompt": True,
        })

    def test_placeholder_skills_exist_and_the_model_cannot_invoke_them(self):
        fallback = "Reply only: spend hook not active, reinstall the plugin."
        claude_skill = (PLUGIN / "skills" / "spend" / "SKILL.md").read_text()
        self.assertIn("\nname: spend\n", claude_skill)
        self.assertIn("\ndisable-model-invocation: true\n", claude_skill)
        self.assertTrue(claude_skill.rstrip().endswith(fallback))

        manifest = json.loads((PLUGIN / ".codex-plugin" / "plugin.json").read_text())
        codex_dir = PLUGIN / manifest["skills"] / "spend"
        codex_skill = (codex_dir / "SKILL.md").read_text()
        self.assertIn("\nname: spend\n", codex_skill)
        self.assertTrue(codex_skill.rstrip().endswith(fallback))
        self.assertEqual(
            (codex_dir / "agents" / "openai.yaml").read_text(),
            "policy:\n  allow_implicit_invocation: false\n",
        )
        # Codex skills are separate from the Claude-only ones.
        self.assertNotEqual(codex_dir.parent.resolve(), (PLUGIN / "skills").resolve())

    def test_no_session_file(self):
        self.assert_blocked("claude", "/spend", "No spend recorded yet for this session.")
        self.assert_blocked("claude", "/spend", "No spend recorded yet for this session.",
                            session_id="")


if __name__ == "__main__":
    unittest.main()
