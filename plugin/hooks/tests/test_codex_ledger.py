"""Codex per-message ledger, tested through the hook command.

Each test runs track-tokens.py as a subprocess with HOME set to a temp folder
holding fake rollout files, feeds a hook payload on stdin, and checks what the
tracker wrote under ~/.codex/token-usage.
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
SESSION = "01a30000-0000-7000-8000-000000000001"
DAY = "2026/12/30"
# gpt-5.5: 125 credits in, 750 out (reasoning included), 12.5 cached read; 1 credit = $0.04.
MODEL = "gpt-5.5"


def meta_line(thread_id, source="vscode", ts="2026-12-30T10:00:00.000Z", cwd="/work/myproj"):
    thread_source = "user"
    if isinstance(source, dict):
        thread_source = "guardian_review" if "other" in source["subagent"] else "subagent"
    return {
        "timestamp": ts,
        "type": "session_meta",
        "payload": {
            "id": thread_id,
            "session_id": SESSION,
            "timestamp": ts,
            "cwd": cwd,
            "source": source,
            "thread_source": thread_source,
        },
    }


def turn_context_line(turn_id, model=MODEL, ts="2026-12-30T10:00:01.000Z"):
    return {"timestamp": ts, "type": "turn_context",
            "payload": {"turn_id": turn_id, "model": model, "cwd": "/work/myproj"}}


def record_line(response_id, thread_id=SESSION, turn_id="turn-1", root_turn_id=None,
                model=MODEL, ts="2026-12-30T10:00:05.000Z", input_tokens=0, cached=0,
                output_tokens=0, reasoning=0):
    payload = {
        "thread_id": thread_id,
        "turn_id": turn_id,
        "session_id": SESSION,
        "root_turn_id": root_turn_id or turn_id,
        "response_id": response_id,
        "model": model,
        "usage": {
            "input_tokens": input_tokens,
            "cached_input_tokens": cached,
            "cache_write_input_tokens": 0,
            "output_tokens": output_tokens,
            "reasoning_output_tokens": reasoning,
            "total_tokens": input_tokens + output_tokens,
        },
    }
    if model is None:
        del payload["model"]
    return {"timestamp": ts, "type": "token_usage_record", "payload": payload}


def task_line(kind, turn_id="turn-a", ts="2026-12-30T10:00:40.000Z"):
    """A turn lifecycle event: task_started, task_complete or turn_aborted."""
    return {"timestamp": ts, "type": "event_msg", "payload": {"type": kind, "turn_id": turn_id}}


SPAWN = {"subagent": {"thread_spawn": {"parent_thread_id": SESSION, "depth": 1,
                                       "agent_path": "/root/implement", "agent_nickname": "Gauss",
                                       "agent_role": None}}}
GUARDIAN = {"subagent": {"other": "guardian"}}


class CodexHarness(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.day_dir = self.home / ".codex/sessions" / DAY
        self.day_dir.mkdir(parents=True)
        self.usage_dir = self.home / ".codex/token-usage"
        self.main = self.rollout(SESSION)
        self.append(self.main, meta_line(SESSION), turn_context_line("turn-1"))

    # --- fixtures -------------------------------------------------------

    def rollout(self, thread_id, day_dir=None):
        return (day_dir or self.day_dir) / f"rollout-2026-12-30T10-00-00-{thread_id}.jsonl"

    def append(self, path, *lines):
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            for line in lines:
                f.write(json.dumps(line) + "\n")

    def payload(self, event="Stop", **extra):
        p = {
            "hook_event_name": event,
            "session_id": SESSION,
            "transcript_path": str(self.main),
            "cwd": "/work/myproj",
            "model": MODEL,
            "turn_id": "turn-1",
        }
        p.update(extra)
        return p

    def subagent_payload(self, thread_id):
        return self.payload("SubagentStop", agent_id=thread_id, agent_type="default",
                            agent_transcript_path=str(self.rollout(thread_id)))

    def env(self):
        return {**os.environ, "HOME": str(self.home), "TOKEN_USAGE_NO_NOTIFY": "1"}

    def run_hook(self, payload, check=True):
        proc = subprocess.run(
            [sys.executable, str(TRACKER), "codex"], input=json.dumps(payload),
            capture_output=True, env=self.env(), text=True, timeout=30,
        )
        if check:
            self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc.returncode

    def state(self):
        return json.loads((self.usage_dir / "state.json").read_text())

    # --- readers --------------------------------------------------------

    def session_file(self):
        return json.loads((self.usage_dir / "sessions" / f"{SESSION}.json").read_text())

    def entries(self):
        path = self.usage_dir / "usage.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


class MainThreadTests(CodexHarness):
    def test_stop_records_each_response_once_with_running_totals(self):
        # 1M fresh input = 125 credits = $5; 0.1M output = 75 credits = $3.
        self.append(self.main,
                    record_line("resp-1", input_tokens=1_000_000),
                    record_line("resp-2", input_tokens=200_000, cached=200_000,
                                output_tokens=100_000, ts="2026-12-30T10:00:09.000Z"))

        self.run_hook(self.payload())

        entries = self.entries()
        self.assertEqual(len(entries), 1)
        e = entries[0]
        self.assertEqual(e["ts"], "2026-12-30T10:00:09Z")
        self.assertEqual(e["session_id"], SESSION)
        self.assertEqual(e["model"], MODEL)
        self.assertEqual(e["project"], "myproj")
        self.assertEqual(e["tokens"], {"input": 1_000_000, "output": 100_000,
                                       "cache_read": 200_000, "reasoning": 0})
        # 125 + 75 + 2.5 credits
        self.assertEqual(e["credits"], 202.5)
        self.assertEqual(e["cost_usd"], 8.1)
        self.assertFalse(e["isSubAgent"])
        self.assertIsNone(e["agent_id"])
        self.assertEqual(e["prompt_id"], "turn-1")
        self.assertEqual(e["session_spend"], 8.1)
        self.assertEqual(e["agents_spend"], 0)
        self.assertEqual(e["agent_count"], 0)

    def test_reasoning_is_logged_but_charged_only_as_part_of_output(self):
        # output_tokens already includes reasoning_output_tokens: 0.1M out = 75 credits.
        self.append(self.main, record_line("resp-1", output_tokens=100_000, reasoning=40_000))
        self.run_hook(self.payload())
        [entry] = self.entries()
        self.assertEqual(entry["tokens"]["reasoning"], 40_000)
        self.assertEqual(entry["credits"], 75)
        self.assertEqual(entry["cost_usd"], 3.0)

    def test_running_totals_follow_record_time_across_interleaved_models(self):
        # 0.1M output: gpt-5.5 = 75 credits = $3; gpt-5.4 = 37.5 credits = $1.5.
        self.append(self.main,
                    record_line("resp-1", turn_id="turn-1", ts="2026-12-30T10:00:05.000Z",
                                output_tokens=100_000),
                    record_line("resp-2", turn_id="turn-2", model="gpt-5.4",
                                ts="2026-12-30T10:00:15.000Z", output_tokens=100_000),
                    record_line("resp-3", turn_id="turn-2", ts="2026-12-30T10:00:20.000Z",
                                output_tokens=100_000))
        self.run_hook(self.payload())

        by_model = {e["model"]: e for e in self.entries()}
        self.assertEqual(by_model["gpt-5.4"]["session_spend"], 4.5)
        self.assertEqual(by_model[MODEL]["session_spend"], 7.5)
        sess = self.state()["sessions"][SESSION]
        self.assertEqual((sess["prompt_id"], sess["prompt_spend"]), ("turn-2", 4.5))

    def test_repeated_hook_records_nothing_new(self):
        self.append(self.main, record_line("resp-1", input_tokens=1_000_000))
        self.run_hook(self.payload())
        self.run_hook(self.payload())
        self.run_hook(self.payload("Interrupt"))
        self.assertEqual(len(self.entries()), 1)

    def test_later_hook_records_only_new_responses(self):
        self.append(self.main, record_line("resp-1", input_tokens=1_000_000))
        self.run_hook(self.payload())
        self.append(self.main, turn_context_line("turn-2"),
                    record_line("resp-2", turn_id="turn-2", output_tokens=100_000,
                                ts="2026-12-30T10:05:00.000Z"))
        self.run_hook(self.payload(turn_id="turn-2"))

        second = self.entries()[1]
        self.assertEqual(second["tokens"]["output"], 100_000)
        self.assertEqual(second["cost_usd"], 3.0)
        self.assertEqual(second["prompt_id"], "turn-2")
        self.assertEqual(second["session_spend"], 8.0)

    def test_null_model_is_priced_with_the_turn_context_model(self):
        self.append(self.main, turn_context_line("turn-2", model="gpt-5.4"),
                    record_line("resp-1", turn_id="turn-2", model=None, input_tokens=1_000_000))
        self.run_hook(self.payload())
        e = self.entries()[0]
        self.assertEqual(e["model"], "gpt-5.4")
        self.assertEqual(e["cost_usd"], 2.5)  # 62.5 credits

    def test_missing_transcript_path_finds_rollout_by_session_id(self):
        self.append(self.main, record_line("resp-1", input_tokens=1_000_000))
        self.run_hook(self.payload(transcript_path=None))
        self.assertEqual(len(self.entries()), 1)

    def test_no_records_writes_nothing(self):
        self.run_hook(self.payload())
        self.assertEqual(self.entries(), [])


class SubAgentTests(CodexHarness):
    def test_agent_type_from_subagent_stop_is_kept_by_later_hooks(self):
        # The thread's own meta names no type; only its SubagentStop does.
        agent = "01a30000-0000-7000-8000-0000000000a2"
        self.append(self.rollout(agent), meta_line(agent),
                    record_line("resp-a1", thread_id=agent, output_tokens=100_000))
        self.run_hook(self.subagent_payload(agent))
        self.append(self.rollout(agent),
                    record_line("resp-a2", thread_id=agent, output_tokens=100_000,
                                ts="2026-12-30T10:01:00.000Z"))
        self.run_hook(self.payload())

        self.assertEqual([e["agent_type"] for e in self.entries()], ["default", "default"])
        self.assertEqual(self.state()["sessions"][SESSION]["agents"][agent]["agent_type"],
                         "default")

    def test_main_sub_agent_and_auto_review_recorded_once_each(self):
        agent, guard = "01a30000-0000-7000-8000-0000000000a1", "01a30000-0000-7000-8000-0000000000b1"
        self.append(self.main, record_line("resp-main", input_tokens=1_000_000))
        self.append(self.rollout(agent), meta_line(agent, SPAWN), turn_context_line("turn-a"),
                    record_line("resp-agent", thread_id=agent, turn_id="turn-a",
                                root_turn_id="turn-1", output_tokens=100_000,
                                ts="2026-12-30T10:00:20.000Z"))
        self.append(self.rollout(guard), meta_line(guard, GUARDIAN),
                    turn_context_line("turn-g", model="codex-auto-review"),
                    record_line("resp-guard", thread_id=guard, turn_id="turn-g",
                                root_turn_id="turn-1", model="codex-auto-review",
                                input_tokens=1_000_000, ts="2026-12-30T10:00:30.000Z"))

        self.run_hook(self.subagent_payload(agent))
        self.run_hook(self.payload())
        self.run_hook(self.subagent_payload(agent))

        entries = self.entries()
        self.assertEqual(len(entries), 3)
        by_agent = {e["agent_id"]: e for e in entries}

        main = by_agent[None]
        self.assertFalse(main["isSubAgent"])
        self.assertEqual(main["cost_usd"], 5.0)

        sub = by_agent[agent]
        self.assertTrue(sub["isSubAgent"])
        self.assertEqual(sub["agent_type"], "Gauss")
        self.assertEqual(sub["cost_usd"], 3.0)
        self.assertEqual(sub["prompt_id"], "turn-1")

        review = by_agent[guard]
        self.assertTrue(review["isSubAgent"])
        self.assertEqual(review["agent_type"], "auto-review")
        self.assertEqual(review["model"], "codex-auto-review")
        self.assertEqual(review["cost_usd"], 1.75)  # 43.75 credits

        last = entries[-1]
        self.assertEqual(last["ts"], "2026-12-30T10:00:30Z")
        self.assertEqual(last["session_spend"], 9.75)
        self.assertEqual(last["agents_spend"], 4.75)
        self.assertEqual(last["agent_count"], 2)

    def test_parallel_hooks_record_each_response_exactly_once(self):
        agent = "01a30000-0000-7000-8000-0000000000a3"
        self.append(self.main, *[record_line(f"resp-m{i}", input_tokens=100_000) for i in range(5)])
        self.append(self.rollout(agent), meta_line(agent, SPAWN),
                    *[record_line(f"resp-a{i}", thread_id=agent, output_tokens=10_000)
                      for i in range(5)])
        payloads = [self.payload(), self.subagent_payload(agent)] * 3
        procs = [subprocess.Popen([sys.executable, str(TRACKER), "codex"], stdin=subprocess.PIPE,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                  env=self.env(), text=True) for _ in payloads]
        for proc, payload in zip(procs, payloads):
            proc.stdin.write(json.dumps(payload))
            proc.stdin.close()
        for proc in procs:
            self.assertEqual(proc.wait(timeout=30), 0)

        entries = self.entries()
        # 5 x 12.5 credits main ($2.50) + 5 x 7.5 credits agent ($1.50)
        self.assertEqual(round(sum(e["cost_usd"] for e in entries), 6), 4.0)
        self.assertEqual(max(e["session_spend"] for e in entries), 4.0)

    def test_sub_agent_in_a_later_day_folder_is_found(self):
        agent = "01a30000-0000-7000-8000-0000000000a2"
        later = self.home / ".codex/sessions/2026/12/31"
        self.append(self.rollout(agent, later), meta_line(agent, SPAWN),
                    turn_context_line("turn-a"),
                    record_line("resp-agent", thread_id=agent, turn_id="turn-a",
                                output_tokens=100_000, ts="2026-12-31T00:10:00.000Z"))
        self.run_hook(self.payload())
        e = self.entries()[0]
        self.assertEqual(e["agent_id"], agent)
        self.assertEqual(e["ts"], "2026-12-31T00:10:00Z")

    def test_other_sessions_rollouts_are_ignored(self):
        other = "01a30000-0000-7000-8000-0000000000c1"
        line = meta_line(other)
        line["payload"]["session_id"] = other
        self.append(self.rollout(other), line,
                    record_line("resp-other", thread_id=other, input_tokens=1_000_000))
        self.run_hook(self.payload())
        self.assertEqual(self.entries(), [])


class SessionFileTests(CodexHarness):
    AGENT = "01a30000-0000-7000-8000-0000000000a1"
    GUARD = "01a30000-0000-7000-8000-0000000000b1"

    def spend_everywhere(self):
        self.append(self.main, record_line("resp-main", input_tokens=1_000_000))
        self.append(self.rollout(self.AGENT), meta_line(self.AGENT, SPAWN),
                    turn_context_line("turn-a"), task_line("task_started"),
                    record_line("resp-agent", thread_id=self.AGENT, turn_id="turn-a",
                                root_turn_id="turn-1", output_tokens=100_000,
                                ts="2026-12-30T10:00:20.000Z"))
        self.append(self.rollout(self.GUARD), meta_line(self.GUARD, GUARDIAN),
                    turn_context_line("turn-g", model="codex-auto-review"),
                    task_line("task_started", "turn-g"),
                    record_line("resp-guard", thread_id=self.GUARD, turn_id="turn-g",
                                root_turn_id="turn-1", model="codex-auto-review",
                                input_tokens=1_000_000, ts="2026-12-30T10:00:30.000Z"))

    def test_session_file_has_the_claude_shape_after_main_sub_agent_and_auto_review_spend(self):
        self.spend_everywhere()
        self.run_hook(self.payload())

        s = self.session_file()
        self.assertIsInstance(s.pop("updated"), str)
        self.assertEqual(s, {
            "session_id": SESSION,
            "project": "myproj",
            "prompt_id": "turn-1",
            "prompt_spend": 5.0,
            "prompt_tokens": {"input": 1_000_000, "cache_read": 0, "cache_write": 0},
            "prompt_cache_hit_pct": None,  # the session's first prompt
            "main_spend": 5.0,
            "session_spend": 9.75,
            "agents_spend": 4.75,
            "agent_count": 2,
            "agents": [
                {"agent_id": self.AGENT, "agent_type": "Gauss", "description": "/root/implement",
                 "model": MODEL, "status": "running", "spend": 3.0},
                {"agent_id": self.GUARD, "agent_type": "auto-review", "description": None,
                 "model": "codex-auto-review", "status": "running", "spend": 1.75},
            ],
        })

    def test_prompt_cache_hit_adds_up_the_main_thread_over_the_prompt(self):
        self.append(self.main, record_line("resp-1", input_tokens=10_000))
        self.run_hook(self.payload())
        self.append(self.main, turn_context_line("turn-2", ts="2026-12-30T11:00:00.000Z"),
                    record_line("resp-2", turn_id="turn-2", ts="2026-12-30T11:00:05.000Z",
                                input_tokens=10_000, cached=9_000),
                    record_line("resp-3", turn_id="turn-2", ts="2026-12-30T11:00:09.000Z",
                                input_tokens=10_000, cached=5_000))
        self.run_hook(self.payload(turn_id="turn-2"))

        s = self.session_file()
        self.assertEqual(s["prompt_id"], "turn-2")
        self.assertEqual(s["prompt_tokens"], {"input": 6_000, "cache_read": 14_000, "cache_write": 0})
        self.assertEqual(s["prompt_cache_hit_pct"], 70)

    def statuses(self):
        return {a["agent_id"]: a["status"] for a in self.session_file()["agents"]}

    def test_agent_is_running_until_its_subagent_stop(self):
        self.spend_everywhere()
        self.run_hook(self.payload())
        self.assertEqual(self.statuses()[self.AGENT], "running")

        self.run_hook(self.subagent_payload(self.AGENT))
        self.assertEqual(self.statuses()[self.AGENT], "finished")
        # A later hook keeps it finished, though nothing new was recorded.
        self.run_hook(self.payload())
        self.assertEqual(self.statuses()[self.AGENT], "finished")
        self.assertEqual(self.statuses()[self.GUARD], "running")

    def test_agent_is_finished_once_its_rollout_shows_the_task_ended(self):
        self.spend_everywhere()
        self.run_hook(self.payload())
        self.append(self.rollout(self.GUARD), task_line("task_complete", "turn-g"))
        self.append(self.rollout(self.AGENT), task_line("turn_aborted"))
        self.run_hook(self.payload())
        self.assertEqual(self.statuses(), {self.AGENT: "finished", self.GUARD: "finished"})

        # Auto-review threads are reused: a new task makes it running again.
        self.append(self.rollout(self.GUARD), task_line("task_started", "turn-g2",
                                                        ts="2026-12-30T10:01:00.000Z"))
        self.run_hook(self.payload())
        self.assertEqual(self.statuses()[self.GUARD], "running")


class FailureTests(CodexHarness):
    def test_a_hook_that_fails_to_save_state_logs_nothing_so_a_retry_cannot_double_log(self):
        self.append(self.main, record_line("resp-1", input_tokens=1_000_000))
        state = self.usage_dir / "state.json"
        state.mkdir(parents=True)  # saving state fails
        self.assertNotEqual(self.run_hook(self.payload(), check=False), 0)
        state.rmdir()

        self.run_hook(self.payload())

        self.assertEqual(len(self.entries()), 1)

    def test_malformed_lines_are_skipped_and_the_rest_recorded(self):
        broken = record_line("resp-0", output_tokens=100_000)
        broken["timestamp"] = 12345
        broken["payload"]["model"] = 7
        weird = record_line("resp-1", output_tokens=100_000)
        weird["payload"]["usage"]["input_tokens"] = "lots"
        self.append(self.main, broken, weird, "not a dict",
                    {"type": "token_usage_record", "payload": {"response_id": "r", "usage": 3}},
                    {"type": "turn_context", "payload": "oops"},
                    record_line("resp-2", output_tokens=100_000))
        self.run_hook(self.payload())
        self.assertEqual(sum(e["tokens"]["output"] for e in self.entries()), 300_000)


class UpgradeTests(CodexHarness):
    def test_old_cumulative_state_marks_counted_responses_seen(self):
        self.append(self.main,
                    record_line("resp-1", input_tokens=1_000, cached=400, output_tokens=100),
                    record_line("resp-2", input_tokens=2_000, cached=1_000, output_tokens=200,
                                ts="2026-12-30T10:00:10.000Z"))
        self.usage_dir.mkdir(parents=True)
        (self.usage_dir / "state.json").write_text(json.dumps(
            {SESSION: {"input": 1_000, "output": 100, "cached": 400, "reasoning": 0}}))
        self.append(self.main, record_line("resp-3", output_tokens=100_000,
                                           ts="2026-12-30T10:00:20.000Z"))

        self.run_hook(self.payload())

        entries = self.entries()
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["tokens"]["output"], 100_200)
        self.run_hook(self.payload())
        self.assertEqual(len(self.entries()), 1)


class SessionStartTests(CodexHarness):
    def start_other_session(self):
        other = "01a30000-0000-7000-8000-0000000000d2"
        path = self.rollout(other)
        if not path.exists():
            line = meta_line(other)
            line["payload"]["session_id"] = other
            self.append(path, line)
        self.run_hook(self.payload("SessionStart", session_id=other, transcript_path=str(path),
                                   source="startup"))

    def age(self, path, days):
        t = time.time() - days * 86400
        os.utime(path, (t, t))

    def test_idle_session_state_is_pruned_and_a_later_resume_is_not_double_counted(self):
        agent = "01a30000-0000-7000-8000-0000000000a3"
        self.append(self.main, record_line("resp-1", input_tokens=1_000_000))
        self.append(self.rollout(agent), meta_line(agent, SPAWN),
                    record_line("resp-a1", thread_id=agent, input_tokens=1_000_000))
        self.run_hook(self.payload())
        self.age(self.main, 8)
        self.age(self.rollout(agent), 8)

        self.start_other_session()
        state_text = (self.usage_dir / "state.json").read_text()
        self.assertNotIn("resp-1", state_text)
        self.assertNotIn("resp-a1", state_text)

        # Resumed: Codex appends to the same rollout.
        self.append(self.main, record_line("resp-2", ts="2026-12-30T11:00:00.000Z",
                                           output_tokens=100_000))
        self.run_hook(self.payload())

        entries = [e for e in self.entries() if e["session_id"] == SESSION]
        self.assertEqual(len(entries), 3)
        self.assertEqual(entries[-1]["tokens"]["output"], 100_000)
        self.assertEqual(entries[-1]["session_spend"], 13.0)

    def test_recently_active_session_state_is_kept(self):
        self.append(self.main, record_line("resp-1", input_tokens=1_000_000))
        self.run_hook(self.payload())
        self.age(self.main, 6)
        self.start_other_session()
        self.assertIn("resp-1", (self.usage_dir / "state.json").read_text())

    def test_state_of_sessions_whose_rollouts_are_gone_is_dropped(self):
        self.append(self.main, record_line("resp-1", input_tokens=1_000_000))
        self.run_hook(self.payload())
        self.main.unlink()
        self.start_other_session()
        self.assertNotIn(SESSION, self.state()["sessions"])

    def test_session_files_older_than_7_days_are_deleted_and_newer_kept(self):
        sessions = self.usage_dir / "sessions"
        sessions.mkdir(parents=True)
        old, recent = sessions / "old.json", sessions / "recent.json"
        for path, age_days in ((old, 7.1), (recent, 6.9)):
            path.write_text("{}")
            self.age(path, age_days)

        self.start_other_session()

        self.assertFalse(old.exists())
        self.assertTrue(recent.exists())

    def test_session_start_sweeps_leftovers_from_other_sessions(self):
        # Establish the sweep baseline, then leave unrecorded spend in a session.
        self.run_hook(self.payload())
        self.append(self.main, record_line("resp-1", input_tokens=1_000_000))

        new_session = "01a30000-0000-7000-8000-0000000000d1"
        new_main = self.rollout(new_session)
        line = meta_line(new_session)
        line["payload"]["session_id"] = new_session
        self.append(new_main, line)
        self.run_hook(self.payload("SessionStart", session_id=new_session,
                                   transcript_path=str(new_main), source="startup"))

        entries = self.entries()
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["session_id"], SESSION)
        self.assertEqual(entries[0]["cost_usd"], 5.0)


if __name__ == "__main__":
    unittest.main()
