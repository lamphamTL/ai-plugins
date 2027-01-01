"""Claude Code per-message ledger, tested through the hook command.

Each test runs track-tokens.py as a subprocess with HOME set to a temp folder
holding fake transcripts, feeds a hook payload on stdin, and checks what the
tracker wrote under ~/.claude/token-usage.
"""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

TRACKER = Path(__file__).resolve().parents[1] / "scripts" / "track-tokens.py"
SESSION = "sess-1"
MODEL = "claude-sonnet-4-6"  # $3 in, $15 out, $3.75 5m write, $6 1h write, $0.30 read


def user_line(prompt_id, text="hello", ts="2026-12-30T10:00:00.000Z", uuid=None, tool_result=False):
    content = [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}] if tool_result else text
    line = {
        "type": "user",
        "uuid": uuid or f"u-{prompt_id}-{ts}",
        "timestamp": ts,
        "sessionId": SESSION,
        "message": {"role": "user", "content": content},
    }
    if prompt_id is not None:
        line["promptId"] = prompt_id
    return line


def assistant_line(msg_id, ts="2026-12-30T10:00:05.000Z", model=MODEL, input_tokens=0,
                   output_tokens=0, cache_read=0, cache_5m=0, cache_1h=0, request_id=None,
                   stop_reason="end_turn"):
    return {
        "type": "assistant",
        "uuid": f"a-{msg_id}-{ts}",
        "timestamp": ts,
        "sessionId": SESSION,
        "requestId": request_id or f"req-{msg_id}",
        "message": {
            "id": msg_id,
            "model": model,
            "role": "assistant",
            "content": [{"type": "text", "text": "hi"}],
            "stop_reason": stop_reason,
            "usage": {
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "cache_read_input_tokens": cache_read,
                "cache_creation": {
                    "ephemeral_5m_input_tokens": cache_5m,
                    "ephemeral_1h_input_tokens": cache_1h,
                },
            },
        },
    }


class LedgerHarness(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.project_dir = self.home / ".claude/projects/-work-myproj"
        self.project_dir.mkdir(parents=True)
        self.main = self.project_dir / f"{SESSION}.jsonl"
        self.usage_dir = self.home / ".claude/token-usage"

    # --- fixtures -------------------------------------------------------

    def append(self, path, *lines):
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            for line in lines:
                f.write(json.dumps(line) + "\n")

    def agent_path(self, agent_id):
        return self.project_dir / SESSION / "subagents" / f"agent-{agent_id}.jsonl"

    def write_meta(self, agent_id, agent_type="Explore", description="look around", finished=False,
                   **extra):
        meta = {"agentType": agent_type, "description": description, "finished": finished, **extra}
        path = self.project_dir / SESSION / "subagents" / f"agent-{agent_id}.meta.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(meta))

    def payload(self, event="Stop", **extra):
        p = {
            "hook_event_name": event,
            "session_id": SESSION,
            "transcript_path": str(self.main),
            "cwd": "/work/myproj",
        }
        p.update(extra)
        return p

    def subagent_payload(self, agent_id, agent_type="Explore"):
        return self.payload(
            "SubagentStop",
            agent_id=agent_id,
            agent_type=agent_type,
            agent_transcript_path=str(self.agent_path(agent_id)),
        )

    def env(self):
        return {**os.environ, "HOME": str(self.home), "TOKEN_USAGE_NO_NOTIFY": "1"}

    def spawn(self, payload):
        proc = subprocess.Popen(
            [sys.executable, str(TRACKER), "claude"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env=self.env(), text=True,
        )
        proc.stdin.write(json.dumps(payload))
        proc.stdin.close()
        return proc

    def run_hook(self, payload, check=True):
        proc = self.spawn(payload)
        proc.wait(timeout=30)
        err = proc.stderr.read()
        proc.stdout.close()
        proc.stderr.close()
        if check:
            self.assertEqual(proc.returncode, 0, err)
        return proc.returncode

    # --- readers --------------------------------------------------------

    def entries(self):
        path = self.usage_dir / "usage.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]

    def session_file(self):
        return json.loads((self.usage_dir / "sessions" / f"{SESSION}.json").read_text())


class DeduplicationTests(LedgerHarness):
    def test_stop_records_each_new_message_once(self):
        # msg-1 spans three content-block lines that repeat the same usage.
        line = assistant_line("msg-1", input_tokens=1000, output_tokens=1000)
        self.append(self.main, user_line("p1"), line, line, line)

        self.run_hook(self.payload())

        [entry] = self.entries()
        self.assertEqual(entry["tokens"], {
            "input": 1000, "output": 1000, "cache_write_5m": 0, "cache_write_1h": 0, "cache_read": 0,
        })
        self.assertEqual(entry["cost_usd"], 0.018)  # 1000*3/1M + 1000*15/1M
        self.assertEqual(entry["ts"], "2026-12-30T10:00:05Z")
        self.assertEqual(entry["session_id"], SESSION)
        self.assertEqual(entry["model"], MODEL)
        self.assertEqual(entry["project"], "myproj")
        self.assertIs(entry["isSubAgent"], False)
        self.assertIsNone(entry["agent_id"])
        self.assertIsNone(entry["agent_type"])
        self.assertEqual(entry["prompt_id"], "p1")
        self.assertEqual(entry["session_spend"], 0.018)
        self.assertEqual(entry["agents_spend"], 0)
        self.assertEqual(entry["agent_count"], 0)

    def test_the_latest_line_of_a_message_gives_its_usage(self):
        # Early content-block lines can carry partial output_tokens.
        self.append(self.main, user_line("p1"),
                    assistant_line("msg-1", output_tokens=10, stop_reason=None),
                    assistant_line("msg-1", ts="2026-12-30T10:00:08.000Z", output_tokens=1000))
        self.run_hook(self.payload())
        [entry] = self.entries()
        self.assertEqual(entry["tokens"]["output"], 1000)

    def test_repeated_hook_with_nothing_new_writes_nothing(self):
        self.append(self.main, user_line("p1"), assistant_line("msg-1", output_tokens=1000))
        self.run_hook(self.payload())
        self.run_hook(self.payload())
        self.assertEqual(len(self.entries()), 1)

    def test_next_hook_records_only_messages_added_since(self):
        self.append(self.main, user_line("p1"), assistant_line("msg-1", output_tokens=1000))
        self.run_hook(self.payload())
        self.append(self.main, user_line("p2", ts="2026-12-30T11:00:00.000Z"),
                    assistant_line("msg-2", ts="2026-12-30T11:00:05.000Z", output_tokens=2000))
        self.run_hook(self.payload())

        first, second = self.entries()
        self.assertEqual(second["tokens"]["output"], 2000)
        self.assertEqual(second["cost_usd"], 0.03)
        self.assertEqual(second["prompt_id"], "p2")
        self.assertEqual(second["session_spend"], 0.045)

    def test_messages_without_tokens_write_no_entry(self):
        # Claude Code writes "<synthetic>" assistant messages with zero usage.
        self.append(self.main, user_line("p1"), assistant_line("syn-1", model="<synthetic>"))
        self.run_hook(self.payload())
        self.assertEqual(self.entries(), [])

    def test_one_entry_per_model(self):
        self.append(self.main, user_line("p1"),
                    assistant_line("msg-1", output_tokens=1000),
                    assistant_line("msg-2", ts="2026-12-30T10:00:09.000Z", output_tokens=1000,
                                   model="claude-haiku-4-5"))
        self.run_hook(self.payload())

        by_model = {e["model"]: e for e in self.entries()}
        self.assertEqual(set(by_model), {MODEL, "claude-haiku-4-5"})
        self.assertEqual(by_model["claude-haiku-4-5"]["cost_usd"], 0.005)
        self.assertEqual(by_model["claude-haiku-4-5"]["session_spend"], 0.02)


class PromptTests(LedgerHarness):
    def test_prompt_id_falls_back_to_user_message_that_starts_the_prompt(self):
        # Older transcripts have no promptId; tool results don't start a prompt.
        self.append(self.main,
                    user_line(None, uuid="start-uuid"),
                    assistant_line("msg-1", output_tokens=1000),
                    user_line(None, uuid="tool-uuid", tool_result=True, ts="2026-12-30T10:00:06.000Z"),
                    assistant_line("msg-2", ts="2026-12-30T10:00:07.000Z", output_tokens=1000))
        self.run_hook(self.payload())
        [entry] = self.entries()
        self.assertEqual(entry["prompt_id"], "start-uuid")

    def test_session_file_tracks_last_prompt_spend_separately_from_session_spend(self):
        self.append(self.main, user_line("p1"), assistant_line("msg-1", output_tokens=1000))
        self.run_hook(self.payload())
        self.append(self.main, user_line("p2", ts="2026-12-30T11:00:00.000Z"),
                    assistant_line("msg-2", ts="2026-12-30T11:00:05.000Z", output_tokens=2000),
                    assistant_line("msg-3", ts="2026-12-30T11:00:09.000Z", output_tokens=2000))
        self.run_hook(self.payload())

        s = self.session_file()
        self.assertEqual(s["session_id"], SESSION)
        self.assertEqual(s["prompt_id"], "p2")
        self.assertEqual(s["prompt_spend"], 0.06)
        self.assertEqual(s["main_spend"], 0.075)
        self.assertEqual(s["session_spend"], 0.075)
        self.assertEqual(s["agents_spend"], 0)
        self.assertEqual(s["agent_count"], 0)
        self.assertEqual(s["agents"], [])


    def test_running_totals_follow_message_time_across_interleaved_models(self):
        haiku = "claude-haiku-4-5"  # $5/M out
        self.append(self.main, user_line("p1"),
                    assistant_line("msg-1", ts="2026-12-30T10:00:05.000Z", output_tokens=1000),
                    user_line("p2", ts="2026-12-30T10:00:10.000Z"),
                    assistant_line("msg-2", ts="2026-12-30T10:00:15.000Z", output_tokens=1000,
                                   model=haiku),
                    assistant_line("msg-3", ts="2026-12-30T10:00:20.000Z", output_tokens=1000))
        self.run_hook(self.payload())

        by_model = {e["model"]: e for e in self.entries()}
        self.assertEqual(by_model[haiku]["session_spend"], 0.02)
        self.assertEqual(by_model[MODEL]["session_spend"], 0.035)
        self.assertEqual(self.session_file()["prompt_id"], "p2")
        self.assertEqual(self.session_file()["prompt_spend"], 0.02)


class PromptCacheHitTests(LedgerHarness):
    """The main thread's cache hit over a whole prompt, and when it notifies."""

    def setUp(self):
        super().setUp()
        # A stand-in `osascript` that logs its arguments instead of notifying.
        self.bin_dir = self.home / "bin"
        self.bin_dir.mkdir()
        self.notify_log = self.home / "notifications.log"
        fake = self.bin_dir / "osascript"
        fake.write_text(f'#!/bin/sh\necho "$@" >> "{self.notify_log}"\n')
        fake.chmod(0o755)

    def env(self):
        env = {**super().env(), "PATH": f"{self.bin_dir}:{os.environ.get('PATH', '')}"}
        env.pop("TOKEN_USAGE_NO_NOTIFY")
        return env

    def notifications(self, expect=0):
        # The notification is spawned without waiting; give it a moment to land.
        deadline = time.time() + (5 if expect else 0.5)
        while time.time() < deadline:
            lines = self.notify_log.read_text().splitlines() if self.notify_log.exists() else []
            if len(lines) >= expect and expect:
                return lines
            time.sleep(0.05)
        return self.notify_log.read_text().splitlines() if self.notify_log.exists() else []

    def first_prompt(self):
        self.append(self.main, user_line("p1"),
                    assistant_line("msg-1", input_tokens=500, cache_1h=9500, output_tokens=100))
        self.run_hook(self.payload())

    def test_first_prompt_has_no_hit_rate_and_does_not_notify(self):
        self.first_prompt()
        s = self.session_file()
        self.assertEqual(s["prompt_tokens"], {"input": 500, "cache_read": 0, "cache_write": 9500})
        self.assertIsNone(s["prompt_cache_hit_pct"])
        self.assertEqual(self.notifications(), [])

    def test_hit_rate_covers_the_whole_prompt_across_a_mid_prompt_sub_agent_stop(self):
        self.first_prompt()
        self.write_meta("ag1", finished=True)
        self.append(self.main, user_line("p2", ts="2026-12-30T11:00:00.000Z"),
                    assistant_line("msg-2", ts="2026-12-30T11:00:05.000Z",
                                   cache_read=10_000, cache_5m=10_000))
        self.append(self.agent_path("ag1"), user_line("p2", ts="2026-12-30T11:00:06.000Z"),
                    assistant_line("sub-1", ts="2026-12-30T11:00:07.000Z", input_tokens=50_000))
        self.run_hook(self.subagent_payload("ag1"))
        self.append(self.main, assistant_line("msg-3", ts="2026-12-30T11:00:09.000Z",
                                              cache_read=20_000))
        self.run_hook(self.payload())

        s = self.session_file()
        # Sub-agent input is left out; both main-thread requests count.
        self.assertEqual(s["prompt_tokens"], {"input": 0, "cache_read": 30_000, "cache_write": 10_000})
        self.assertEqual(s["prompt_cache_hit_pct"], 75)

    def test_low_hit_notifies_once_on_the_main_thread_stop_only(self):
        self.first_prompt()
        self.write_meta("ag1", finished=True)
        self.append(self.main, user_line("p2", ts="2026-12-30T11:00:00.000Z"),
                    assistant_line("msg-2", ts="2026-12-30T11:00:05.000Z",
                                   cache_read=5_000, cache_5m=5_000))
        self.append(self.agent_path("ag1"), user_line("p2", ts="2026-12-30T11:00:06.000Z"),
                    assistant_line("sub-1", ts="2026-12-30T11:00:07.000Z", input_tokens=5_000))
        self.run_hook(self.subagent_payload("ag1"))
        self.assertEqual(self.notifications(), [])

        self.run_hook(self.payload())
        [note] = self.notifications(expect=1)
        self.assertIn("Cache hit 50% in myproj", note)

        self.run_hook(self.payload("SessionStart"))
        self.assertEqual(len(self.notifications(expect=1)), 1)

    def test_small_prompt_has_no_hit_rate(self):
        self.first_prompt()
        self.append(self.main, user_line("p2", ts="2026-12-30T11:00:00.000Z"),
                    assistant_line("msg-2", ts="2026-12-30T11:00:05.000Z",
                                   input_tokens=10, cache_read=500))
        self.run_hook(self.payload())
        self.assertIsNone(self.session_file()["prompt_cache_hit_pct"])
        self.assertEqual(self.notifications(), [])


class SubAgentTests(LedgerHarness):
    def test_stop_also_records_sub_agent_messages_so_far(self):
        self.write_meta("ag1", agent_type="Explore", description="find files")
        self.append(self.main, user_line("p1"), assistant_line("msg-1", output_tokens=1000))
        self.append(self.agent_path("ag1"), user_line("p1"),
                    assistant_line("sub-1", ts="2026-12-30T10:00:03.000Z", output_tokens=2000))
        self.run_hook(self.payload())

        agent_entry = next(e for e in self.entries() if e["isSubAgent"])
        self.assertEqual(agent_entry["agent_id"], "ag1")
        self.assertEqual(agent_entry["agent_type"], "Explore")
        self.assertEqual(agent_entry["cost_usd"], 0.03)
        last = self.entries()[-1]
        self.assertEqual(last["session_spend"], 0.045)
        self.assertEqual(last["agents_spend"], 0.03)
        self.assertEqual(last["agent_count"], 1)

        s = self.session_file()
        self.assertEqual(s["prompt_spend"], 0.015)  # sub-agent spend is not prompt spend
        self.assertEqual(s["agents"], [{
            "agent_id": "ag1", "agent_type": "Explore", "description": "find files",
            "model": MODEL, "status": "running", "spend": 0.03,
        }])

    def test_background_agent_finishing_after_stop_is_recorded(self):
        self.write_meta("ag1")
        self.append(self.main, user_line("p1"), assistant_line("msg-1", output_tokens=1000))
        self.append(self.agent_path("ag1"), user_line("p1"),
                    assistant_line("sub-1", ts="2026-12-30T10:00:03.000Z", output_tokens=1000))
        self.run_hook(self.payload())

        # The agent keeps working after the main thread's Stop, then finishes.
        self.append(self.agent_path("ag1"),
                    assistant_line("sub-2", ts="2026-12-30T10:05:00.000Z", output_tokens=4000))
        self.write_meta("ag1", finished=True)
        self.run_hook(self.subagent_payload("ag1"))

        last = self.entries()[-1]
        self.assertEqual(last["agent_id"], "ag1")
        self.assertEqual(last["tokens"]["output"], 4000)
        self.assertEqual(last["cost_usd"], 0.06)
        self.assertEqual(last["agents_spend"], 0.075)
        self.assertEqual(last["session_spend"], 0.09)
        self.assertEqual(last["prompt_id"], "p1")
        self.assertEqual(self.session_file()["agents"][0]["status"], "finished")
        self.assertEqual(len(self.entries()), 3)

    def test_running_agents_unfinished_last_message_waits_until_complete(self):
        self.write_meta("ag1")
        self.append(self.main, user_line("p1"), assistant_line("msg-1", output_tokens=1000))
        self.append(self.agent_path("ag1"), user_line("p1"),
                    assistant_line("sub-1", ts="2026-12-30T10:00:03.000Z", output_tokens=10,
                                   stop_reason=None))
        self.run_hook(self.payload())
        self.assertEqual([e["isSubAgent"] for e in self.entries()], [False])

        self.append(self.agent_path("ag1"),
                    assistant_line("sub-1", ts="2026-12-30T10:00:09.000Z", output_tokens=4000))
        self.write_meta("ag1", finished=True)
        self.run_hook(self.subagent_payload("ag1"))

        last = self.entries()[-1]
        self.assertEqual((last["agent_id"], last["tokens"]["output"]), ("ag1", 4000))
        self.assertEqual(len(self.entries()), 2)

    def test_subagent_stop_with_nothing_new_still_marks_the_agent_finished(self):
        self.write_meta("ag1")
        self.append(self.main, user_line("p1"), assistant_line("msg-1", output_tokens=1000))
        self.append(self.agent_path("ag1"), user_line("p1"),
                    assistant_line("sub-1", output_tokens=1000))
        self.run_hook(self.payload())
        self.run_hook(self.subagent_payload("ag1"))

        self.assertEqual(len(self.entries()), 2)
        self.assertEqual(self.session_file()["agents"][0]["status"], "finished")

    def test_agent_type_from_subagent_stop_is_kept_by_later_hooks(self):
        # No .meta.json: only the agent's own SubagentStop names its type.
        self.append(self.main, user_line("p1"))
        self.append(self.agent_path("ag1"), user_line("p1"),
                    assistant_line("sub-1", output_tokens=1000))
        self.run_hook(self.subagent_payload("ag1", agent_type="Plan"))
        self.append(self.agent_path("ag1"),
                    assistant_line("sub-2", ts="2026-12-30T10:01:00.000Z", output_tokens=1000))
        self.run_hook(self.payload())

        self.assertEqual([e["agent_type"] for e in self.entries()], ["Plan", "Plan"])
        self.assertEqual(self.session_file()["agents"][0]["agent_type"], "Plan")

    def test_a_message_in_two_transcripts_is_recorded_once(self):
        self.write_meta("ag1")
        line = assistant_line("msg-1", output_tokens=1000)
        self.append(self.main, user_line("p1"), line)
        self.append(self.agent_path("ag1"), user_line("p1"), line)
        self.run_hook(self.payload())
        self.assertEqual(sum(e["tokens"]["output"] for e in self.entries()), 1000)

    def test_payload_agent_transcript_is_keyed_like_the_folder_scan(self):
        # The payload names the same file the sub-agent folder scan finds.
        self.append(self.main, user_line("p1"))
        self.append(self.agent_path("ag1"), user_line("p1"),
                    assistant_line("sub-1", output_tokens=1000))
        odd_path = self.project_dir / SESSION / "subagents" / ".." / "subagents" / "agent-ag1.jsonl"
        self.run_hook(self.payload("SubagentStop", agent_id="ag1-x", agent_type="Plan",
                                   agent_transcript_path=str(odd_path)))

        [entry] = self.entries()
        self.assertEqual((entry["agent_id"], entry["agent_type"]), ("ag1", "Plan"))
        [agent] = self.session_file()["agents"]
        self.assertEqual((agent["agent_id"], agent["status"]), ("ag1", "finished"))

    def test_subagent_stop_uses_agent_transcript_path_from_payload(self):
        # A transcript outside the session folder is found only through the payload.
        elsewhere = self.home / "elsewhere" / "agent-ag2.jsonl"
        self.append(self.main, user_line("p1"))
        self.append(elsewhere, user_line("p1"),
                    assistant_line("sub-1", output_tokens=1000))
        payload = self.payload("SubagentStop", agent_id="ag2", agent_type="Plan",
                               agent_transcript_path=str(elsewhere))
        self.run_hook(payload)

        [entry] = self.entries()
        self.assertEqual((entry["agent_id"], entry["agent_type"]), ("ag2", "Plan"))
        self.assertEqual(self.session_file()["agents"][0]["status"], "finished")


class InterruptTests(LedgerHarness):
    def test_interrupt_records_the_interrupted_prompt(self):
        self.append(self.main, user_line("p1"), assistant_line("msg-1", output_tokens=1000))
        self.run_hook(self.payload("Interrupt"))
        [entry] = self.entries()
        self.assertEqual(entry["cost_usd"], 0.015)
        self.assertEqual(entry["prompt_id"], "p1")

    def test_interrupt_hook_is_registered(self):
        config = json.loads((TRACKER.parents[1] / "claude.json").read_text())
        commands = [h["command"] for group in config["hooks"]["Interrupt"] for h in group["hooks"]]
        self.assertTrue(any("track-tokens.py" in c for c in commands))


class MidnightSplitTests(LedgerHarness):
    def test_messages_either_side_of_midnight_utc_get_one_entry_per_day(self):
        self.append(self.main, user_line("p1", ts="2026-12-30T23:59:00.000Z"),
                    assistant_line("msg-1", ts="2026-12-30T23:59:30.000Z", output_tokens=1000),
                    assistant_line("msg-2", ts="2026-12-31T00:00:30.000Z", output_tokens=2000),
                    assistant_line("msg-3", ts="2026-12-31T00:01:00.000Z", output_tokens=2000))
        self.run_hook(self.payload())

        first, second = self.entries()
        self.assertEqual((first["ts"], first["cost_usd"], first["session_spend"]),
                         ("2026-12-30T23:59:30Z", 0.015, 0.015))
        self.assertEqual((second["ts"], second["cost_usd"], second["session_spend"]),
                         ("2026-12-31T00:01:00Z", 0.06, 0.075))


class OldStateMigrationTests(LedgerHarness):
    def write_old_state(self, state):
        self.usage_dir.mkdir(parents=True, exist_ok=True)
        (self.usage_dir / "state.json").write_text(json.dumps(state))

    def test_messages_counted_by_old_cumulative_totals_are_not_recorded_again(self):
        self.write_meta("ag1")
        self.append(self.main, user_line("p1"),
                    assistant_line("msg-1", input_tokens=10, output_tokens=1000),
                    assistant_line("msg-2", output_tokens=1000))
        self.append(self.agent_path("ag1"), user_line("p1"),
                    assistant_line("sub-1", output_tokens=2000))
        # The old tracker had recorded msg-1, msg-2 and sub-1.
        self.write_old_state({
            SESSION: {"input": 10, "output": 2000, "cache_write_5m": 0, "cache_write_1h": 0,
                      "cache_read": 0},
            f"{SESSION}:ag1": {"input": 0, "output": 2000, "cache_write": 0, "cache_read": 0},
        })
        # Written after the last old-format hook.
        self.append(self.main, user_line("p2", ts="2026-12-30T11:00:00.000Z"),
                    assistant_line("msg-3", ts="2026-12-30T11:00:05.000Z", output_tokens=1000))
        self.append(self.agent_path("ag1"),
                    assistant_line("sub-2", ts="2026-12-30T11:00:06.000Z", output_tokens=1000))

        self.run_hook(self.payload())

        entries = self.entries()
        self.assertEqual(sum(e["tokens"]["output"] for e in entries), 2000)
        last = entries[-1]
        # Running totals include what the old tracker had already logged.
        self.assertEqual(last["session_spend"], 0.09003)
        self.assertEqual(last["agents_spend"], 0.045)
        self.assertEqual(last["agent_count"], 1)

        self.run_hook(self.payload())
        self.assertEqual(len(self.entries()), len(entries))

    def test_other_sessions_in_old_state_are_kept_for_their_own_migration(self):
        other = self.project_dir / "sess-2.jsonl"
        self.append(other, user_line("q1"), assistant_line("o-1", output_tokens=1000),
                    assistant_line("o-2", output_tokens=1000))
        self.write_old_state({
            "sess-2": {"input": 0, "output": 1000, "cache_write_5m": 0, "cache_write_1h": 0,
                       "cache_read": 0},
        })
        self.append(self.main, user_line("p1"), assistant_line("msg-1", output_tokens=1000))
        self.run_hook(self.payload())

        self.run_hook({**self.payload(), "session_id": "sess-2", "transcript_path": str(other)})

        [_, other_entry] = self.entries()
        self.assertEqual(other_entry["session_id"], "sess-2")
        self.assertEqual(other_entry["tokens"]["output"], 1000)
        self.assertEqual(other_entry["session_spend"], 0.03)


class SessionStartSweepTests(LedgerHarness):
    def other_payload(self, session_id="sess-new", event="SessionStart"):
        path = self.project_dir / f"{session_id}.jsonl"
        return {**self.payload(event), "session_id": session_id, "transcript_path": str(path)}

    def test_usage_written_after_last_hook_is_recorded_on_next_session_start(self):
        self.append(self.main, user_line("p1"), assistant_line("msg-1", output_tokens=1000))
        self.run_hook(self.payload())
        # Written after the session's last hook; nothing fires for it.
        self.append(self.main, assistant_line("msg-2", ts="2026-12-30T10:01:00.000Z",
                                              output_tokens=2000))

        self.run_hook(self.other_payload())

        first, leftover = self.entries()
        self.assertEqual(leftover["session_id"], SESSION)
        self.assertEqual(leftover["project"], "myproj")
        self.assertEqual(leftover["tokens"]["output"], 2000)
        self.assertEqual(leftover["session_spend"], 0.045)
        self.assertEqual(self.session_file()["session_spend"], 0.045)

    def test_transcripts_not_changed_since_last_sweep_are_not_rescanned(self):
        self.run_hook(self.other_payload("sess-a"))  # first sweep sets the baseline
        stale = self.project_dir / "sess-stale.jsonl"
        self.append(stale, user_line("q1"), assistant_line("s-1", output_tokens=1000))
        hour_ago = time.time() - 3600
        os.utime(stale, (hour_ago, hour_ago))
        fresh = self.project_dir / "sess-fresh.jsonl"
        self.append(fresh, user_line("q1", ts="2026-12-30T12:00:00.000Z"),
                    assistant_line("f-1", ts="2026-12-30T12:00:05.000Z", output_tokens=1000))

        self.run_hook(self.other_payload("sess-b"))

        self.assertEqual([e["session_id"] for e in self.entries()], ["sess-fresh"])

    def test_session_files_older_than_7_days_are_deleted_and_newer_kept(self):
        sessions = self.usage_dir / "sessions"
        sessions.mkdir(parents=True)
        old, recent = sessions / "old.json", sessions / "recent.json"
        for path, age_days in ((old, 7.1), (recent, 6.9)):
            path.write_text("{}")
            t = time.time() - age_days * 86400
            os.utime(path, (t, t))

        self.run_hook(self.other_payload())

        self.assertFalse(old.exists())
        self.assertTrue(recent.exists())

    def age(self, path, days):
        t = time.time() - days * 86400
        os.utime(path, (t, t))

    def state_text(self):
        return (self.usage_dir / "state.json").read_text()

    def test_idle_session_state_is_pruned_and_a_later_resume_is_not_double_counted(self):
        self.write_meta("ag1")
        self.append(self.main, user_line("p1"), assistant_line("msg-1", output_tokens=1000))
        self.append(self.agent_path("ag1"), user_line("p1"),
                    assistant_line("sub-1", output_tokens=1000))
        self.run_hook(self.payload())
        self.age(self.main, 8)
        self.age(self.agent_path("ag1"), 8)

        self.run_hook(self.other_payload())
        self.assertNotIn("msg-1", self.state_text())
        self.assertNotIn("sub-1", self.state_text())

        # The session is resumed: Claude Code appends to the same transcript.
        self.append(self.main, user_line("p2", ts="2026-12-30T11:00:00.000Z"),
                    assistant_line("msg-2", ts="2026-12-30T11:00:05.000Z", output_tokens=2000))
        self.run_hook(self.payload())

        entries = [e for e in self.entries() if e["session_id"] == SESSION]
        self.assertEqual(sum(e["tokens"]["output"] for e in entries), 4000)
        self.assertEqual(entries[-1]["tokens"]["output"], 2000)
        self.assertEqual(entries[-1]["session_spend"], 0.06)
        self.assertEqual(entries[-1]["agents_spend"], 0.015)

    def test_idle_session_whose_recorded_messages_cant_be_found_keeps_its_seen_keys(self):
        # The only recorded messages live in a transcript the prune scan can't see.
        elsewhere = self.home / "elsewhere" / "agent-ag2.jsonl"
        self.append(self.main, user_line("p1"))
        self.append(elsewhere, user_line("p1"), assistant_line("sub-1", output_tokens=1000))
        stop = self.payload("SubagentStop", agent_id="ag2", agent_type="Plan",
                            agent_transcript_path=str(elsewhere))
        self.run_hook(stop)
        self.age(self.main, 8)

        self.run_hook(self.other_payload())
        self.run_hook(stop)

        self.assertEqual(len([e for e in self.entries() if e["session_id"] == SESSION]), 1)

    def test_recently_active_session_state_is_kept(self):
        self.append(self.main, user_line("p1"), assistant_line("msg-1", output_tokens=1000))
        self.run_hook(self.payload())
        self.age(self.main, 6)
        self.run_hook(self.other_payload())
        self.assertIn("msg-1", self.state_text())

    def test_state_of_sessions_whose_transcripts_are_gone_is_dropped(self):
        self.append(self.main, user_line("p1"), assistant_line("msg-1", output_tokens=1000))
        self.run_hook(self.payload())
        self.main.unlink()  # Claude Code deletes old transcripts (cleanupPeriodDays)
        self.run_hook(self.other_payload())
        self.assertNotIn(SESSION, self.state_text())

    def test_session_start_hook_is_registered(self):
        config = json.loads((TRACKER.parents[1] / "claude.json").read_text())
        commands = [h["command"] for group in config["hooks"]["SessionStart"]
                    for h in group["hooks"]]
        self.assertTrue(any("track-tokens.py" in c for c in commands))


class FailureTests(LedgerHarness):
    def test_a_hook_that_fails_to_save_state_logs_nothing_so_a_retry_cannot_double_log(self):
        self.append(self.main, user_line("p1"), assistant_line("msg-1", output_tokens=1000))
        state = self.usage_dir / "state.json"
        state.mkdir(parents=True)  # saving state fails
        self.assertNotEqual(self.run_hook(self.payload(), check=False), 0)
        state.rmdir()

        self.run_hook(self.payload())

        self.assertEqual(len(self.entries()), 1)

    def test_sweep_skips_malformed_lines_and_records_the_rest(self):
        self.append(self.main, user_line("p1"), assistant_line("msg-1", output_tokens=1000))
        self.run_hook(self.payload())  # also sets the sweep baseline
        bad = self.project_dir / "sess-bad.jsonl"
        broken = assistant_line("b-0", output_tokens=1000)
        broken["timestamp"] = 12345
        broken["message"]["model"] = None
        weird = assistant_line("b-1", output_tokens=1000)
        weird["message"]["usage"]["input_tokens"] = "lots"
        self.append(bad, user_line("q1"), broken, weird, "not a dict", [1, 2],
                    {"type": "assistant", "message": {"id": "b-2", "usage": "oops"}},
                    assistant_line("b-3", output_tokens=1000))
        new = self.project_dir / "sess-new.jsonl"

        self.run_hook({**self.payload("SessionStart"), "session_id": "sess-new",
                       "transcript_path": str(new)})
        self.append(bad, assistant_line("b-4", ts="2026-12-30T10:09:00.000Z", output_tokens=1000))
        self.run_hook({**self.payload("SessionStart"), "session_id": "sess-new",
                       "transcript_path": str(new)})

        by_session = {}
        for e in self.entries():
            by_session[e["session_id"]] = by_session.get(e["session_id"], 0) + e["tokens"]["output"]
        self.assertEqual(by_session, {"sess-bad": 4000, SESSION: 1000})


class ParallelHookTests(LedgerHarness):
    def test_parallel_hooks_record_every_message_exactly_once(self):
        lines = [user_line("p1")]
        for i in range(200):
            lines.append(assistant_line(f"msg-{i}", output_tokens=1000))
        self.append(self.main, *lines)
        for agent in ("ag1", "ag2", "ag3"):
            self.write_meta(agent)
            self.append(self.agent_path(agent), user_line("p1"),
                        *[assistant_line(f"{agent}-{i}", output_tokens=1000) for i in range(100)])

        procs = [self.spawn(self.payload())]
        procs += [self.spawn(self.subagent_payload(a)) for a in ("ag1", "ag2", "ag3")]
        procs += [self.spawn(self.payload("Interrupt"))]
        for p in procs:
            p.wait(timeout=60)
            p.stdout.close()
            p.stderr.close()
            self.assertEqual(p.returncode, 0)

        entries = self.entries()
        self.assertEqual(sum(e["tokens"]["output"] for e in entries), 500_000)
        self.assertAlmostEqual(sum(e["cost_usd"] for e in entries), 7.5, places=6)
        self.assertEqual(max(e["session_spend"] for e in entries), 7.5)
        self.assertEqual(self.session_file()["session_spend"], 7.5)
        self.assertEqual(self.session_file()["agent_count"], 3)


if __name__ == "__main__":
    unittest.main()
