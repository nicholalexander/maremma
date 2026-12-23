"""Tests for maremma. Run: python3 -B -m unittest discover -s ~/work/maremma"""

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

    def test_clip_left_keeps_the_end(self):
        self.assertEqual(hw.clip_left("hello", 10), "hello")
        self.assertEqual(hw.clip_left("hello world", 6), "…world")
        self.assertEqual(hw.clip_left("anything", 0), "")

    def test_wrap(self):
        self.assertEqual(hw.wrap("one two three four", 9, 5), ["one two", "three", "four"])
        self.assertEqual(hw.wrap("a\n\n\nb", 10, 5), ["a", "b"])
        cut = hw.wrap("one two three four five six", 9, 2)
        self.assertEqual(len(cut), 2)
        self.assertTrue(cut[-1].endswith("…"))
        for line in hw.wrap("x" * 25 + " tail 日本語のテキストです", 10, 9):
            self.assertLessEqual(hw.display_width(line), 10)
        self.assertEqual(hw.wrap("text", 0, 3), [])
        self.assertEqual(hw.wrap("text", 10, 0), [])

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

    def test_describe_tool_gives_the_user_enough_to_decide(self):
        self.assertEqual(hw.describe_tool("Bash", {"command": "rm -rf build", "description": "Clean"}),
                         "Clean — $ rm -rf build")
        self.assertEqual(hw.describe_tool("Bash", {"command": "ls"}), "$ ls")
        asked = hw.describe_tool("AskUserQuestion", {"questions": [
            {"question": "Which db?", "options": [{"label": "sqlite"}, {"label": "postgres"}]}]})
        self.assertEqual(asked, "Which db? [sqlite / postgres]")
        self.assertEqual(hw.describe_tool("Mystery", None), "Mystery")

    def test_plan_approval_says_which_plan(self):
        plan = {"plan": "# Speed up the parser\n\n## Context\n\nIt is slow on large files."}
        self.assertEqual(hw.summarize_tool("ExitPlanMode", plan),
                         "plan to approve: Speed up the parser")
        self.assertEqual(hw.describe_tool("ExitPlanMode", plan), "plan to approve: Speed up "
                         "the parser · Context · It is slow on large files.")
        self.assertEqual(hw.describe_tool("ExitPlanMode", {}), "plan to approve")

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


class InputParsingTests(unittest.TestCase):
    def test_plain_text_and_control_keys(self):
        events, rest = hw.parse_input(b"ab\rq\x7f\x03\x15")
        self.assertEqual(events, [("text", "ab"), ("key", "enter"), ("text", "q"),
                                  ("key", "backspace"), ("key", "ctrl-c"), ("key", "ctrl-u")])
        self.assertEqual(rest, b"")

    def test_arrows_in_both_encodings(self):
        events, _ = hw.parse_input(b"\x1b[A\x1b[B\x1bOC\x1b[D\x1b[1;2A")
        self.assertEqual([v for _, v in events], ["up", "down", "right", "left", "up"])

    def test_mouse_press_and_release(self):
        events, rest = hw.parse_input(b"\x1b[<0;12;7M\x1b[<0;12;7m\x1b[<64;1;1M")
        self.assertEqual(events, [("mouse", (0, 12, 7, True)), ("mouse", (0, 12, 7, False)),
                                  ("mouse", (64, 1, 1, True))])
        self.assertEqual(rest, b"")

    def test_split_escape_sequence_waits_for_the_rest(self):
        events, rest = hw.parse_input(b"x\x1b[<0;1")
        self.assertEqual((events, rest), ([("text", "x")], b"\x1b[<0;1"))
        events, rest = hw.parse_input(rest + b"2;7M")
        self.assertEqual((events, rest), ([("mouse", (0, 12, 7, True))], b""))

    def test_lone_escape_is_a_key_only_when_nothing_follows(self):
        self.assertEqual(hw.parse_input(b"\x1b"), ([], b"\x1b"))
        self.assertEqual(hw.parse_input(b"\x1b", final=True), ([("key", "esc")], b""))
        self.assertEqual(hw.parse_input(b"\x1b[", final=True), ([], b""))

    def test_bracketed_paste_is_one_event_even_with_newlines(self):
        events, rest = hw.parse_input(b"\x1b[200~q\r1 z\x1b[201~k")
        self.assertEqual(events, [("paste", "q\r1 z"), ("text", "k")])
        self.assertEqual(rest, b"")
        events, rest = hw.parse_input(b"\x1b[200~half")
        self.assertEqual(events, [])
        self.assertEqual(hw.parse_input(rest, final=True)[0], [("paste", "half")])

    def test_utf8_split_across_reads(self):
        raw = "é日".encode()
        events, rest = hw.parse_input(raw[:-1])
        self.assertEqual(events, [("text", "é")])
        self.assertEqual(hw.parse_input(rest + raw[-1:]), ([("text", "日")], b""))

    def test_unknown_sequences_and_garbage_are_dropped(self):
        events, rest = hw.parse_input(b"\x1b[15~\x1b[<0;1M\x1b[<;;M\xffa\x00")
        self.assertEqual(events, [("text", "a")])
        self.assertEqual(rest, b"")


def agent(status="working", n_details=3, pane="w1:p1", **kw):
    row = {"pane_id": pane, "ws": "", "key": "", "status": status,
           "title": "A fairly long session title " * 3, "tag": "name p1",
           "elapsed": 125, "quiet": None, "tool_running": False, "ctx": "219k",
           "ctx_tokens": 219000, "model": "opus-5.5", "cache_left": None,
           "details": [("⚙", "detail text " * 20, "")] * n_details,
           "doing": ("tool", "Bash: make"), "prompt_full": "please fix the build " * 30,
           "said_full": "First paragraph of what it said.\n\nSecond paragraph. " * 12,
           "waiting_detail": "", "subs": [], "cwd": "/Users/x/proj", "git": None}
    row.update(kw)
    return row


def model_of(*workspaces, events=()):
    n = 0
    built = []
    for i, (label, agents) in enumerate(workspaces):
        for a in agents:
            n += 1
            if a["pane_id"] == "w1:p1":
                a["pane_id"] = f"w{i}:p{n}"
        built.append({"label": label, "focused": i == 0, "tabs": 2, "shells": 3,
                      "busy_shells": [("build-1 p5", "bun run dev")] if i == 0 else [],
                      "git": {"branch": "main", "ahead": 2, "behind": 0, "changed": 3,
                              "untracked": 1} if i == 0 else None,
                      "agents": agents})
    return hw.assemble(built, list(events), "0.9.1")


def ui_for(model):
    ui = hw.UI()
    ui.sync(model, 0)
    return ui


def plain(frame):
    return hw.render(frame.lines, color=False)


def draw(model, width=72, height=21, ui=None, **kw):
    ui = ui or ui_for(model)
    frame = hw.build_frame(model, ui, width, height, kw.pop("now", 0), **kw)
    ui.targets = frame.targets
    return frame


SIZES = ((72, 21), (40, 8), (20, 4), (145, 45), (72, 6), (70, 44))


class UITests(unittest.TestCase):
    def setUp(self):
        self.model = model_of(("alpha", [agent(), agent("blocked")]), ("beta", [agent("idle")]))
        self.ui = ui_for(self.model)
        self.panes = self.model["order"]

    def press(self, *events):
        actions = []
        for event in events:
            actions += self.ui.handle(event, 100.0)
        return actions

    def test_number_keys_jump_to_that_agent(self):
        self.assertEqual(self.press(("text", "2")), [("jump", self.panes[1])])
        self.assertEqual(self.ui.selected, self.panes[1])
        self.assertEqual(self.press(("text", "9")), [])
        self.assertEqual(self.press(("text", "0")), [])

    def test_tenth_agent_is_key_zero(self):
        model = model_of(("alpha", [agent(pane=f"w9:p{i}") for i in range(12)]))
        ui = ui_for(model)
        self.assertEqual([a["key"] for a in model["workspaces"][0]["agents"]],
                         list("1234567890") + ["", ""])
        self.assertEqual(ui.handle(("text", "0"), 0), [("jump", "w9:p9")])

    def test_arrows_select_and_enter_peeks_then_goes(self):
        self.assertEqual(self.press(("key", "down")), [])
        self.assertEqual(self.ui.selected, self.panes[0])
        self.press(("key", "down"), ("key", "down"), ("key", "down"))
        self.assertEqual(self.ui.selected, self.panes[2])  # stops at the end
        self.press(("text", "k"))
        self.assertEqual(self.ui.selected, self.panes[1])
        self.assertEqual(self.press(("key", "enter")), [])
        self.assertEqual(self.ui.view, "detail")
        self.assertEqual(self.press(("key", "enter")), [("jump", self.panes[1])])
        self.press(("key", "esc"))
        self.assertEqual((self.ui.view, self.ui.selected), ("list", self.panes[1]))
        self.press(("key", "esc"))
        self.assertIsNone(self.ui.selected)

    def test_enter_with_nothing_selected_peeks_at_the_first_agent(self):
        self.press(("key", "enter"))
        self.assertEqual((self.ui.view, self.ui.selected), ("detail", self.panes[0]))

    def test_q_leaves_the_detail_view_before_it_quits(self):
        self.press(("key", "enter"))
        self.assertEqual(self.press(("text", "q")), [])
        self.assertEqual(self.ui.view, "list")
        self.assertEqual(self.press(("text", "q")), [("quit",)])
        self.assertEqual(self.press(("key", "ctrl-c")), [("quit",)])

    def test_p_with_nothing_selected_asks_for_a_number(self):
        self.assertEqual(self.press(("text", "p")), [])
        self.assertTrue(self.ui.choosing)
        self.assertIn("press its number", plain(draw(self.model, ui=self.ui))[-1])
        self.assertEqual(self.press(("text", "3")), [])
        self.assertEqual((self.ui.choosing, self.ui.input["pane"]), (False, self.panes[2]))
        self.assertEqual(self.ui.input["text"], "")

    def test_typing_a_prompt_with_nothing_selected_never_runs_as_commands(self):
        # The exact accident this guards against: "p" refused, the sentence that
        # follows contains q, digits, e and another p.
        actions = self.press(("text", "p-- reply with only the word ok q 2"))
        actions += self.ui.handle(("text", "more words p q 1"), 100.3)
        actions += self.ui.handle(("key", "enter"), 100.6)
        self.assertEqual(actions, [])
        self.assertEqual((self.ui.input, self.ui.view, self.ui.selected), (None, "list", None))
        self.assertIn("cancelled", self.ui.flash[0])
        # after a pause the keyboard works again
        self.assertEqual(self.ui.handle(("text", "2"), 102.0), [("jump", self.panes[1])])

    def test_keystroke_by_keystroke_typing_stays_muted_until_a_pause(self):
        self.press(("text", "p"), ("text", "h"))
        now = 100.0
        for ch in "ello q 1 p again":
            now += 0.2
            self.assertEqual(self.ui.handle(("text", ch), now), [])
        self.assertEqual((self.ui.input, self.ui.selected), (None, None))

    def test_p_then_number_in_one_burst_opens_that_agents_prompt(self):
        self.assertEqual(self.press(("text", "p1run the tests")), [])
        self.assertEqual((self.ui.input["pane"], self.ui.input["text"]),
                         (self.panes[0], "run the tests"))

    def test_escape_leaves_the_number_question_quietly(self):
        self.press(("text", "p"), ("key", "esc"))
        self.assertEqual((self.ui.choosing, self.ui.mute_until), (False, 0.0))
        self.assertEqual(self.press(("text", "g")), [])
        self.assertIn("select an agent", self.ui.flash[0])

    def test_prompt_is_typed_then_sent_to_the_frozen_target(self):
        self.press(("key", "down"), ("text", "p"))
        self.assertEqual(self.ui.input["pane"], self.panes[0])
        self.press(("text", "run q1 "), ("key", "down"), ("text", "tezts"), ("key", "backspace"),
                   ("key", "backspace"), ("key", "backspace"), ("text", "sts"))
        self.assertEqual(self.ui.input["text"], "run q1 tests")
        self.assertEqual(self.ui.selected, self.panes[0])  # arrows do nothing while typing
        self.assertEqual(self.press(("key", "enter")), [("send", self.panes[0], "run q1 tests")])
        self.assertIsNone(self.ui.input)

    def test_text_typed_right_after_p_goes_into_the_prompt(self):
        self.press(("key", "down"))
        self.assertEqual(self.press(("text", "pquit 2 now")), [])
        self.assertEqual(self.ui.input["text"], "quit 2 now")

    def test_empty_prompt_is_not_sent_and_escape_cancels(self):
        self.press(("key", "down"), ("text", "p"), ("text", "   "))
        self.assertEqual(self.press(("key", "enter")), [])
        self.assertIsNotNone(self.ui.input)
        self.press(("text", "x"), ("key", "ctrl-u"))
        self.assertEqual(self.ui.input["text"], "")
        self.press(("key", "esc"))
        self.assertIsNone(self.ui.input)

    def test_paste_goes_into_the_prompt_as_one_line(self):
        self.press(("key", "down"), ("text", "p"), ("paste", "line one\nq\n2"))
        self.assertEqual(self.ui.input["text"], "line one q 2")
        self.assertEqual(self.press(("key", "enter")), [("send", self.panes[0], "line one q 2")])

    def test_paste_outside_the_prompt_runs_nothing(self):
        self.assertEqual(self.press(("paste", "q\n2\nz")), [])
        self.assertEqual((self.ui.view, self.ui.selected), ("list", None))

    def test_blocked_agent_cannot_be_prompted_from_here(self):
        self.press(("key", "down"), ("key", "down"))
        self.assertEqual(self.press(("text", "pyes q 1")), [])
        self.assertIsNone(self.ui.input)
        self.assertIn("approval", self.ui.flash[0])
        self.assertEqual(self.ui.handle(("text", "q"), 100.4), [])       # still the same burst
        self.assertEqual(self.ui.handle(("text", "g"), 105.0), [("jump", self.panes[1])])
        self.assertEqual(self.press(("text", "p2")), [])                  # by number: same refusal

    def test_click_on_an_agent_row_jumps_to_it(self):
        frame = draw(self.model, ui=self.ui)
        rows = [i for i, t in enumerate(frame.targets) if t == ("jump", self.panes[2])]
        self.assertTrue(rows)
        self.assertEqual(self.press(("mouse", (0, 5, rows[0] + 1, True))),
                         [("jump", self.panes[2])])
        self.assertEqual(self.press(("mouse", (0, 5, rows[0] + 1, False))), [])  # release
        self.assertEqual(self.press(("mouse", (2, 5, rows[0] + 1, True))), [])   # right button
        self.assertEqual(self.press(("mouse", (64, 5, rows[0] + 1, True))), [])  # wheel
        self.assertEqual(self.press(("mouse", (0, 5, 1, True))), [])             # header
        self.assertEqual(self.press(("mouse", (0, 5, 999, True))), [])           # off screen

    def test_click_is_ignored_while_typing(self):
        frame = draw(self.model, ui=self.ui)
        row = next(i for i, t in enumerate(frame.targets) if t)
        self.press(("key", "down"), ("text", "p"))
        self.assertEqual(self.press(("mouse", (0, 5, row + 1, True))), [])

    def test_detail_view_click_targets(self):
        self.press(("key", "down"), ("key", "enter"))
        frame = draw(self.model, 70, 44, ui=self.ui)
        self.assertEqual(frame.targets[0], ("back",))
        self.assertEqual(frame.targets[1], ("jump", self.panes[0]))
        self.assertEqual(self.press(("mouse", (0, 3, 1, True))), [])
        self.assertEqual(self.ui.view, "list")

    def test_selection_and_input_are_dropped_when_the_agent_goes_away(self):
        self.press(("key", "down"), ("key", "enter"), ("text", "p"), ("text", "hi"))
        self.ui.sync(model_of(("beta", [agent("idle", pane="w7:p7")])), 200.0)
        self.assertEqual((self.ui.view, self.ui.selected, self.ui.input), ("list", None, None))
        self.assertIn("not sent", self.ui.flash[0])
        self.assertEqual(self.ui.handle(("text", "q"), 200.3), [])  # the rest of the sentence


class TranscriptTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = os.path.join(self.dir.name, "abc.jsonl")

    def test_reads_prompt_tool_and_usage_then_appends(self):
        write_jsonl(self.path, [
            {"type": "last-prompt", "lastPrompt": "build the linter"},
            rec("user", "build the linter"),
            rec("assistant", [{"type": "text", "text": "On it.\n\nMore detail here."},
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
        self.assertEqual(t.last_text_full, "On it.\n\nMore detail here.")
        self.assertEqual(list(t.pending.values()), [("Bash: cargo build", "$ cargo build")])
        self.assertIsNotNone(t.turn_start)

        write_jsonl(self.path, [
            rec("user", [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]),
            rec("assistant", [{"type": "text", "text": "Build passed."}]),
        ], mode="a")
        t.poll()
        self.assertEqual(t.pending, {})
        self.assertEqual(t.event, ("text", "Build passed."))

    def test_cache_lifetime_comes_from_the_usage_record(self):
        first = rec("assistant", [{"type": "text", "text": "a"}],
                    timestamp="2026-11-28T21:00:00.000Z")
        first["message"]["usage"]["cache_creation"] = {"ephemeral_1h_input_tokens": 900,
                                                       "ephemeral_5m_input_tokens": 0}
        later = rec("assistant", [{"type": "text", "text": "b"}],
                    timestamp="2026-11-28T21:10:00.000Z")
        later["message"]["usage"]["cache_creation"] = {"ephemeral_1h_input_tokens": 0,
                                                       "ephemeral_5m_input_tokens": 0}
        write_jsonl(self.path, [rec("user", "go"), first, later])
        t = hw.Transcript(self.path)
        t.poll()
        self.assertEqual(t.cache_ttl, 3600)  # a read-only response keeps the known lifetime
        self.assertEqual(t.last_request, hw.parse_ts("2026-11-28T21:10:00.000Z"))
        short = rec("assistant", [{"type": "text", "text": "c"}])
        short["message"]["usage"]["cache_creation"] = {"ephemeral_5m_input_tokens": 10}
        write_jsonl(self.path, [short], mode="a")
        t.poll()
        self.assertEqual(t.cache_ttl, 300)

    def test_cache_lifetime_unknown_without_usage_detail(self):
        write_jsonl(self.path, [rec("user", "go"), rec("assistant", [{"type": "text", "text": "a"}])])
        t = hw.Transcript(self.path)
        t.poll()
        self.assertIsNone(t.cache_ttl)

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


def launch_command(task="b1", output=None):
    """The two records Claude Code writes when a command goes to the background."""
    return [rec("assistant", [{"type": "tool_use", "id": "tc" + task, "name": "Bash", "input": {
                "command": "make docs", "description": "Build the docs",
                "run_in_background": True}}]),
            rec("user", [{"type": "tool_result", "tool_use_id": "tc" + task, "content": "ok"}],
                toolUseResult={"stdout": "", "backgroundTaskId": task,
                               "backgroundOutputPath": output})]


def launch_workflow(task="w1", run="wf_1-a"):
    return [rec("assistant", [{"type": "tool_use", "id": "tw" + task, "name": "Workflow",
                               "input": {"script": "…"}}]),
            rec("user", [{"type": "tool_result", "tool_use_id": "tw" + task, "content": "ok"}],
                toolUseResult={"status": "async_launched", "taskType": "local_workflow",
                               "taskId": task, "runId": run, "workflowName": "nightly-checks"})]


def notice(task, status=None):
    body = f"<task-notification>\n<task-id>{task}</task-id>\n"
    if status:
        body += f"<status>{status}</status>\n"
    return {"type": "queue-operation", "operation": "enqueue",
            "content": body + "<summary>x</summary>\n</task-notification>"}


def write_journal(run_dir, records, writes=None):
    """A workflow run directory: its journal, and agent logs last written at given times."""
    os.makedirs(run_dir, exist_ok=True)
    write_jsonl(os.path.join(run_dir, "journal.jsonl"), records, mode="a")
    for agent, when in (writes or {}).items():
        log = os.path.join(run_dir, f"agent-{agent}.jsonl")
        open(log, "w").close()
        os.utime(log, (when, when))


class BackgroundTaskTests(unittest.TestCase):
    def feed(self, *records):
        t = hw.Transcript("/nonexistent.jsonl")
        for r in records:
            t._record(r)
        return t

    def names(self, t, now=0):
        return [(task["kind"], task["name"]) for task in t.live_tasks(now)]

    def test_command_and_workflow_live_from_launch_to_notice(self):
        t = self.feed(rec("user", "go"), *launch_command(), *launch_workflow())
        self.assertEqual(self.names(t), [("command", "Build the docs"),
                                         ("workflow", "nightly-checks")])
        self.assertEqual(t.tasks["w1"]["run"], "wf_1-a")
        t._record(notice("b1"))  # a progress notice carries no status
        self.assertEqual(len(t.tasks), 2)
        t._record(notice("b1", "failed"))
        t._record(notice("w1", "completed"))
        self.assertEqual(t.tasks, {})

    def test_notice_delivered_as_a_message_also_ends_the_task(self):
        t = self.feed(*launch_command(), rec("user", notice("b1", "killed")["content"]))
        self.assertEqual(t.tasks, {})
        self.assertIsNone(t.human_prompt)

    def test_command_that_ends_before_its_launch_is_recorded(self):
        early = notice("b1", "completed")
        call, result = launch_command()
        for late in (dict(early, operation="remove"),
                     {"type": "attachment", "attachment": {"type": "queued_command",
                                                           "prompt": early["content"]}}):
            t = self.feed(call, early, result)
            self.assertIn("b1", t.tasks)
            t._record(late)
            self.assertEqual(t.tasks, {})

    def test_a_status_quoted_in_the_summary_does_not_end_the_task(self):
        t = self.feed(*launch_command())
        t._task_notice("<task-notification><task-id>b1</task-id><summary>saw "
                       "<status>completed</status></summary></task-notification>")
        self.assertIn("b1", t.tasks)

    def test_stopped_task_is_dropped(self):
        t = self.feed(*launch_command(), rec("user", [
            {"type": "tool_result", "tool_use_id": "x", "content": "ok"}],
            toolUseResult={"message": "Successfully stopped task: b1 (make docs)",
                           "task_id": "b1", "task_type": "local_bash"}))
        self.assertEqual(t.tasks, {})

    def test_monitor_expires(self):
        t = self.feed(rec("assistant", [{"type": "tool_use", "id": "m", "name": "Monitor",
                                         "input": {"description": "deploy finished"}}]),
                      rec("user", [{"type": "tool_result", "tool_use_id": "m", "content": "ok"}],
                          toolUseResult={"taskId": "m1", "timeoutMs": 60000,
                                         "persistent": False}))
        self.assertEqual(self.names(t, ModelTests.BASE + 59), [("monitor", "deploy finished")])
        self.assertEqual(self.names(t, ModelTests.BASE + 61), [])

    def test_restart_clears_tasks_and_compaction_keeps_them(self):
        def attach(**att):
            return {"type": "attachment", "attachment": att,
                    "timestamp": "2026-11-28T21:05:00.000Z"}
        t = self.feed(*launch_command(), attach(hookName="SessionStart:compact"))
        self.assertIn("b1", t.tasks)
        t._record(attach(type="task_status", taskId="w9", taskType="local_workflow",
                         status="running", workflow={"name": "sweep", "runId": "wf_9-z"}))
        self.assertEqual(self.names(t)[-1], ("workflow", "sweep"))  # launched before our tail
        t._record(attach(type="task_status", taskId="b1", taskType="local_bash",
                         status="completed"))
        self.assertEqual(self.names(t), [("workflow", "sweep")])
        t._record(attach(hookName="SessionStart:startup"))
        self.assertEqual(t.tasks, {})

    def test_interrupt_ends_the_turn_and_is_not_your_last_prompt(self):
        t = self.feed(rec("user", "build it"),
                      rec("user", [{"type": "text",
                                    "text": "[Request interrupted by user for tool use]"}]))
        self.assertEqual(t.human_prompt, "build it")
        self.assertIsNotNone(t.turn_end)

    def test_abandoned_server_tool_does_not_hide_a_later_silence(self):
        first = rec("assistant", [{"type": "server_tool_use", "id": "s1", "name": "advisor"}])
        first["message"]["id"] = "m1"
        retry = rec("assistant", [{"type": "text", "text": "Trying again."}])
        retry["message"]["id"] = "m2"
        t = self.feed(first)
        self.assertIsNotNone(t.server_tool)
        t._record(retry)
        self.assertIsNone(t.server_tool)


class WorkflowRunTests(unittest.TestCase):
    def test_progress_follows_the_journal_as_it_grows(self):
        with tempfile.TemporaryDirectory() as d:
            run = hw.WorkflowRun(os.path.join(d, "wf_1-a"))
            run.scan()  # nothing there yet
            self.assertEqual((run.running, run.done, run.agents()), ({}, 0, []))
            write_journal(run.dir, [
                {"type": "launched"},
                {"type": "started", "agentId": "a1", "label": "one", "phase": "Find"},
                {"type": "started", "agentId": "a2", "label": "two", "phase": "Find"}],
                {"a1": 100, "a2": 200})
            run.scan()
            self.assertEqual(run.agents(), [("two", 200.0), ("one", 100.0)])
            write_journal(run.dir, [
                {"type": "result", "agentId": "a1", "result": {}},
                {"type": "result", "agentId": "a1", "result": {}},
                {"type": "started", "agentId": "a3", "label": "three", "phase": "Verify"}])
            with open(os.path.join(run.dir, "journal.jsonl"), "a") as f:
                f.write('not json\n[1]\n{"type":"result","agen')  # garbage, then half a line
            run.scan()
            self.assertEqual((run.phase, run.done, len(run.running)), ("Verify", 1, 2))
            self.assertEqual(run.agents(), [("two", 200.0)])  # "three" has no log yet

    def test_last_output_line(self):
        self.assertEqual(hw.last_output_line("/nonexistent"), "")
        self.assertEqual(hw.last_output_line(None), "")
        with tempfile.NamedTemporaryFile("w", delete=False) as f:
            f.write("x" * 10000 + "\n 10%\r 55%\r\n\n")
        self.addCleanup(os.unlink, f.name)
        self.assertEqual(hw.last_output_line(f.name), "55%")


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


class SlowSourceTests(unittest.TestCase):
    def test_parse_git_status(self):
        text = ("# branch.oid 911a\n# branch.head feature/x\n# branch.upstream origin/feature/x\n"
                "# branch.ab +6 -2\n1 .M N... 100644 100644 100644 a b src/a.py\n"
                "2 R. N... 100644 100644 100644 a b R100 new.py\told.py\n"
                "u UU N... 1 2 3 4 a b c conflict.py\n? notes.txt\n? tmp/\n")
        self.assertEqual(hw.parse_git_status(text), {
            "branch": "feature/x", "ahead": 6, "behind": 2, "changed": 3, "untracked": 2})
        self.assertEqual(hw.parse_git_status("# branch.head main\n"), {
            "branch": "main", "ahead": 0, "behind": 0, "changed": 0, "untracked": 0})

    def test_git_state_reads_a_real_repo_without_writing_to_it(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertIsNone(hw.git_state(d))
            env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}
            hw.subprocess.run(["git", "-C", d, "init", "-q", "-b", "trunk"], check=True, env=env)
            open(os.path.join(d, "new.txt"), "w").close()
            before = sorted(os.listdir(os.path.join(d, ".git")))
            state = hw.git_state(d)
            self.assertEqual((state["branch"], state["untracked"]), ("trunk", 1))
            self.assertEqual(sorted(os.listdir(os.path.join(d, ".git"))), before)  # no index written

    def test_shell_at_a_prompt_is_not_busy(self):
        info = {"shell_pid": 10, "foreground_process_group_id": 10,
                "foreground_processes": [{"pid": 10, "name": "zsh", "argv": ["-zsh"]}]}
        self.assertIsNone(hw.summarize_processes(info))
        self.assertIsNone(hw.summarize_processes(None))

    def test_busy_shell_reports_the_foreground_command(self):
        info = {"shell_pid": 10, "foreground_process_group_id": 30, "foreground_processes": [
            {"pid": 31, "name": "node", "argv": ["node", "worker.js"]},
            {"pid": 30, "name": "bun", "argv": ["/opt/homebrew/bin/bun", "run", "dev",
                                                 hw.HOME + "/work/app"]},
            {"pid": 10, "name": "zsh", "argv": ["-zsh"]}]}
        self.assertEqual(hw.summarize_processes(info), "bun run dev ~/work/app")
        self.assertEqual(hw.summarize_processes(
            {"shell_pid": 1, "foreground_processes": [{"pid": 2, "name": "vim"}]}), "vim")

    def test_herdr_error_message_is_extracted(self):
        self.assertEqual(hw.herdr_error('{"error":{"code":"agent_blocked","message":"agent is blocked"}}'),
                         "agent is blocked")
        self.assertEqual(hw.herdr_error("plain failure\n"), "plain failure")

    def test_api_call_sends_text_as_data_and_reads_the_reply(self):
        import socket
        import threading
        d = tempfile.mkdtemp(dir="/tmp")
        path = os.path.join(d, "s.sock")
        self.addCleanup(lambda: (os.path.exists(path) and os.unlink(path), os.rmdir(d)))
        server = socket.socket(socket.AF_UNIX)
        server.bind(path)
        server.listen(2)
        self.addCleanup(server.close)
        seen = []

        def serve(reply):
            conn, _ = server.accept()
            with conn:
                seen.append(json.loads(conn.makefile().readline()))
                conn.sendall((json.dumps(reply) + "\n").encode())

        os.environ["HERDR_SOCKET_PATH"] = path
        self.addCleanup(os.environ.pop, "HERDR_SOCKET_PATH", None)
        t = threading.Thread(target=serve, args=({"id": "maremma", "result": {"type": "ok"}},))
        t.start()
        ok, out = hw.api_call("agent.prompt", {"target": "w1:p1", "text": "--wait\n; rm -rf /"})
        t.join()
        self.assertEqual((ok, out), (True, {"type": "ok"}))
        self.assertEqual(seen[0]["method"], "agent.prompt")
        self.assertEqual(seen[0]["params"], {"target": "w1:p1", "text": "--wait\n; rm -rf /"})

        t = threading.Thread(target=serve, args=(
            {"id": "maremma", "error": {"code": "agent_blocked", "message": "agent is blocked"}},))
        t.start()
        self.assertEqual(hw.api_call("agent.prompt", {}), (False, "agent is blocked"))
        t.join()

    def test_api_call_without_a_socket_fails_cleanly(self):
        saved = os.environ.pop("HERDR_SOCKET_PATH", None)
        if saved is not None:
            self.addCleanup(os.environ.__setitem__, "HERDR_SOCKET_PATH", saved)
        self.assertEqual(hw.api_call("ping", {})[0], False)
        os.environ["HERDR_SOCKET_PATH"] = "/nonexistent/herdr.sock"
        self.addCleanup(os.environ.pop, "HERDR_SOCKET_PATH", None)
        ok, message = hw.api_call("ping", {})
        self.assertFalse(ok)
        self.assertIn("Error", message)

    def test_jump_is_only_reported_when_focus_really_moved(self):
        self.assertEqual(hw.jump_report(True, "", "alpha·p1", "w1:p1", "w1:p1"),
                         ("went to alpha·p1", "32"))
        message, style = hw.jump_report(True, "", "alpha·p1", "w1:p1", "w2:p9")
        self.assertIn("but focus is on w2:p9", message)
        self.assertNotIn("went to", message)
        self.assertEqual(style, "33")
        self.assertEqual(hw.jump_report(True, "", "alpha·p1", "w1:p1", None)[0],
                         "asked Herdr to go to alpha·p1")
        self.assertEqual(hw.jump_report(False, "agent not found", "alpha·p1", "w1:p1", None),
                         ("could not go to alpha·p1: agent not found", "1;31"))

    def test_slow_sources_back_off_from_a_repo_that_times_out(self):
        slow = hw.SlowSources()
        slow.want({"/slow/repo"}, [])
        calls = []

        def fake(cwd):
            calls.append(cwd)
            raise hw.subprocess.TimeoutExpired("git", 4)
        original = hw.git_state
        hw.git_state = fake
        self.addCleanup(setattr, hw, "git_state", original)
        slow.refresh_git()
        slow.refresh_git()
        self.assertEqual((calls, slow.git), (["/slow/repo"], {"/slow/repo": None}))


class LayoutTests(unittest.TestCase):
    def test_allocate_prefers_urgent_agents(self):
        agents = [agent("idle"), agent("working"), agent("blocked")]
        self.assertEqual(hw.allocate(agents, 2), [0, 1, 1])
        self.assertEqual(hw.allocate(agents, 4), [1, 1, 2])
        self.assertEqual(hw.allocate(agents, 99), [3, 3, 3])
        self.assertEqual(hw.allocate(agents, -5), [0, 0, 0])

    def busy_model(self):
        events = [{"ts": 1000.0 + i, "pane": "w0:p1", "ws": "alpha", "tag": "p1",
                   "title": "Some session title that is long " * 2, "old": "working",
                   "new": new, "after": 60.0 * i}
                  for i, new in enumerate(["done", "blocked", "idle", "gone", "working"] * 3)]
        events[0]["old"] = None
        return model_of(
            ("alpha", [agent(), agent("blocked", waiting_detail="Clean — $ rm -rf build " * 9),
                       agent("working", quiet=400.0)]),
            ("beta", [agent("done", cache_left=1200.0), agent("idle", cache_left=120.0),
                      agent("waiting", subs=[("stream-a", 5.0), ("stream-b", 700.0)])]),
            ("empty", []), events=events)

    def assert_fits(self, frame, width, height, label):
        lines = plain(frame)
        self.assertEqual(len(lines), height, label)
        self.assertEqual(len(frame.targets), height, label)
        for line in lines:
            self.assertLessEqual(hw.display_width(line), width, (label, line))

    def test_every_view_always_fits_the_pane(self):
        m = self.busy_model()
        for width, height in SIZES:
            ui = ui_for(m)
            self.assert_fits(draw(m, width, height, ui=ui, tick=3, latency=0.02),
                             width, height, ("list", width, height))
            self.assert_fits(draw(m, width, height, ui=ui, error="snapshot failed: boom " * 9),
                             width, height, ("error", width, height))
            ui.say("sent to alpha·p1 " * 12, "32", 0)
            self.assert_fits(draw(m, width, height, ui=ui), width, height, ("flash", width, height))
            for pane in m["order"]:
                ui.selected, ui.view = pane, "detail"
                ui.peek = (pane, ["screen line that is quite long " * 8] * 60)
                self.assert_fits(draw(m, width, height, ui=ui), width, height,
                                 ("detail", pane, width, height))
            ui.view = "list"
            ui.input = {"pane": m["order"][0], "label": "alpha·name p1", "text": "word " * 80}
            self.assert_fits(draw(m, width, height, ui=ui), width, height, ("input", width, height))
            ui.input["text"] = ""
            self.assert_fits(draw(m, width, height, ui=ui), width, height, ("empty input", width))

    def test_live_lines_are_padded_to_exactly_the_pane_width(self):
        m = self.busy_model()
        frame = draw(m, 69, 21)
        for line in hw.render(frame.lines, color=False, pad_to=69):
            self.assertEqual(hw.display_width(line), 69)
        self.assertNotIn("\x1b[K", "".join(hw.render(frame.lines, pad_to=69)))

    def test_every_agent_shows_when_there_is_room(self):
        m = model_of(("alpha", [agent(title="first one"), agent("done", title="second one")]),
                     ("beta", [agent("idle", title="third one")]))
        text = "\n".join(plain(draw(m, 72, 30)))
        for expected in ("first one", "second one", "third one", "alpha", "beta",
                         "1 working", "1 done", "1 idle", "◂ viewing", " 1 ", " 2 ", " 3 "):
            self.assertIn(expected, text)

    def test_overflow_says_how_much_is_hidden(self):
        m = model_of(("alpha", [agent() for _ in range(12)]))
        lines = plain(draw(m, 72, 8))
        self.assertIn("more rows", lines[-2])

    def test_blocked_and_errors_are_called_out(self):
        m = model_of(("alpha", [agent("blocked")]))
        text = "\n".join(plain(draw(m, 72, 21, error="snapshot failed: boom")))
        self.assertIn("1 blocked", text)
        self.assertIn("snapshot failed: boom", text)

    def test_crowded_header_keeps_the_clock(self):
        m = model_of(("alpha", [agent("blocked"), agent("working"), agent("waiting"),
                                agent("done"), agent("idle"), agent("unknown")]))
        now = 1_800_000_000
        clock = hw.datetime.fromtimestamp(now).strftime("%H:%M:%S")
        for width in (69, 50):
            header = plain(draw(m, width, 21, now=now))[0]
            self.assertIn(clock, header, width)
            self.assertIn("1 blocked", header, width)
        self.assertIn("1 working", plain(draw(m, 120, 21, now=now))[0])

    def test_error_frame_fits_any_pane(self):
        for width, height in SIZES + ((1, 1),):
            lines = hw.render(hw.error_frame("KeyError: 'boom' " * 20, width, height), color=False)
            self.assertEqual(len(lines), height)
            for line in lines:
                self.assertLessEqual(hw.display_width(line), width)
        self.assertIn("KeyError", "\n".join(hw.render(hw.error_frame("KeyError: x", 60, 5), False)))

    def test_renders_before_first_snapshot(self):
        frame = hw.build_frame(None, hw.UI(), 72, 21, 0, error="snapshot failed: no server")
        self.assertEqual(len(plain(frame)), 21)

    def test_needs_you_lists_blocked_then_done_then_stalled_longest_first(self):
        m = model_of(("alpha", [
            agent("done", title="done recently", elapsed=30),
            agent("working", title="stalled", quiet=900.0),
            agent("working", title="long tool", quiet=900.0, tool_running=True),
            agent("blocked", title="blocked briefly", elapsed=10, waiting_detail="$ rm -rf x"),
            agent("done", title="done long ago", elapsed=4000),
            agent("blocked", title="blocked for ages", elapsed=900),
            agent("idle", title="idle one")]))
        self.assertEqual([n["agent"]["title"] for n in m["needs"]], [
            "blocked for ages", "blocked briefly", "done long ago", "done recently", "stalled"])
        text = "\n".join(plain(draw(m, 100, 44)))
        self.assertIn("needs you (5)", text)
        self.assertIn("waiting on you: $ rm -rf x", text)
        self.assertIn("may be stuck", text)

    def test_needs_you_rows_are_clickable_and_say_so_when_empty(self):
        m = model_of(("alpha", [agent("idle"), agent("done", title="finished thing")]))
        frame = draw(m, 72, 30)
        lines = plain(frame)
        row = next(i for i, line in enumerate(lines) if "finished thing" in line)
        self.assertEqual(frame.targets[row], ("jump", m["order"][1]))
        self.assertLess(row, next(i for i, line in enumerate(lines) if "━━ alpha" in line))
        empty = "\n".join(plain(draw(model_of(("alpha", [agent("idle")])), 72, 30)))
        self.assertIn("nothing right now", empty)

    def test_space_line_shows_git_state_and_busy_shells(self):
        m = model_of(("alpha", [agent("idle")]), ("beta", [agent("idle")]))
        text = "\n".join(plain(draw(m, 100, 40)))
        self.assertIn("alpha  ⎇ main ±4 ↑2", text)
        self.assertIn("▸ build-1 p5  bun run dev", text)
        header = next(line for line in text.splitlines() if "━━ alpha" in line)
        self.assertNotIn("↓", header)  # nothing to pull, so no behind marker

    def test_cache_time_shows_for_agents_that_are_not_working(self):
        m = model_of(("alpha", [agent("idle", cache_left=1500.0), agent("done", cache_left=-5.0),
                                agent("working", cache_left=1500.0)]))
        lines = plain(draw(m, 100, 40))
        agent_lines = [line for line in lines if "name p1" in line and "·" not in line[:3]]
        self.assertIn("cache 25m", "\n".join(lines))
        self.assertEqual(sum("cache" in line for line in agent_lines), 1)

    def test_recent_events_are_newest_first(self):
        events = [{"ts": 1000.0 + 60 * i, "pane": "w0:p1", "ws": "alpha", "tag": "p1",
                   "title": f"session {i}", "old": "working", "new": "done", "after": 120.0}
                  for i in range(3)]
        lines = plain(draw(model_of(("alpha", [agent("idle")]), events=events), 72, 30))
        start = next(i for i, line in enumerate(lines) if "── recent" in line)
        self.assertIn("session 2", lines[start + 1])
        self.assertIn("after 2m", lines[start + 1])
        self.assertIn("session 0", lines[start + 3])

    def test_detail_view_shows_the_whole_story(self):
        m = model_of(("alpha", [agent(
            "blocked", title="deploy the thing", waiting_detail="Deploy — $ ./deploy.sh prod",
            prompt_full="ship it to production", said_full="Ready to deploy.\n\nNeed approval.",
            subs=[("checker", 12.0)], cache_left=600.0,
            git={"branch": "release", "ahead": 1, "behind": 0, "changed": 2, "untracked": 0})]))
        ui = ui_for(m)
        ui.selected, ui.view = m["order"][0], "detail"
        ui.peek = (m["order"][0], ["Do you want to proceed?", "❯ 1. Yes", "  2. No"])
        text = "\n".join(plain(draw(m, 80, 44, ui=ui)))
        for expected in ("‹ back", "deploy the thing", "219k context", "cache 10m",
                         "⎇ release ±2 ↑1", "~/proj" if hw.HOME == "/Users/x" else "/Users/x/proj",
                         "waiting on you", "./deploy.sh prod", "you said", "ship it to production",
                         "it said", "Need approval.", "subagents (1)", "checker", "its screen",
                         "❯ 1. Yes", "esc back"):
            self.assertIn(expected, text)

    def test_input_line_shows_target_and_the_end_of_long_text(self):
        m = model_of(("alpha", [agent("idle")]))
        ui = ui_for(m)
        ui.input = {"pane": m["order"][0], "label": "alpha·name p1", "text": "x" * 200 + " END"}
        footer = plain(draw(m, 60, 21, ui=ui))[-1]
        self.assertIn("→ alpha·name p1 ❯", footer)
        self.assertIn("END▏", footer)


class ModelTests(unittest.TestCase):
    SNAP = {
        "version": "0.9.1",
        "workspaces": [{"workspace_id": "w1", "label": "proj", "focused": True, "tab_count": 1}],
        "tabs": [{"workspace_id": "w1", "tab_id": "w1:t1"}],
        "agents": [{"pane_id": "w1:p1", "name": "builder"}],
        "panes": [
            {"pane_id": "w1:p1", "workspace_id": "w1", "agent": "codex", "agent_status": "working",
             "terminal_title_stripped": "Build it", "cwd": "/repo/sub"},
            {"pane_id": "w1:p2", "workspace_id": "w1", "agent_status": "unknown", "cwd": "/repo",
             "label": "dev"},
            {"pane_id": "w1:p3", "workspace_id": "w1", "agent_status": "unknown", "cwd": "/repo"},
        ],
    }

    def claude_snap(self, status="working"):
        snap = json.loads(json.dumps(self.SNAP))
        snap["panes"][0].update(agent="claude", agent_session={"value": "sid"}, agent_status=status)
        return snap

    def row(self, model):
        return model["workspaces"][0]["agents"][0]

    def test_agent_without_transcript_still_gets_a_row(self):
        tracker = hw.Tracker()
        m = hw.build_model(self.SNAP, tracker, 100.0)
        ws = m["workspaces"][0]
        self.assertEqual(ws["shells"], 2)
        row = ws["agents"][0]
        self.assertEqual((row["status"], row["title"], row["tag"]), ("working", "Build it", "builder p1"))
        self.assertEqual((row["key"], row["ws"], row["pane_id"]), ("1", "proj", "w1:p1"))
        self.assertEqual(row["details"], [])
        self.assertIsNone(row["elapsed"])
        self.assertIsNone(row["cache_left"])
        self.assertEqual(m["order"], ["w1:p1"])

    def test_time_in_state_starts_when_a_change_is_seen(self):
        tracker = hw.Tracker()
        hw.build_model(self.SNAP, tracker, 100.0)
        snap = json.loads(json.dumps(self.SNAP))
        snap["panes"][0]["agent_status"] = "blocked"
        self.assertEqual(self.row(hw.build_model(snap, tracker, 130.0))["elapsed"], 0.0)
        self.assertEqual(self.row(hw.build_model(snap, tracker, 175.0))["elapsed"], 45.0)

    def test_slow_sources_feed_git_and_busy_shells_and_learn_what_to_watch(self):
        slow = hw.SlowSources()
        tracker = hw.Tracker()
        base = json.loads(json.dumps(self.SNAP))
        base["panes"].append({"pane_id": "w1:p4", "workspace_id": "w1", "cwd": "/repo",
                              "agent_status": "unknown"})
        hw.build_model(base, tracker, 100.0, slow, own_pane="w1:p3")
        self.assertEqual(slow.cwds, ("/repo", "/repo/sub"))
        self.assertEqual(slow.panes, ("w1:p2", "w1:p4"))  # never our own pane
        slow.git = {"/repo": {"branch": "main", "ahead": 0, "behind": 0, "changed": 1,
                              "untracked": 0},
                    "/repo/sub": {"branch": "side", "ahead": 0, "behind": 0, "changed": 0,
                                  "untracked": 0}}
        slow.shells = {"w1:p2": "bun run dev", "w1:p3": "python3 maremma.py"}
        ws = hw.build_model(base, tracker, 101.0, slow, own_pane="w1:p3")["workspaces"][0]
        self.assertEqual(ws["git"]["branch"], "main")          # where most panes sit
        self.assertEqual(ws["agents"][0]["git"]["branch"], "side")  # the agent's own directory
        self.assertEqual(ws["busy_shells"], [("dev p2", "bun run dev")])

    def test_space_git_state_ignores_the_directory_maremma_runs_in(self):
        slow = hw.SlowSources()
        snap = json.loads(json.dumps(self.SNAP))
        snap["panes"] = [dict(snap["panes"][0], cwd="/home"),
                         dict(snap["panes"][1], cwd="/home"),
                         dict(snap["panes"][2], cwd="/repo")]
        slow.git = {"/home": None, "/repo": {"branch": "main", "ahead": 0, "behind": 0,
                                             "changed": 7, "untracked": 0}}
        ws = hw.build_model(snap, hw.Tracker(), 100.0, slow, own_pane="w1:p3")["workspaces"][0]
        self.assertIsNone(ws["git"])
        self.assertEqual(ws["shells"], 2)
        self.assertEqual(slow.cwds, ("/home",))

    BASE = hw.parse_ts("2026-11-28T21:00:00.000Z")  # the timestamp rec() stamps on records

    def with_transcript(self, records):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        path = os.path.join(d.name, "sess.jsonl")
        write_jsonl(path, records)
        tracker = hw.Tracker()
        tracker.transcripts["sid"] = hw.Transcript(path)
        return tracker, path

    def test_working_with_an_ended_turn_is_shown_as_waiting(self):
        done = rec("assistant", [{"type": "text", "text": "Waiting on streams."}],
                   timestamp="2026-11-28T21:14:18.000Z")
        done["message"]["stop_reason"] = "end_turn"
        tracker, path = self.with_transcript([rec("user", "continue"), done])
        snap = self.claude_snap()
        ended = hw.parse_ts("2026-11-28T21:14:18.000Z")
        self.assertEqual(self.row(hw.build_model(snap, tracker, ended + 2))["status"], "working")
        row = self.row(hw.build_model(snap, tracker, ended + 600))
        self.assertEqual((row["status"], row["elapsed"]), ("waiting", 600.0))
        self.assertIsNone(row["quiet"])
        self.assertEqual(row["details"][0][:2], ("↳", "Waiting on streams."))
        self.assertEqual(row["details"][-1][:2], ("❯", "continue"))

        sub = os.path.join(path[:-6], "subagents")
        os.makedirs(sub)
        with open(os.path.join(sub, "agent-a.meta.json"), "w") as f:
            json.dump({"name": "stream-a"}, f)
        log = os.path.join(sub, "agent-a.jsonl")
        open(log, "w").close()
        os.utime(log, (ended + 590, ended + 590))
        tracker.subagents["sid"] = hw.Subagents(path)
        row = self.row(hw.build_model(snap, tracker, ended + 600))
        self.assertEqual([g for g, _, _ in row["details"]], ["◇", "↳", "❯"])
        self.assertIn("stream-a 10s", row["details"][0][1])
        self.assertEqual(row["subs"], [("stream-a", 10.0)])

    def test_blocked_agent_shows_what_it_is_waiting_on(self):
        tracker, _ = self.with_transcript([rec("user", "clean up"), rec("assistant", [
            {"type": "text", "text": "Removing the build dir."},
            {"type": "tool_use", "id": "t9", "name": "Bash",
             "input": {"command": "rm -rf build", "description": "Delete build output"}}])])
        m = hw.build_model(self.claude_snap("blocked"), tracker, self.BASE + 40)
        row = self.row(m)
        self.assertEqual(row["status"], "blocked")
        self.assertEqual(row["details"][0][1], "waiting on you: Bash: Delete build output")
        self.assertEqual(row["waiting_detail"], "Delete build output — $ rm -rf build")
        self.assertEqual(row["elapsed"], 40.0)
        self.assertIsNone(row["quiet"])
        self.assertEqual(m["needs"][0]["why"],
                         "waiting on you: Delete build output — $ rm -rf build")

    def test_blocked_agent_with_no_transcript_points_at_its_screen(self):
        # A new agent can stop at a startup dialog (folder trust) before it has a session.
        snap = json.loads(json.dumps(self.SNAP))
        snap["panes"][0]["agent_status"] = "blocked"
        m = hw.build_model(snap, hw.Tracker(), 100.0)
        self.assertEqual(self.row(m)["details"][0][1], "waiting on you: a dialog on its screen")
        self.assertEqual(m["needs"][0]["why"], "waiting on you: a dialog on its screen")

    def test_silence_during_a_running_tool_is_not_an_alarm(self):
        tracker, _ = self.with_transcript([rec("user", "verify"), rec("assistant", [
            {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "make"}}])])
        m = hw.build_model(self.claude_snap(), tracker, self.BASE + 400)
        row = self.row(m)
        self.assertEqual((row["quiet"], row["tool_running"]), (400.0, True))
        self.assertEqual(m["needs"], [])
        text = "\n".join(plain(draw(m, 100, 12, now=self.BASE + 400)))
        self.assertIn("tool 6m", text)
        self.assertNotIn("quiet", text)

    def test_silence_during_a_server_side_tool_is_not_an_alarm(self):
        call = rec("assistant", [{"type": "server_tool_use", "id": "s1", "name": "advisor",
                                  "input": {}}])
        call["message"]["id"] = "m1"
        tracker, path = self.with_transcript([rec("user", "design it"), call])
        m = hw.build_model(self.claude_snap(), tracker, self.BASE + 400)
        row = self.row(m)
        self.assertEqual((row["quiet"], row["tool_running"]), (400.0, True))
        self.assertEqual(row["details"][0][:2], ("⚙", "advisor"))
        self.assertEqual(m["needs"], [])
        answer = rec("assistant", [{"type": "advisor_tool_result", "tool_use_id": "s1",
                                    "content": {}}])
        answer["message"]["id"] = "m1"
        write_jsonl(path, [answer], mode="a")
        os.utime(path, (self.BASE + 401, self.BASE + 401))
        m = hw.build_model(self.claude_snap(), tracker, self.BASE + 800)
        self.assertFalse(self.row(m)["tool_running"])
        self.assertEqual([n["kind"] for n in m["needs"]], ["quiet"])  # now it is a real silence

    def test_waiting_agent_shows_its_workflow_and_background_commands(self):
        done = rec("assistant", [{"type": "text", "text": "Both are running."}])
        done["message"]["stop_reason"] = "end_turn"
        tracker, path = self.with_transcript([rec("user", "go"), *launch_workflow(),
                                              *launch_command(), done])
        run = os.path.join(path[:-6], "subagents", "workflows", "wf_1-a")
        write_journal(run, [
            {"type": "launched"},
            {"type": "started", "agentId": "a1", "label": "check parser", "phase": "Check"},
            {"type": "started", "agentId": "a2", "label": "check lexer", "phase": "Check"},
            {"type": "result", "agentId": "a1", "result": {}}],
            {"a1": self.BASE + 50, "a2": self.BASE + 190})
        row = self.row(hw.build_model(self.claude_snap(), tracker, self.BASE + 200))
        self.assertEqual(row["status"], "waiting")
        self.assertIsNone(row["quiet"])  # a workflow agent wrote something 10s ago
        self.assertEqual([g for g, _, _ in row["details"]], ["◆", "▹", "↳", "❯"])
        self.assertEqual(row["details"][0][1],
                         "nightly-checks 3m · Check · 1 running, 1 done: check lexer 10s")
        self.assertEqual(row["details"][1][1], "in background: Build the docs 3m")
        # a workflow whose agents have all gone silent is worth a marker
        row = self.row(hw.build_model(self.claude_snap(), tracker, self.BASE + 600))
        self.assertEqual(row["quiet"], 410.0)

    def test_background_work_is_in_the_detail_view_with_its_last_output(self):
        with tempfile.NamedTemporaryFile("w", suffix=".output", delete=False) as f:
            f.write("page 1\n\x1b[32mpage 41 of 90\x1b[0m\r\n\n")
        self.addCleanup(os.unlink, f.name)
        tracker, _ = self.with_transcript([rec("user", "go"), *launch_workflow(),
                                           *launch_command(output=f.name)])
        m = hw.build_model(self.claude_snap(), tracker, self.BASE + 60)
        ui = hw.UI()
        ui.sync(m, 0)
        ui.view, ui.selected = "detail", "w1:p1"
        text = "\n".join(hw.render(hw.build_frame(m, ui, 80, 40, self.BASE + 60).lines,
                                   color=False))
        self.assertIn("workflow nightly-checks", text)
        self.assertIn("◆ starting", text)
        self.assertIn("in background (1)", text)
        self.assertIn("▹ Build the docs  1m", text)
        self.assertIn("page 41 of 90", text)
        self.assertNotIn("\x1b", text)

    def test_idle_time_ignores_a_touched_file(self):
        # Session files get their mtime bumped with no new content. Idle time must
        # come from the last dated record, not from the file's mtime.
        tracker, path = self.with_transcript([rec("user", "go"), rec("assistant", [
            {"type": "text", "text": "All done."}])])
        os.utime(path, (self.BASE + 7190, self.BASE + 7190))
        row = self.row(hw.build_model(self.claude_snap("idle"), tracker, self.BASE + 7200))
        self.assertEqual(row["elapsed"], 7200.0)
        os.utime(path, (self.BASE + 7250, self.BASE + 7250))
        row = self.row(hw.build_model(self.claude_snap("idle"), tracker, self.BASE + 7260))
        self.assertEqual(row["elapsed"], 7260.0)

    def test_new_bytes_count_as_activity_even_without_a_timestamp(self):
        tracker, path = self.with_transcript([rec("user", "go"), rec("assistant", [
            {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "make"}}])])
        hw.build_model(self.claude_snap(), tracker, self.BASE + 10)
        write_jsonl(path, [{"type": "mode", "mode": "normal"}], mode="a")
        os.utime(path, (self.BASE + 500, self.BASE + 500))
        row = self.row(hw.build_model(self.claude_snap(), tracker, self.BASE + 560))
        self.assertIsNone(row["quiet"])  # 60s since the write, not 560s since the record
        row = self.row(hw.build_model(self.claude_snap(), tracker, self.BASE + 700))
        self.assertEqual(row["quiet"], 200.0)

    def test_cache_time_left_counts_from_the_last_response(self):
        said = rec("assistant", [{"type": "text", "text": "Done."}],
                   timestamp="2026-11-28T21:00:00.000Z")
        said["message"]["usage"]["cache_creation"] = {"ephemeral_1h_input_tokens": 500}
        tracker, _ = self.with_transcript([rec("user", "go"), said])
        at = hw.parse_ts("2026-11-28T21:00:00.000Z")
        snap = self.claude_snap("idle")
        self.assertEqual(self.row(hw.build_model(snap, tracker, at + 600))["cache_left"], 3000.0)
        self.assertEqual(self.row(hw.build_model(snap, tracker, at + 4000))["cache_left"], -400.0)

    def test_closed_panes_are_forgotten(self):
        tracker = hw.Tracker()
        hw.build_model(self.SNAP, tracker, 100.0)
        hw.build_model({"workspaces": [], "panes": []}, tracker, 101.0)
        self.assertEqual((tracker.status, tracker.shown), ({}, {}))


class EventLogTests(unittest.TestCase):
    def setUp(self):
        self.tracker = hw.Tracker()
        self.tracker.primed = True

    def note(self, status, now, pane="w1:p1"):
        self.tracker.note({"pane_id": pane, "status": status, "ws": "proj", "tag": "p1",
                           "title": "Build it"}, now)

    def log(self):
        return [(e["old"], e["new"], e["after"]) for e in self.tracker.events]

    def test_state_changes_are_logged_with_time_spent(self):
        self.note("working", 0.0)
        self.note("working", 30.0)
        self.note("blocked", 100.0)
        self.note("working", 160.0)
        self.note("done", 400.0)
        self.assertEqual(self.log(), [(None, "working", None), ("working", "blocked", 100.0),
                                      ("blocked", "working", 60.0), ("working", "done", 240.0)])

    def test_first_snapshot_logs_nothing(self):
        tracker = hw.Tracker()
        hw.build_model(ModelTests.SNAP, tracker, 100.0)
        self.assertEqual(list(tracker.events), [])
        self.assertTrue(tracker.primed)

    def test_working_and_waiting_are_one_state(self):
        self.note("working", 0.0)
        self.note("waiting", 100.0)
        self.note("working", 200.0)
        self.assertEqual(self.log(), [(None, "working", None)])

    def test_looking_at_a_done_agent_is_not_an_event(self):
        self.note("done", 0.0)
        self.note("idle", 50.0)
        self.note("unknown", 60.0)
        self.note("idle", 70.0)
        self.assertEqual(self.log(), [(None, "done", None)])

    def test_brief_flaps_collapse(self):
        self.note("working", 0.0)
        self.note("idle", 100.0)
        self.note("working", 102.0)   # back within the merge window: both entries vanish
        self.assertEqual(self.log(), [(None, "working", None)])
        self.note("idle", 200.0)
        self.note("blocked", 203.0)   # went somewhere else: one entry, original start
        self.assertEqual(self.log()[-1], ("working", "blocked", 98.0))
        self.assertEqual(len(self.tracker.events), 2)

    def test_closed_agent_is_logged_as_gone(self):
        self.note("working", 0.0)
        self.tracker.forget(set(), 500.0)
        self.assertEqual(self.log()[-1], ("working", "gone", 500.0))
        self.assertEqual(self.tracker.shown, {})

    def test_new_agent_is_logged_once_its_state_is_known(self):
        self.note("unknown", 0.0)
        self.assertEqual(self.log(), [])
        self.note("unknown", 10.0)
        self.note("idle", 20.0)
        self.assertEqual(self.log(), [(None, "idle", None)])
        self.note("unknown", 30.0, pane="w1:p2")
        self.tracker.forget({"w1:p1"}, 40.0)  # closed before Herdr could classify it
        self.assertEqual(len(self.log()), 1)

    def test_log_is_bounded(self):
        for i in range(hw.MAX_EVENTS * 2 + 10):
            self.note("blocked" if i % 2 else "working", i * 60.0)
        self.assertEqual(len(self.tracker.events), hw.MAX_EVENTS)


if __name__ == "__main__":
    unittest.main()
