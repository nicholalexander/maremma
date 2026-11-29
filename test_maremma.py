"""Tests for maremma. Run: python3 -m unittest discover -s ~/work/maremma"""

import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import maremma as hw  # noqa: E402


def rec(kind, content, **extra):
    base = {"type": kind, "message": {"role": kind, "content": content},
            "timestamp": "2026-11-28T21:00:00.000Z"}
    if kind == "assistant":
        base["message"].update(model="claude-opus-5-5", usage={
            "input_tokens": 2, "cache_creation_input_tokens": 1000,
            "cache_read_input_tokens": 200000, "output_tokens": 50})
    base.update(extra)
    return base


def write_jsonl(path, records, mode="w"):
    with open(path, mode) as f:
        for r in records:
            f.write(json.dumps(r, separators=(",", ":")) + "\n")


class TextTests(unittest.TestCase):
    def test_clip_respects_display_width(self):
        self.assertEqual(hw.clip("hello", 10), "hello")
        self.assertEqual(hw.clip("hello world", 6), "hello…")
        self.assertEqual(hw.clip("anything", 0), "")
        clipped = hw.clip("日本語のテキスト", 7)
        self.assertLessEqual(hw.display_width(clipped), 7)
        self.assertTrue(clipped.endswith("…"))

    def test_fmt_duration(self):
        self.assertEqual(hw.fmt_duration(None), "—")
        self.assertEqual(hw.fmt_duration(42), "42s")
        self.assertEqual(hw.fmt_duration(14 * 60 + 5), "14m")
        self.assertEqual(hw.fmt_duration(3600 + 8 * 60), "1h08")
        self.assertEqual(hw.fmt_duration(3 * 86400), "3d")

    def test_fmt_tokens(self):
        self.assertEqual(hw.fmt_tokens(None), "")
        self.assertEqual(hw.fmt_tokens(950), "950")
        self.assertEqual(hw.fmt_tokens(219523), "220k")
        self.assertEqual(hw.fmt_tokens(1_250_000), "1.2M")

    def test_summarize_tool(self):
        self.assertEqual(hw.summarize_tool("Write", {"file_path": "/a/b/verbs.rs"}),
                         "Write verbs.rs")
        self.assertEqual(hw.summarize_tool("Bash", {"command": "cargo test", "description": "Run tests"}),
                         "Bash: Run tests")
        self.assertEqual(hw.summarize_tool("Bash", {"command": "cargo\ntest"}), "Bash: cargo test")
        self.assertEqual(hw.summarize_tool("AskUserQuestion", {"questions": [{"question": "Which db?"}]}),
                         "asks: Which db?")
        self.assertEqual(hw.summarize_tool("mcp__fal__run_model", {}), "fal:run_model")
        self.assertEqual(hw.summarize_tool("Mystery", None), "Mystery")

    def test_snippet_takes_first_meaningful_line(self):
        self.assertEqual(hw.snippet("\n\n## **Done** with `x`\nmore"), "Done with x")

    def test_is_human_prompt(self):
        self.assertTrue(hw.is_human_prompt("merge it to main"))
        self.assertFalse(hw.is_human_prompt("<command-name>/model</command-name>"))
        self.assertFalse(hw.is_human_prompt("Another Claude session sent a message: <x>"))
        self.assertFalse(hw.is_human_prompt("  "))

    def test_tidy_prompt_summarizes_agent_messages(self):
        raw = ('Another Claude session sent a message: <teammate-message teammate_id="sound-mix" '
               'color="pink" summary="Mix lane report">body</teammate-message>')
        self.assertEqual(hw.tidy_prompt(raw), "✉ sound-mix: Mix lane report")
        self.assertEqual(hw.tidy_prompt('<agent-message from="stream-c">\nblocked on x</agent-message>'),
                         "✉ stream-c: blocked on x")
        self.assertEqual(hw.tidy_prompt("fix  the\nbug"), "fix the bug")
        notice = ('Another Claude session sent a message: <teammate-message teammate_id="lane-shore">'
                  ' {"type":"idle_notification","from":"lane-shore"}</teammate-message>')
        self.assertEqual(hw.tidy_prompt(notice), "✉ lane-shore: idle notification")

    def test_short_model(self):
        self.assertEqual(hw._short_model("claude-opus-5-5"), "opus-5.5")
        self.assertEqual(hw._short_model("claude-haiku-4-5-20251001"), "haiku-4.5")
        self.assertEqual(hw._short_model(None), "")


class TranscriptTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = os.path.join(self.dir.name, "abc.jsonl")

    def test_reads_prompt_tool_and_usage_then_appends(self):
        write_jsonl(self.path, [
            {"type": "last-prompt", "lastPrompt": "build the linter"},
            rec("user", "build the linter"),
            rec("assistant", [{"type": "text", "text": "On it."},
                              {"type": "tool_use", "id": "t1", "name": "Bash",
                               "input": {"command": "cargo build"}}]),
        ])
        t = hw.Transcript(self.path)
        t.poll()
        self.assertEqual(t.last_prompt, "build the linter")
        self.assertEqual(t.model, "claude-opus-5-5")
        self.assertEqual(t.ctx_tokens, 201002)
        self.assertEqual(t.event, ("tool", "Bash: cargo build"))
        self.assertEqual(t.last_text, "On it.")
        self.assertEqual(list(t.pending.values()), ["Bash: cargo build"])
        self.assertIsNotNone(t.turn_start)

        write_jsonl(self.path, [
            rec("user", [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]),
            rec("assistant", [{"type": "text", "text": "Build passed."}]),
        ], mode="a")
        t.poll()
        self.assertEqual(t.pending, {})
        self.assertEqual(t.event, ("text", "Build passed."))

    def test_tool_result_does_not_restart_the_turn(self):
        write_jsonl(self.path, [
            rec("user", "go", timestamp="2026-11-28T21:00:00.000Z"),
            rec("assistant", [{"type": "tool_use", "id": "t1", "name": "Read",
                               "input": {"file_path": "/x/a.py"}}]),
            rec("user", [{"type": "tool_result", "tool_use_id": "t1", "content": "x"}],
                timestamp="2026-11-28T21:30:00.000Z"),
        ])
        t = hw.Transcript(self.path)
        t.poll()
        self.assertEqual(t.turn_start, hw.parse_ts("2026-11-28T21:00:00.000Z"))

    def test_turn_end_is_tracked_and_cleared_by_new_work(self):
        done = rec("assistant", [{"type": "text", "text": "Waiting on the agents."}],
                   timestamp="2026-11-28T21:14:18.000Z")
        done["message"]["stop_reason"] = "end_turn"
        write_jsonl(self.path, [rec("user", "go"), done])
        t = hw.Transcript(self.path)
        t.poll()
        self.assertEqual(t.turn_end, hw.parse_ts("2026-11-28T21:14:18.000Z"))
        write_jsonl(self.path, [rec("user", "<task-notification>done</task-notification>")], mode="a")
        t.poll()
        self.assertIsNone(t.turn_end)

    def test_human_prompt_wins_over_agent_messages_and_sees_queued_input(self):
        write_jsonl(self.path, [
            rec("user", "build the game"),
            rec("user", 'Another Claude session sent a message: <teammate-message teammate_id="x">hi'),
            {"type": "last-prompt", "lastPrompt": "Another Claude session sent a message: <t>"},
            rec("assistant", [{"type": "text", "text": "ok"}]),
        ])
        t = hw.Transcript(self.path)
        t.poll()
        self.assertEqual(t.human_prompt, "build the game")
        write_jsonl(self.path, [
            {"type": "queue-operation", "operation": "enqueue", "content": "<task-notification>x"},
            {"type": "queue-operation", "operation": "enqueue", "content": "merge it to main"},
            {"type": "queue-operation", "operation": "remove", "content": "merge it to main"},
        ], mode="a")
        t.poll()
        self.assertEqual(t.human_prompt, "merge it to main")

    def test_partial_trailing_line_is_held_until_complete(self):
        write_jsonl(self.path, [rec("user", "go")])
        line = json.dumps(rec("assistant", [{"type": "text", "text": "Half written"}]))
        with open(self.path, "a") as f:
            f.write(line[:40])
        t = hw.Transcript(self.path)
        t.poll()
        self.assertIsNone(t.last_text)
        with open(self.path, "a") as f:
            f.write(line[40:] + "\n")
        t.poll()
        self.assertEqual(t.last_text, "Half written")

    def test_tail_widens_past_large_records_to_find_the_prompt(self):
        filler = {"type": "attachment", "blob": "x" * 4000}
        write_jsonl(self.path, [rec("user", "the original prompt")] + [filler] * 30 + [
            rec("assistant", [{"type": "text", "text": "Latest."}])])
        original = hw.INITIAL_TAIL
        hw.INITIAL_TAIL = 2048
        self.addCleanup(setattr, hw, "INITIAL_TAIL", original)
        t = hw.Transcript(self.path)
        t.poll()
        self.assertEqual(t.last_text, "Latest.")
        self.assertIsNotNone(t.turn_start)
        self.assertEqual(t.offset, os.path.getsize(self.path))

    def test_tail_widens_to_find_the_last_human_prompt(self):
        filler = {"type": "attachment", "blob": "x" * 4000}
        agent_msg = rec("user", 'Another Claude session sent a message: <teammate-message '
                                'teammate_id="a">hi</teammate-message>')
        write_jsonl(self.path, [rec("user", "merge it to main")] + [filler] * 30 + [
            agent_msg, rec("assistant", [{"type": "text", "text": "Latest."}])])
        original = hw.INITIAL_TAIL
        hw.INITIAL_TAIL = 2048
        self.addCleanup(setattr, hw, "INITIAL_TAIL", original)
        t = hw.Transcript(self.path)
        t.poll()
        self.assertEqual(t.human_prompt, "merge it to main")

    def test_garbage_and_truncation_are_survived(self):
        with open(self.path, "w") as f:
            f.write("not json\n[1,2]\n" + json.dumps({"type": "assistant", "message": "odd"}) + "\n")
        write_jsonl(self.path, [rec("assistant", [{"type": "text", "text": "Fine."}])], mode="a")
        t = hw.Transcript(self.path)
        t.poll()
        self.assertEqual(t.last_text, "Fine.")
        write_jsonl(self.path, [rec("assistant", [{"type": "text", "text": "New file."}])])
        t.poll()
        self.assertEqual(t.last_text, "New file.")

    def test_missing_file_is_harmless(self):
        t = hw.Transcript(os.path.join(self.dir.name, "nope.jsonl"))
        t.poll()
        self.assertIsNone(t.mtime)


class SubagentTests(unittest.TestCase):
    def test_only_unfinished_recent_subagents_are_live(self):
        with tempfile.TemporaryDirectory() as d:
            sub = os.path.join(d, "sess", "subagents")
            os.makedirs(sub)
            now = 1_000_000.0
            for name, meta, age in (
                    ("a", {"name": "stream-a"}, 5),
                    ("b", {"description": "Plan it", "finished": True}, 5),
                    ("c", {"name": "abandoned"}, hw.SUBAGENT_STALE_S + 60),
                    ("d", {"name": "stream-d"}, 90)):
                with open(os.path.join(sub, f"agent-{name}.meta.json"), "w") as f:
                    json.dump(meta, f)
                log = os.path.join(sub, f"agent-{name}.jsonl")
                open(log, "w").close()
                os.utime(log, (now - age, now - age))
            subs = hw.Subagents(os.path.join(d, "sess.jsonl"))
            subs.scan(now)
            self.assertEqual([n for n, _ in subs.live], ["stream-a", "stream-d"])

    def test_missing_directory(self):
        subs = hw.Subagents("/nonexistent/sess.jsonl")
        subs.scan(0)
        self.assertEqual(subs.live, [])


def agent(status="working", n_details=3, **kw):
    row = {"status": status, "title": "A fairly long session title " * 3, "tag": "name p1",
           "elapsed": 125, "quiet": None, "ctx": "219k", "model": "opus-5.5",
           "details": [("⚙", "detail text " * 20, "")] * n_details}
    row.update(kw)
    return row


def model_of(*workspaces):
    return {"version": "0.9.1", "workspaces": [
        {"label": label, "focused": i == 0, "tabs": 2, "shells": 3, "agents": agents}
        for i, (label, agents) in enumerate(workspaces)]}


def plain(frame):
    return hw.render(frame, color=False)


class LayoutTests(unittest.TestCase):
    def test_allocate_prefers_urgent_agents(self):
        agents = [agent("idle"), agent("working"), agent("blocked")]
        self.assertEqual(hw.allocate(agents, 2), [0, 1, 1])
        self.assertEqual(hw.allocate(agents, 4), [1, 1, 2])
        self.assertEqual(hw.allocate(agents, 99), [3, 3, 3])
        self.assertEqual(hw.allocate(agents, -5), [0, 0, 0])

    def test_frame_always_fits_the_pane(self):
        m = model_of(("alpha", [agent(), agent("blocked", quiet=400)]),
                     ("beta", [agent("done"), agent("idle")]), ("empty", []))
        for width, height in ((72, 21), (40, 8), (20, 4), (145, 45), (72, 6)):
            lines = plain(hw.build_frame(m, width, height, 0, tick=3, latency=0.02))
            self.assertEqual(len(lines), height, (width, height))
            for line in lines:
                self.assertLessEqual(hw.display_width(line), width, (width, height, line))

    def test_every_agent_shows_when_there_is_room(self):
        m = model_of(("alpha", [agent(title="first one"), agent("done", title="second one")]),
                     ("beta", [agent("idle", title="third one")]))
        text = "\n".join(plain(hw.build_frame(m, 72, 21, 0)))
        for expected in ("first one", "second one", "third one", "alpha", "beta",
                         "1 working", "1 done", "1 idle", "◂ viewing"):
            self.assertIn(expected, text)

    def test_overflow_says_how_much_is_hidden(self):
        m = model_of(("alpha", [agent() for _ in range(12)]))
        lines = plain(hw.build_frame(m, 72, 8, 0))
        self.assertIn("more rows", lines[-2])

    def test_blocked_and_errors_are_called_out(self):
        m = model_of(("alpha", [agent("blocked")]))
        text = "\n".join(plain(hw.build_frame(m, 72, 21, 0, error="snapshot failed: boom")))
        self.assertIn("1 blocked", text)
        self.assertIn("snapshot failed: boom", text)

    def test_live_lines_are_padded_to_exactly_the_pane_width(self):
        m = model_of(("alpha", [agent(), agent("idle")]), ("beta", []))
        frame = hw.build_frame(m, 69, 21, 0)
        for line in hw.render(frame, color=False, pad_to=69):
            self.assertEqual(hw.display_width(line), 69)
        self.assertNotIn("\x1b[K", "".join(hw.render(frame, pad_to=69)))

    def test_crowded_header_keeps_the_clock(self):
        m = model_of(("alpha", [agent("blocked"), agent("working"), agent("waiting"),
                                agent("done"), agent("idle"), agent("unknown")]))
        now = 1_800_000_000
        clock = hw.datetime.fromtimestamp(now).strftime("%H:%M:%S")
        for width in (69, 50):
            header = plain(hw.build_frame(m, width, 21, now))[0]
            self.assertIn(clock, header, width)
            self.assertIn("1 blocked", header, width)
        self.assertIn("1 working", plain(hw.build_frame(m, 120, 21, now))[0])

    def test_renders_before_first_snapshot(self):
        lines = plain(hw.build_frame(None, 72, 21, 0, error="snapshot failed: no server"))
        self.assertEqual(len(lines), 21)


class ModelTests(unittest.TestCase):
    SNAP = {
        "version": "0.9.1",
        "workspaces": [{"workspace_id": "w1", "label": "proj", "focused": True, "tab_count": 1}],
        "tabs": [{"workspace_id": "w1", "tab_id": "w1:t1"}],
        "agents": [{"pane_id": "w1:p1", "name": "builder"}],
        "panes": [
            {"pane_id": "w1:p1", "workspace_id": "w1", "agent": "codex", "agent_status": "working",
             "terminal_title_stripped": "Build it"},
            {"pane_id": "w1:p2", "workspace_id": "w1", "agent_status": "unknown"},
        ],
    }

    def test_agent_without_transcript_still_gets_a_row(self):
        tracker = hw.Tracker()
        m = hw.build_model(self.SNAP, tracker, 100.0)
        ws = m["workspaces"][0]
        self.assertEqual(ws["shells"], 1)
        row = ws["agents"][0]
        self.assertEqual((row["status"], row["title"], row["tag"]), ("working", "Build it", "builder p1"))
        self.assertEqual(row["details"], [])
        self.assertIsNone(row["elapsed"])

    def test_time_in_state_starts_when_a_change_is_seen(self):
        tracker = hw.Tracker()
        hw.build_model(self.SNAP, tracker, 100.0)
        snap = json.loads(json.dumps(self.SNAP))
        snap["panes"][0]["agent_status"] = "blocked"
        row = hw.build_model(snap, tracker, 130.0)["workspaces"][0]["agents"][0]
        self.assertEqual(row["elapsed"], 0.0)
        row = hw.build_model(snap, tracker, 175.0)["workspaces"][0]["agents"][0]
        self.assertEqual(row["elapsed"], 45.0)

    def test_working_with_an_ended_turn_is_shown_as_waiting(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "sess.jsonl")
            done = rec("assistant", [{"type": "text", "text": "Waiting on streams."}],
                       timestamp="2026-11-28T21:14:18.000Z")
            done["message"]["stop_reason"] = "end_turn"
            write_jsonl(path, [rec("user", "continue"), done])
            tracker = hw.Tracker()
            tracker.transcripts["sid"] = hw.Transcript(path)
            snap = json.loads(json.dumps(self.SNAP))
            snap["panes"][0].update(agent="claude", agent_session={"value": "sid"})
            ended = hw.parse_ts("2026-11-28T21:14:18.000Z")
            row = hw.build_model(snap, tracker, ended + 2)["workspaces"][0]["agents"][0]
            self.assertEqual(row["status"], "working")
            row = hw.build_model(snap, tracker, ended + 600)["workspaces"][0]["agents"][0]
            self.assertEqual((row["status"], row["elapsed"]), ("waiting", 600.0))
            self.assertIsNone(row["quiet"])
            self.assertEqual(row["details"][0][:2], ("↳", "Waiting on streams."))
            self.assertEqual(row["details"][-1][:2], ("❯", "continue"))

            sub = os.path.join(d, "sess", "subagents")
            os.makedirs(sub)
            with open(os.path.join(sub, "agent-a.meta.json"), "w") as f:
                json.dump({"name": "stream-a"}, f)
            log = os.path.join(sub, "agent-a.jsonl")
            open(log, "w").close()
            os.utime(log, (ended + 590, ended + 590))
            tracker.subagents["sid"] = hw.Subagents(path)
            row = hw.build_model(snap, tracker, ended + 600)["workspaces"][0]["agents"][0]
            self.assertEqual([g for g, _, _ in row["details"]], ["◇", "↳", "❯"])
            self.assertIn("stream-a 10s", row["details"][0][1])

    def test_blocked_agent_shows_what_it_is_waiting_on(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "sess.jsonl")
            write_jsonl(path, [rec("user", "clean up"), rec("assistant", [
                {"type": "text", "text": "Removing the build dir."},
                {"type": "tool_use", "id": "t9", "name": "Bash",
                 "input": {"command": "rm -rf build", "description": "Delete build output"}}])])
            os.utime(path, (1000.0, 1000.0))
            tracker = hw.Tracker()
            tracker.transcripts["sid"] = hw.Transcript(path)
            snap = json.loads(json.dumps(self.SNAP))
            snap["panes"][0].update(agent="claude", agent_session={"value": "sid"},
                                    agent_status="blocked")
            row = hw.build_model(snap, tracker, 1040.0)["workspaces"][0]["agents"][0]
            self.assertEqual(row["status"], "blocked")
            self.assertEqual(row["details"][0][1], "waiting on you: Bash: Delete build output")
            self.assertEqual(row["elapsed"], 40.0)
            self.assertIsNone(row["quiet"])

    def test_silence_during_a_running_tool_is_not_an_alarm(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "sess.jsonl")
            write_jsonl(path, [rec("user", "verify"), rec("assistant", [
                {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "make"}}])])
            os.utime(path, (1000.0, 1000.0))
            tracker = hw.Tracker()
            tracker.transcripts["sid"] = hw.Transcript(path)
            snap = json.loads(json.dumps(self.SNAP))
            snap["panes"][0].update(agent="claude", agent_session={"value": "sid"})
            row = hw.build_model(snap, tracker, 1400.0)["workspaces"][0]["agents"][0]
            self.assertEqual((row["quiet"], row["tool_running"]), (400.0, True))
            m = {"version": "x", "workspaces": [
                {"label": "w", "focused": False, "tabs": 1, "shells": 0, "agents": [row]}]}
            text = "\n".join(plain(hw.build_frame(m, 100, 10, 1400.0)))
            self.assertIn("tool 6m", text)
            self.assertNotIn("quiet", text)

    def test_closed_panes_are_forgotten(self):
        tracker = hw.Tracker()
        hw.build_model(self.SNAP, tracker, 100.0)
        hw.build_model({"workspaces": [], "panes": []}, tracker, 101.0)
        self.assertEqual(tracker.status, {})


if __name__ == "__main__":
    unittest.main()
