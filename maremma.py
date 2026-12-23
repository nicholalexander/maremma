#!/usr/bin/env python3
"""maremma - a live terminal dashboard for every agent in a Herdr session.

Named after the Maremma sheepdog, a livestock guardian: it does not herd,
it stays with the flock and watches. Herdr moves the agents; maremma watches them.

Run it in any Herdr pane:

    python3 ~/work/maremma/maremma.py

It polls `herdr api snapshot` for spaces, panes and agent states, and reads
each Claude Code session transcript (~/.claude/projects/*/<session>.jsonl)
to show what the agent is doing: current tool, last prompt, context size,
prompt-cache time left, live subagents, workflow runs and background commands. A
background thread adds git state per space and what is running in shell panes.

On its own it only watches. It acts on another pane only when you ask:
jumping to an agent (a number key, `g` or a click) and sending it a prompt (`p`).

Keys: 1-9 jump to an agent, up/down select, enter peek, g go, p prompt,
      z zoom this pane, r refresh, q quit.
Flags: --interval SECONDS, --no-mouse, --once (print one plain frame and exit).
"""

import argparse
import collections
import glob
import json
import os
import re
import select
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import unicodedata
from datetime import datetime

HOME = os.path.expanduser("~")
CLAUDE_PROJECTS = os.path.join(HOME, ".claude", "projects")
INITIAL_TAIL = 512 * 1024
MAX_TAIL = 64 * 1024 * 1024
PROMPT_TAIL = 8 * 1024 * 1024   # how far back to look for the last human prompt
SUBAGENT_STALE_S = 30 * 60
QUIET_WARN_S = 90
QUIET_ALARM_S = 300
WAITING_AFTER_S = 5      # main turn ended this long ago while Herdr still says working
CTX_WARN, CTX_ALARM = 600_000, 850_000
CACHE_WARN_S = 600       # prompt cache about to go cold
GIT_INTERVAL_S = 15
SHELL_INTERVAL_S = 5
GIT_TIMEOUT_S = 4
EVENT_MERGE_S = 5        # state flaps shorter than this collapse into one event
MAX_EVENTS = 200
MAX_EVENT_ROWS = 8
FLASH_S = 6
MUTE_S = 0.8             # after a refused prompt, swallow typing until this long a pause
MAX_INPUT_CHARS = 4000
OUTPUT_TAIL = 4096       # how much of a background command's output to look at

# Transcript record types that are large and carry nothing we display.
SKIP_PREFIXES = (
    b'{"type":"api-request',
    b'{"type":"data-flow',
    b'{"type":"file-history',
    b'{"type":"atis-latch',
    b'{"type":"session-owner',
)

STYLE = {"working": "33", "waiting": "36", "blocked": "1;31", "done": "32", "idle": "2",
         "unknown": "35", "gone": "2", "quiet": "33"}
SYMBOL = {"waiting": "◌", "blocked": "▲", "done": "✓", "idle": "○", "unknown": "?",
          "gone": "×", "quiet": "!"}
SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
# Who gets extra detail lines first when the pane is short.
PRIORITY = {"blocked": 0, "working": 1, "waiting": 2, "done": 3, "unknown": 4, "idle": 5}
DIM, BOLD = "2", "1"
INTERRUPTED = "[Request interrupted by user"  # Claude Code writes this as a user message


# ---------------------------------------------------------------- text utils

def char_width(ch):
    o = ord(ch)
    if o < 32 or 0x7F <= o < 0xA0 or o in (0x200B, 0x200D, 0xFE0F):
        return 0
    if unicodedata.combining(ch):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in "WF" else 1


def display_width(s):
    return sum(char_width(c) for c in s)


def clip(s, width):
    """Truncate s to at most `width` terminal columns, adding an ellipsis."""
    if width <= 0:
        return ""
    if display_width(s) <= width:
        return s
    out, used = [], 0
    for c in s:
        w = char_width(c)
        if used + w > width - 1:
            break
        out.append(c)
        used += w
    return "".join(out) + "…"


def clip_left(s, width):
    """Keep the end of s in `width` columns, marking the cut at the start."""
    if width <= 0:
        return ""
    if display_width(s) <= width:
        return s
    out, used = [], 0
    for c in reversed(s):
        w = char_width(c)
        if used + w > width - 1:
            break
        out.append(c)
        used += w
    return "…" + "".join(reversed(out))


def clean(s):
    """Collapse whitespace and drop control characters."""
    return " ".join("".join(c if c >= " " or c in "\n\t" else " " for c in str(s)).split())


def wrap(text, width, max_lines):
    """Word-wrap to display width. Blank lines are dropped; a cut ends in an ellipsis."""
    if width <= 0 or max_lines <= 0:
        return []
    lines = []
    for para in str(text).splitlines():
        cur = ""
        for word in clean(para).split(" "):
            if not word:
                continue
            if display_width(word) > width:  # a token wider than the pane: hard split
                if cur:
                    lines.append(cur)
                cur = ""
                for ch in word:
                    if display_width(cur) + char_width(ch) > width:
                        lines.append(cur)
                        cur = ""
                    cur += ch
                continue
            candidate = word if not cur else cur + " " + word
            if display_width(candidate) <= width:
                cur = candidate
            else:
                lines.append(cur)
                cur = word
        if cur:
            lines.append(cur)
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        lines[-1] = clip(lines[-1] + " …", width)
    return lines


def snippet(text):
    """First meaningful line of a markdown message."""
    for line in str(text).splitlines():
        s = line.strip().lstrip("#>*-• ").replace("**", "").replace("`", "").strip()
        if s:
            return clean(s)[:300]
    return ""


def tidy_prompt(text):
    """Make a prompt readable; agent-to-agent messages become '✉ sender: summary'."""
    text = clean(text)
    m = re.search(r'<(?:teammate-message|agent-message)\b([^>]*)>', text)
    if m:
        attrs = dict(re.findall(r'([\w-]+)="([^"]*)"', m.group(1)))
        sender = attrs.get("teammate_id") or attrs.get("from") or "agent"
        summary = attrs.get("summary") or clean(text[m.end():].split("</")[0])
        kind = re.match(r'\{\s*"type"\s*:\s*"([\w-]+)"', summary)
        if kind:  # machine-to-machine notice: its type says enough
            summary = kind.group(1).replace("_", " ")
        return f"✉ {sender}: {summary}".rstrip(": ")[:400]
    return text[:400]


def is_human_prompt(text):
    """True for something a person typed, not a command wrapper or agent message."""
    text = str(text).lstrip()
    return bool(text) and not text.startswith(
        ("<", "Another Claude session sent a message", INTERRUPTED))


def fmt_duration(seconds):
    if seconds is None:
        return "—"
    s = max(0, int(seconds))
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m"
    if s < 86400:
        return f"{s // 3600}h{(s % 3600) // 60:02d}"
    return f"{s // 86400}d"


def fmt_tokens(n):
    if not n:
        return ""
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1000:
        return f"{round(n / 1000)}k"
    return str(n)


def parse_ts(ts):
    try:
        return datetime.fromisoformat(str(ts).replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError):
        return None


def short_path(path):
    path = str(path or "")
    return "~" + path[len(HOME):] if path == HOME or path.startswith(HOME + os.sep) else path


def summarize_tool(name, inp):
    """One-line description of a tool call."""
    inp = inp if isinstance(inp, dict) else {}
    name = str(name or "tool")
    if name == "Bash":
        return "Bash: " + clean(inp.get("description") or inp.get("command") or "")
    if name in ("Read", "Edit", "Write", "NotebookEdit"):
        path = inp.get("file_path") or inp.get("notebook_path") or ""
        return f"{name} {os.path.basename(str(path))}".strip()
    if name in ("Grep", "Glob"):
        return f"{name} {clean(inp.get('pattern') or '')}".strip()
    if name in ("Agent", "Task"):
        return "Agent: " + clean(inp.get("description") or inp.get("name") or "")
    if name == "AskUserQuestion":
        qs = inp.get("questions") or [{}]
        first = qs[0] if isinstance(qs[0], dict) else {}
        return "asks: " + clean(first.get("question") or "")
    if name == "ExitPlanMode":
        title = snippet(inp.get("plan") or "")
        return "plan to approve" + (": " + title if title else "")
    if name == "Skill":
        return f"Skill {clean(inp.get('skill') or '')}".strip()
    if name.startswith("mcp__"):
        parts = name.split("__")
        return ":".join(parts[1:]) if len(parts) > 2 else name
    for key in ("description", "query", "prompt", "url", "message"):
        if inp.get(key):
            return f"{name}: {clean(inp[key])}"
    return name


def describe_tool(name, inp):
    """Longer description of a tool call, for when it is waiting on the user."""
    inp = inp if isinstance(inp, dict) else {}
    if name == "Bash" and inp.get("command"):
        desc = clean(inp.get("description") or "")
        return (desc + " — $ " if desc else "$ ") + clean(inp["command"])[:1500]
    if name == "AskUserQuestion":
        parts = []
        for q in inp.get("questions") or []:
            if not isinstance(q, dict):
                continue
            labels = [clean(o.get("label") or "") for o in q.get("options") or []
                      if isinstance(o, dict)]
            parts.append(clean(q.get("question") or "") +
                         (" [" + " / ".join(x for x in labels if x) + "]" if labels else ""))
        if parts:
            return " · ".join(parts)[:1500]
    if name == "ExitPlanMode" and inp.get("plan"):
        # Headings and blank lines go; the first lines of a plan say what it is for.
        lines = [snippet(line) for line in str(inp["plan"]).splitlines()]
        return "plan to approve: " + " · ".join(x for x in lines if x)[:1500]
    if name in ("Read", "Edit", "Write", "NotebookEdit"):
        path = inp.get("file_path") or inp.get("notebook_path")
        if path:
            return f"{name} {short_path(path)}"
    return summarize_tool(name, inp)


# -------------------------------------------------------------------- input

ARROWS = {b"A": "up", b"B": "down", b"C": "right", b"D": "left"}
PASTE_START, PASTE_END = b"\x1b[200~", b"\x1b[201~"


def parse_input(buf, final=False):
    """Split raw terminal bytes into events; returns (events, unconsumed bytes).

    Events are ("text", str), ("paste", str), ("key", name) and
    ("mouse", (button, x, y, pressed)). An incomplete escape sequence or UTF-8
    character is left unconsumed unless `final` says no more bytes are coming.
    """
    events, text, i, n = [], bytearray(), 0, len(buf)

    def flush():
        if text:
            s = bytes(text).decode("utf-8", "ignore")
            if s:
                events.append(("text", s))
            text.clear()

    while i < n:
        b = buf[i]
        if b == 0x1B:
            flush()
            if buf.startswith(PASTE_START, i):
                end = buf.find(PASTE_END, i + len(PASTE_START))
                if end < 0:
                    if not final:
                        break
                    end = n
                events.append(("paste", buf[i + len(PASTE_START):end].decode("utf-8", "ignore")))
                i = min(n, end + len(PASTE_END))
                continue
            if i + 1 >= n:
                if not final:
                    break
                events.append(("key", "esc"))
                i += 1
                continue
            if buf[i + 1] in (0x5B, 0x4F):  # CSI or SS3
                j = i + 2
                while j < n and not 0x40 <= buf[j] <= 0x7E:
                    j += 1
                if j >= n:
                    if not final:
                        break
                    i = n  # a broken sequence at the very end: drop it
                    continue
                seq, fin = buf[i + 2:j], buf[j:j + 1]
                if seq.startswith(b"<") and fin in (b"M", b"m"):
                    try:
                        button, x, y = (int(part) for part in seq[1:].split(b";"))
                        events.append(("mouse", (button, x, y, fin == b"M")))
                    except ValueError:
                        pass
                elif fin in ARROWS:
                    events.append(("key", ARROWS[fin]))
                i = j + 1
                continue
            events.append(("key", "esc"))
            i += 1
            continue
        if b in (0x0D, 0x0A):
            flush()
            events.append(("key", "enter"))
        elif b in (0x7F, 0x08):
            flush()
            events.append(("key", "backspace"))
        elif b == 0x03:
            flush()
            events.append(("key", "ctrl-c"))
        elif b == 0x15:
            flush()
            events.append(("key", "ctrl-u"))
        elif b < 0x20:
            flush()
        else:
            text.append(b)
        i += 1

    rest = bytes(buf[i:])
    if text:
        raw = bytes(text)
        try:
            events.append(("text", raw.decode("utf-8")))
        except UnicodeDecodeError as exc:
            cut_ok = exc.reason == "unexpected end of data" and not final and not rest
            head = raw[:exc.start] if cut_ok else raw
            s = head.decode("utf-8", "ignore")
            if s:
                events.append(("text", s))
            if cut_ok:
                rest = raw[exc.start:]  # half a character: wait for the other half
    return events, rest


class UI:
    """What the user has selected and which view or input is open.

    `handle` turns one input event into a list of actions for the main loop:
    ("quit",), ("refresh",), ("zoom",), ("jump", pane_id), ("send", pane_id, text).
    It never talks to Herdr itself, so it can be tested without one.
    """

    def __init__(self):
        self.view = "list"      # "list" | "detail"
        self.selected = None    # pane id
        self.input = None       # {"pane", "label", "text"} while typing a prompt
        self.choosing = False   # "p" was pressed with nothing selected: waiting for a number
        self.mute_until = 0.0   # swallow a typing burst that was meant for a prompt line
        self.flash = None       # (message, style, expires_at)
        self.order = []         # pane ids in display order
        self.rows = {}          # pane id -> agent row
        self.targets = []       # per screen row: None | ("jump", pane) | ("back",)
        self.peek = None        # (pane id, [screen lines])

    def sync(self, model, now):
        """Adopt a new model; drop a selection or input whose agent is gone."""
        self.order = list(model["order"]) if model else []
        self.rows = {a["pane_id"]: a for ws in (model["workspaces"] if model else [])
                     for a in ws["agents"]}
        if self.input and self.input["pane"] not in self.rows:
            self.say(f"{self.input['label']} is gone — prompt not sent", "1;31", now)
            self.input = None
            self.mute_until = now + MUTE_S  # the user may still be typing it
        if self.selected not in self.rows:
            self.selected = None
            self.view = "list"

    def say(self, message, style, now):
        self.flash = (clean(message), style, now + FLASH_S)

    def label(self, pane_id):
        row = self.rows.get(pane_id)
        return f"{row['ws']}·{row['tag']}" if row else str(pane_id)

    def _move(self, step):
        if not self.order:
            return
        if self.selected not in self.order:
            self.selected = self.order[0 if step > 0 else -1]
        else:
            i = self.order.index(self.selected) + step
            self.selected = self.order[max(0, min(len(self.order) - 1, i))]

    def _open_input(self, now):
        """Open the prompt line for the selected agent, or refuse and say why.

        A refusal mutes the keyboard for the rest of the typing burst: the user
        may already be typing the prompt, and those letters must not run as commands.
        """
        row = self.rows.get(self.selected)
        if not row:
            if self.order:
                self.choosing = True
            else:
                self.say("no agents to prompt", "33", now)
                self.mute_until = now + MUTE_S
        elif row["status"] == "blocked":
            self.say(f"{self.label(self.selected)} is waiting on an approval — press g to go "
                     "and answer it", "33", now)
            self.mute_until = now + MUTE_S
        else:
            self.input = {"pane": self.selected, "label": self.label(self.selected), "text": ""}

    def _choose(self, kind, value, now):
        """After "p" with nothing selected: a number picks the agent, anything else cancels."""
        self.choosing = False
        if kind == "text" and value[:1] in "0123456789" and value[:1]:
            idx = (int(value[0]) - 1) % 10
            if idx < len(self.order):
                self.selected = self.order[idx]
                self._open_input(now)
                if self.input is not None:
                    self._handle_input("text", value[1:], now)
                return []
        if not (kind == "key" and value == "esc"):
            self.say("prompt cancelled — press p, then an agent's number", "33", now)
            self.mute_until = now + MUTE_S
        return []

    def handle(self, event, now):
        kind, value = event
        if kind == "mouse":
            button, _x, y, pressed = value
            if self.input or not pressed or button != 0:
                return []  # only a plain left press; never while typing
            target = self.targets[y - 1] if 0 < y <= len(self.targets) else None
            if not target:
                return []
            if target[0] == "back":
                self.view = "list"
                return []
            return [target]
        if self.input is not None:
            return self._handle_input(kind, value, now)
        if now < self.mute_until:
            self.mute_until = now + MUTE_S  # still typing: keep swallowing
            return []
        if self.choosing:
            return self._choose(kind, value, now)
        if kind == "paste":
            return []  # a paste outside the prompt line must never run as commands
        if kind == "text":
            actions = []
            for pos, ch in enumerate(value):
                actions += self._command(ch, now)
                rest = value[pos + 1:]
                if self.input is not None:  # "p" opened the prompt: the rest is its text
                    self._handle_input("text", rest, now)
                    break
                if self.choosing:           # "p" is waiting for a number
                    if rest:
                        self._choose("text", rest, now)
                    break
                if now < self.mute_until:   # "p" was refused: drop what was typed after it
                    break
            return actions
        return self._key(value, now)

    def _handle_input(self, kind, value, now):
        entry = self.input
        if kind in ("text", "paste"):
            entry["text"] = (entry["text"] + " ".join(str(value).splitlines()))[:MAX_INPUT_CHARS]
        elif value == "enter":
            text = entry["text"].strip()
            if not text:
                self.say("nothing to send", "33", now)
                return []
            self.input = None
            return [("send", entry["pane"], text)]
        elif value in ("esc", "ctrl-c"):
            self.input = None
        elif value == "backspace":
            entry["text"] = entry["text"][:-1]
        elif value == "ctrl-u":
            entry["text"] = ""
        return []

    def _command(self, ch, now):
        if ch in "0123456789":
            idx = (int(ch) - 1) % 10
            if idx < len(self.order):
                self.selected = self.order[idx]
                return [("jump", self.order[idx])]
            return []
        if ch == "q":
            if self.view == "detail":
                self.view = "list"
                return []
            return [("quit",)]
        if ch == "r":
            return [("refresh",)]
        if ch == "z":
            return [("zoom",)]
        if ch == "j":
            return self._key("down", now)
        if ch == "k":
            return self._key("up", now)
        if ch in "el":
            return self._key("right", now)
        if ch == "h":
            return self._key("left", now)
        if ch == "g":
            if self.selected:
                return [("jump", self.selected)]
            self.say("select an agent first (up/down), or press its number", "33", now)
        elif ch == "p":
            self._open_input(now)
        return []

    def _key(self, key, now):
        if key == "ctrl-c":
            return [("quit",)]
        if key == "down":
            self._move(1)
        elif key == "up":
            self._move(-1)
        elif key in ("enter", "right"):
            if self.view == "detail" and key == "enter":
                return [("jump", self.selected)] if self.selected else []
            if not self.selected:
                self._move(1)
            if self.selected:
                self.view = "detail"
        elif key in ("esc", "left"):
            if self.view == "detail":
                self.view = "list"
            elif key == "esc":
                self.selected = None
        return []


# ------------------------------------------------------------- transcripts

class Transcript:
    """Incremental reader for one Claude Code session .jsonl file."""

    def __init__(self, path):
        self.path = path
        self.offset = None
        self.buf = b""
        self.mtime = None
        self._reset()

    def _reset(self):
        self.model = None
        self.ctx_tokens = None
        self.last_prompt = None   # what Claude Code recorded as the last prompt
        self.human_prompt = None  # the last thing a person typed, including queued messages
        self.turn_start = None
        self.turn_end = None      # set while the main loop has finished its turn
        self.event = None         # ("tool" | "text", description) - the latest thing it did
        self.last_text = None     # first line of the latest thing it said
        self.last_text_full = None
        self.pending = {}         # tool_use_id -> (summary, detail), calls with no result yet
        self.server_tool = None   # (tool_use_id, message id): a call running on the API side
        self.tasks = {}           # task id -> background command, monitor or workflow run
        self.last_request = None  # time of the latest model response
        self.cache_ttl = None     # prompt-cache lifetime in seconds, when known
        self.seen_assistant = False
        # When something was last written. Not the file's mtime: session files get
        # touched without new content, which would make every idle agent look fresh.
        self.activity = None

    def poll(self):
        try:
            st = os.stat(self.path)
        except OSError:
            return
        self.mtime = st.st_mtime
        if self.offset is None or st.st_size < self.offset:
            self._initial(st.st_size)
            if self.activity is None:
                self.activity = st.st_mtime  # nothing dated in the tail: best guess
            return
        if st.st_size == self.offset:
            return
        with open(self.path, "rb") as f:
            f.seek(self.offset)
            data = f.read()
        self.offset += len(data)
        self._feed(data)
        self.activity = max(self.activity or 0, st.st_mtime)  # real bytes arrived just now

    def _initial(self, size):
        """Read the tail, widening until it holds an assistant turn and a human prompt."""
        chunk = INITIAL_TAIL
        while True:
            start = max(0, size - chunk)
            with open(self.path, "rb") as f:
                f.seek(start)
                data = f.read()
            self._reset()
            self.buf = b""
            self.offset = start + len(data)
            if start > 0:  # drop the partial first line
                nl = data.find(b"\n")
                data = data[nl + 1:] if nl >= 0 else b""
            self._feed(data)
            if start == 0 or chunk >= MAX_TAIL:
                return
            if self.seen_assistant and self.turn_start and (
                    self.human_prompt or chunk >= PROMPT_TAIL):
                return
            chunk *= 4

    def _feed(self, data):
        lines = (self.buf + data).split(b"\n")
        self.buf = lines.pop()
        for line in lines:
            if not line or line.startswith(SKIP_PREFIXES):
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if isinstance(rec, dict):
                try:
                    self._record(rec)
                except (AttributeError, TypeError, KeyError, IndexError, ValueError):
                    continue  # tolerate format drift: every field is optional

    def _record(self, rec):
        kind = rec.get("type")
        if rec.get("timestamp"):
            ts = parse_ts(rec["timestamp"])
            if ts and ts > (self.activity or 0):
                self.activity = ts
        if kind == "last-prompt":
            if rec.get("lastPrompt"):
                self.last_prompt = tidy_prompt(rec["lastPrompt"])
            return
        if kind == "queue-operation":
            # Read notices on every operation, not only "enqueue": a quick command can end
            # before its launch is on record, and then only the later copy finds the task.
            self._task_notice(rec.get("content"))
            if rec.get("operation") == "enqueue" and is_human_prompt(rec.get("content") or ""):
                self.human_prompt = str(rec["content"]).strip()[:2000]
            return
        if kind == "attachment":
            self._attachment(rec.get("attachment") or {}, parse_ts(rec.get("timestamp")))
            return
        if rec.get("isSidechain"):
            return
        if kind == "system":
            if rec.get("subtype") == "turn_duration" and self.turn_end is None:
                self.turn_end = parse_ts(rec.get("timestamp"))
            return
        msg = rec.get("message") or {}
        content = msg.get("content")
        if kind == "assistant":
            self.seen_assistant = True
            ts = parse_ts(rec.get("timestamp"))
            self.turn_end = ts if msg.get("stop_reason") == "end_turn" else None
            if msg.get("model") and not str(msg["model"]).startswith("<"):
                self.model = msg["model"]
            usage = msg.get("usage") or {}
            total = sum(int(usage.get(k) or 0) for k in (
                "input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
            if total:
                self.ctx_tokens = total
                if ts:
                    self.last_request = ts
            created = usage.get("cache_creation") or {}
            if int(created.get("ephemeral_1h_input_tokens") or 0) > 0:
                self.cache_ttl = 3600
            elif int(created.get("ephemeral_5m_input_tokens") or 0) > 0:
                self.cache_ttl = 300
            if self.server_tool and self.server_tool[1] != msg.get("id"):
                self.server_tool = None  # its message ended without a result: abandoned
            for block in content if isinstance(content, list) else []:
                if block.get("type") == "server_tool_use":
                    self.server_tool = (block.get("id"), msg.get("id"))
                    self.event = ("tool", summarize_tool(block.get("name"), block.get("input")))
                elif self.server_tool and block.get("tool_use_id") == self.server_tool[0]:
                    self.server_tool = None
                elif block.get("type") == "text" and (block.get("text") or "").strip():
                    text = snippet(block["text"])
                    if text:
                        self.last_text = text
                        self.last_text_full = str(block["text"]).strip()[:4000]
                        self.event = ("text", text)
                elif block.get("type") == "tool_use":
                    summary = summarize_tool(block.get("name"), block.get("input"))
                    detail = describe_tool(block.get("name"), block.get("input"))
                    self.pending[block.get("id")] = (summary, detail)
                    self.event = ("tool", summary)
        elif kind == "user":
            self.server_tool = None
            texts = []
            if isinstance(content, str):
                texts = [content] if content.strip() else []
            else:
                for block in content if isinstance(content, list) else []:
                    if block.get("type") == "tool_result":
                        call = self.pending.pop(block.get("tool_use_id"), None)
                        self._task_result(rec.get("toolUseResult"), call,
                                          parse_ts(rec.get("timestamp")))
                        self.turn_end = None
                    elif block.get("type") == "text":
                        texts.append(block.get("text") or "")
            if texts and not rec.get("isMeta") and not rec.get("isCompactSummary"):
                ts = parse_ts(rec.get("timestamp"))
                if ts:
                    self.turn_start = ts
                # An interrupt is written as a message, but it ends the turn.
                self.turn_end = ts if texts[0].startswith(INTERRUPTED) else None
                self.pending.clear()
                self._task_notice(texts[0])
                if is_human_prompt(texts[0]):
                    self.human_prompt = str(texts[0]).strip()[:2000]

    # ---- background work: it outlives the call that started it, so it is tracked from
    # the launch result to a notice saying it ended (or to the TaskStop that ended it).

    def _task_result(self, result, call, ts):
        """Pick a launch or a stop out of a tool call's structured result."""
        if not isinstance(result, dict):
            return
        name = re.sub(r"^(Bash|Monitor|Workflow): ", "", call[0]) if call else ""
        if result.get("backgroundTaskId"):
            self._task_start(result["backgroundTaskId"], "command", name, ts,
                             output=result.get("backgroundOutputPath"))
        elif result.get("taskType") == "local_workflow" and result.get("taskId"):
            self._task_start(result["taskId"], "workflow", result.get("workflowName") or name,
                             ts, run=result.get("runId"))
        elif result.get("taskId") and "persistent" in result:
            limit = None if result["persistent"] else result.get("timeoutMs")
            self._task_start(result["taskId"], "monitor", name, ts,
                             until=ts + limit / 1000 if ts and limit else None)
        elif result.get("task_id") and str(result.get("message")).startswith("Successfully stopped"):
            self.tasks.pop(result["task_id"], None)

    def _task_start(self, task_id, kind, name, ts, run=None, output=None, until=None):
        self.tasks[task_id] = {"kind": kind, "name": clean(name) or kind, "since": ts,
                               "run": run, "output": output, "until": until}

    def _task_notice(self, text):
        """Drop a task when a notification says it ended. Progress notices have no status."""
        text = str(text or "").lstrip()
        if not text.startswith("<task-notification>"):
            return
        head = text.split("<summary>")[0]
        task = re.search(r"<task-id>([\w-]+)</task-id>", head)
        if task and re.search(r"<status>(completed|failed|killed|stopped)</status>", head):
            self.tasks.pop(task.group(1), None)

    def _attachment(self, att, ts):
        if att.get("hookName") in ("SessionStart:startup", "SessionStart:resume"):
            self.tasks.clear()  # a new Claude Code process: the old one's tasks died with it
        elif att.get("type") == "queued_command":
            self._task_notice(att.get("prompt"))
        elif att.get("type") == "task_status" and att.get("taskId"):
            # Written after a compaction; also recovers a launch from before our tail.
            if att.get("status") != "running":
                self.tasks.pop(att["taskId"], None)
            elif att["taskId"] not in self.tasks:
                flow = att.get("workflow") or {}
                kind = {"local_bash": "command", "local_workflow": "workflow"}.get(
                    att.get("taskType"))
                if kind:
                    self._task_start(att["taskId"], kind,
                                     flow.get("name") or att.get("description") or "", ts,
                                     run=flow.get("runId"), output=att.get("outputFilePath"))

    def live_tasks(self, now):
        return [t for t in self.tasks.values() if not t["until"] or now < t["until"]]


class Subagents:
    """Subagent metadata for one session (<session>/subagents/*.meta.json)."""

    def __init__(self, transcript_path):
        self.dir = os.path.join(transcript_path[: -len(".jsonl")], "subagents")
        self.finished = set()
        self.live = []  # [(name, mtime)], most recently active first

    def scan(self, now):
        live = []
        try:
            names = os.listdir(self.dir)
        except OSError:
            self.live = []
            return
        for fname in names:
            if not fname.endswith(".meta.json") or fname in self.finished:
                continue
            base = fname[: -len(".meta.json")]
            try:
                with open(os.path.join(self.dir, fname)) as f:
                    meta = json.load(f)
                mtime = os.stat(os.path.join(self.dir, base + ".jsonl")).st_mtime
            except (OSError, ValueError):
                continue
            if not isinstance(meta, dict):
                continue
            if meta.get("finished"):
                self.finished.add(fname)
                continue
            if now - mtime > SUBAGENT_STALE_S:
                continue  # never marked finished, but long dead
            name = meta.get("name") or meta.get("description") or meta.get("agentType") or base
            live.append((clean(name), mtime))
        live.sort(key=lambda item: -item[1])
        self.live = live


class WorkflowRun:
    """Progress of one workflow run, from <session>/subagents/workflows/<run>/.

    Its journal has a "started" and later a "result" record per agent. The agents'
    meta files are no use here: they are never marked finished.
    """

    def __init__(self, path):
        self.dir = path
        self.offset = 0
        self.buf = b""
        self.running = {}   # agent id -> (label, phase)
        self.done = 0
        self.phase = ""

    def scan(self):
        try:
            with open(os.path.join(self.dir, "journal.jsonl"), "rb") as f:
                f.seek(self.offset)
                data = f.read()
        except OSError:
            return
        self.offset += len(data)
        lines = (self.buf + data).split(b"\n")
        self.buf = lines.pop()
        for line in lines:
            try:
                rec = json.loads(line)
                kind, agent = rec.get("type"), rec.get("agentId")
            except (ValueError, AttributeError):
                continue
            if kind == "started" and agent:
                self.running[agent] = clean(rec.get("label") or "agent")
                self.phase = clean(rec.get("phase") or "") or self.phase
            elif kind != "started" and self.running.pop(agent, None):
                self.done += 1

    def agents(self):
        """[(label, last write)] of the running agents, most recently active first."""
        out = []
        for agent, label in self.running.items():
            try:
                out.append((label, os.stat(os.path.join(self.dir, f"agent-{agent}.jsonl")).st_mtime))
            except OSError:
                continue  # started, but it has written nothing yet
        return sorted(out, key=lambda item: -item[1])


def last_output_line(path):
    """Last non-blank line of a background command's output file, or ""."""
    try:
        with open(path, "rb") as f:
            f.seek(max(0, os.fstat(f.fileno()).st_size - OUTPUT_TAIL))
            text = f.read(OUTPUT_TAIL).decode("utf-8", "ignore")
    except (OSError, TypeError, ValueError):
        return ""
    text = re.sub(r"\x1b(\[[0-?]*[ -/]*[@-~]|[@-Z\\-_])", "", text)
    lines = [clean(line) for line in re.split(r"[\r\n]+", text)]
    return next((line for line in reversed(lines) if line), "")[:300]


class Tracker:
    """State that outlives a single poll: transcripts, subagents, timers, event log."""

    def __init__(self):
        self.transcripts = {}   # session id -> Transcript | None
        self.lookup_at = {}     # session id -> last failed lookup time
        self.subagents = {}     # session id -> Subagents
        self.runs = {}          # workflow run directory -> WorkflowRun
        self.status = {}        # pane id -> (herdr status, changed_at | None)
        self.shown = {}         # pane id -> {"cls", "since", "ws", "tag", "title"}
        self.events = collections.deque(maxlen=MAX_EVENTS)
        self.primed = False     # True once the first snapshot has been seen

    def transcript_for(self, pane, now):
        sess = pane.get("agent_session") or {}
        sid = sess.get("value")
        if pane.get("agent") != "claude" or not sid:
            return None, None
        if sid not in self.transcripts or (
                self.transcripts[sid] is None and now - self.lookup_at.get(sid, 0) > 10):
            path = None
            if re.fullmatch(r"[0-9a-fA-F-]{8,64}", sid):
                hits = glob.glob(os.path.join(CLAUDE_PROJECTS, "*", sid + ".jsonl"))
                path = hits[0] if hits else None
            elif sid.endswith(".jsonl") and os.path.isfile(sid):
                path = sid
            self.transcripts[sid] = Transcript(path) if path else None
            self.lookup_at[sid] = now
            if path:
                self.subagents[sid] = Subagents(path)
        return self.transcripts[sid], self.subagents.get(sid)

    def background(self, transcript, now):
        """Live background work of a session, with workflow progress filled in."""
        out = []
        for task in transcript.live_tasks(now):
            task = dict(task, age=now - task["since"] if task["since"] else None)
            if task["run"] and re.fullmatch(r"[\w-]+", str(task["run"])):
                path = os.path.join(transcript.path[: -len(".jsonl")], "subagents",
                                    "workflows", task["run"])
                run = self.runs.setdefault(path, WorkflowRun(path))
                run.scan()
                task.update(phase=run.phase, done=run.done, running=len(run.running),
                            agents=run.agents())
            out.append(task)
        return out

    def changed_at(self, pane_id, status, now):
        """When we saw this pane enter its current state (None if before we started)."""
        prev = self.status.get(pane_id)
        if prev is None:
            self.status[pane_id] = (status, None)
        elif prev[0] != status:
            self.status[pane_id] = (status, now)
        return self.status[pane_id][1]

    # ---- event log

    def note(self, row, now):
        """Record a state change for the log. working and waiting count as one state."""
        cls = "working" if row["status"] in ("working", "waiting") else row["status"]
        prev = self.shown.get(row["pane_id"])
        info = {"cls": cls, "since": now, "ws": row["ws"], "tag": row["tag"],
                "title": row["title"]}
        if prev is None:
            info["starting"] = self.primed and cls == "unknown"
            self.shown[row["pane_id"]] = info
            if self.primed and cls != "unknown":  # an agent that started after we did
                self._log(row["pane_id"], info, None, cls, None, now)
            return
        if prev.get("starting") and cls != "unknown":  # now we know what it started as
            self._log(row["pane_id"], info, None, cls, None, now)
            self.shown[row["pane_id"]] = info
            return
        prev.update(ws=row["ws"], tag=row["tag"], title=row["title"])
        if prev["cls"] == cls:
            return
        # done -> idle only means you looked at it; unknown is noise either way
        quiet = (prev["cls"] == "done" and cls == "idle") or "unknown" in (prev["cls"], cls)
        if not quiet:
            self._log(row["pane_id"], info, prev["cls"], cls, now - prev["since"], now)
        self.shown[row["pane_id"]] = info

    def forget(self, live_panes, now):
        for pane_id in [p for p in self.shown if p not in live_panes]:
            prev = self.shown.pop(pane_id)
            if prev.get("starting"):
                continue  # gone before it was ever logged
            self._log(pane_id, prev, prev["cls"], "gone", now - prev["since"], now)
        for pane_id in [p for p in self.status if p not in live_panes]:
            del self.status[pane_id]

    def _log(self, pane_id, info, old, new, after, now):
        last = next((e for e in reversed(self.events) if e["pane"] == pane_id), None)
        if last and now - last["ts"] <= EVENT_MERGE_S and last is self.events[-1]:
            # a flap: fold it into the previous entry, or drop both if it went back
            self.events.pop()
            old, after = last["old"], last["after"]
            if old == new:
                return
        self.events.append({"ts": now, "pane": pane_id, "ws": info["ws"], "tag": info["tag"],
                            "title": info["title"], "old": old, "new": new, "after": after})


# ------------------------------------------------------------- slow sources

def run_herdr(args, timeout=5):
    """Run a herdr CLI command; returns (ok, stdout or error message)."""
    try:
        proc = subprocess.run(["herdr", *args], capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return False, "herdr timed out"
    except OSError as exc:
        return False, str(exc)
    if proc.returncode == 0:
        return True, proc.stdout
    return False, herdr_error(proc.stderr) or f"herdr exited {proc.returncode}"


def herdr_error(stderr):
    try:
        err = json.loads(stderr).get("error") or {}
        if isinstance(err, str):
            return clean(err)[:200]
        return clean(err.get("message") or err.get("code") or "")[:200]
    except (ValueError, AttributeError):
        return clean(stderr)[:200]


def api_call(method, params, timeout=10):
    """One request to Herdr's socket API; returns (ok, result or error message).

    Used where free text is sent, because the CLI would read text that starts
    with a dash as an option.
    """
    path = os.environ.get("HERDR_SOCKET_PATH")
    if not path:
        return False, "HERDR_SOCKET_PATH is not set"
    request = json.dumps({"id": "maremma", "method": method, "params": params}) + "\n"
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(timeout)
            sock.connect(path)
            sock.sendall(request.encode())
            reply = b""
            while not reply.endswith(b"\n"):
                chunk = sock.recv(65536)
                if not chunk:
                    break
                reply += chunk
        data = json.loads(reply)
    except (OSError, ValueError) as exc:
        return False, f"{type(exc).__name__}: {exc}"
    if isinstance(data, dict) and "result" in data:
        return True, data["result"]
    return False, herdr_error(json.dumps(data)) or "herdr refused the request"


def fetch_snapshot():
    ok, out = run_herdr(["api", "snapshot"])
    if not ok:
        raise RuntimeError(out)
    return json.loads(out)["result"]["snapshot"]


def parse_git_status(text):
    """Parse `git status --porcelain=v2 --branch` into a small dict."""
    state = {"branch": "", "ahead": 0, "behind": 0, "changed": 0, "untracked": 0}
    for line in text.splitlines():
        if line.startswith("# branch.head "):
            state["branch"] = line[len("# branch.head "):].strip()
        elif line.startswith("# branch.ab "):
            m = re.search(r"\+(\d+) -(\d+)", line)
            if m:
                state["ahead"], state["behind"] = int(m.group(1)), int(m.group(2))
        elif line[:2] in ("1 ", "2 ", "u "):
            state["changed"] += 1
        elif line.startswith("? "):
            state["untracked"] += 1
    return state


def git_state(cwd):
    """Git state of a directory, or None if it is not a repo. Never takes a lock."""
    try:
        proc = subprocess.run(
            ["git", "--no-optional-locks", "-C", cwd, "status", "--porcelain=v2", "--branch"],
            capture_output=True, text=True, timeout=GIT_TIMEOUT_S,
            env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"})
    except subprocess.TimeoutExpired:
        raise
    except OSError:
        return None
    return parse_git_status(proc.stdout) if proc.returncode == 0 else None


def summarize_processes(info):
    """What a shell pane is running in the foreground, or None if it is at a prompt."""
    info = info if isinstance(info, dict) else {}
    procs = [p for p in info.get("foreground_processes") or []
             if isinstance(p, dict) and p.get("pid") != info.get("shell_pid")]
    if not procs:
        return None
    leader = next((p for p in procs if p.get("pid") == info.get("foreground_process_group_id")),
                  procs[0])
    argv = leader.get("argv")
    if isinstance(argv, list) and argv:
        argv = [os.path.basename(str(argv[0]))] + [short_path(a) for a in argv[1:]]
        return clean(" ".join(argv))[:200]
    return clean(leader.get("cmdline") or leader.get("name") or "")[:200] or None


def shell_command(pane_id):
    ok, out = run_herdr(["pane", "process-info", "--pane", pane_id], timeout=3)
    if not ok:
        return None
    try:
        return summarize_processes(json.loads(out)["result"]["process_info"])
    except (ValueError, KeyError, TypeError):
        return None


class SlowSources(threading.Thread):
    """Git state and shell-pane commands, refreshed off the main loop."""

    def __init__(self):
        super().__init__(daemon=True, name="maremma-slow")
        self.git = {}         # cwd -> state dict | None
        self.shells = {}      # pane id -> command | None
        self.cwds = ()
        self.panes = ()
        self.skip_until = {}  # cwd -> time; a repo too slow to scan is left alone for a while
        self.error = None
        self.stopping = threading.Event()

    def want(self, cwds, panes):
        self.cwds, self.panes = tuple(sorted(cwds)), tuple(panes)

    def refresh_git(self):
        now, result = time.time(), {}
        for cwd in self.cwds:
            if self.skip_until.get(cwd, 0) > now:
                result[cwd] = None
                continue
            try:
                result[cwd] = git_state(cwd)
            except subprocess.TimeoutExpired:
                result[cwd] = None
                self.skip_until[cwd] = now + 300
        self.git = result

    def refresh_shells(self):
        self.shells = {pane: shell_command(pane) for pane in self.panes}

    def run(self):
        next_git = 0.0
        while not self.stopping.is_set():
            try:
                if time.time() >= next_git or set(self.cwds) - set(self.git):
                    self.refresh_git()
                    next_git = time.time() + GIT_INTERVAL_S
                self.refresh_shells()
                self.error = None
            except Exception as exc:  # never let the thread die
                self.error = f"{type(exc).__name__}: {exc}"
            self.stopping.wait(SHELL_INTERVAL_S)


# -------------------------------------------------------------------- model

def build_model(snap, tracker, now, slow=None, own_pane=None):
    """Turn a Herdr snapshot plus transcript state into plain rows to render."""
    names = {a.get("pane_id"): a.get("name") for a in snap.get("agents") or []}
    tab_count = {}
    for tab in snap.get("tabs") or []:
        tab_count[tab.get("workspace_id")] = tab_count.get(tab.get("workspace_id"), 0) + 1
    git = slow.git if slow else {}
    shells = slow.shells if slow else {}
    want_cwds, want_panes, live_panes, workspaces = set(), [], set(), []

    for ws in snap.get("workspaces") or []:
        wid = ws.get("workspace_id")
        label = ws.get("label") or wid or "?"
        panes = [p for p in snap.get("panes") or [] if p.get("workspace_id") == wid]
        agents, busy, agent_cwds, other_cwds = [], [], [], []
        for pane in panes:
            pane_id = pane.get("pane_id") or "?"
            cwd = pane.get("foreground_cwd") or pane.get("cwd")
            if pane.get("agent"):
                live_panes.add(pane_id)
                row = _agent_row(pane, names.get(pane_id), tracker, now)
                row["ws"], row["cwd"], row["git"] = label, cwd, git.get(cwd)
                agents.append(row)
                if cwd:
                    agent_cwds.append(cwd)
            else:
                if pane_id != own_pane:  # where maremma itself runs says nothing
                    if cwd:
                        other_cwds.append(cwd)
                    want_panes.append(pane_id)
                    if shells.get(pane_id):
                        tag = " ".join(x for x in (pane.get("label"), pane_id.split(":")[-1]) if x)
                        busy.append((tag, shells[pane_id]))
        # The space's repo is where most of its panes sit; agents break a tie.
        cwds = agent_cwds + other_cwds
        ranked = sorted(set(cwds), key=lambda c: (-cwds.count(c), c not in agent_cwds, c))
        want_cwds.update(ranked)
        workspaces.append({
            "label": label,
            "focused": bool(ws.get("focused")),
            "tabs": tab_count.get(wid, ws.get("tab_count") or 1),
            "shells": len(panes) - len(agents),
            "busy_shells": busy,
            "git": next((git[c] for c in ranked if git.get(c)), None),
            "agents": agents,
        })

    for ws in workspaces:
        for row in ws["agents"]:
            tracker.note(row, now)
    tracker.forget(live_panes, now)
    tracker.primed = True
    if slow:
        slow.want(want_cwds, want_panes)
    return assemble(workspaces, list(tracker.events), snap.get("version"))


def assemble(workspaces, events=(), version=None):
    """Number the agents and work out which of them need the user."""
    order, needs = [], []
    for ws in workspaces:
        for a in ws["agents"]:
            a["ws"] = ws["label"]
            a["key"] = str((len(order) + 1) % 10) if len(order) < 10 else ""
            order.append(a["pane_id"])
            if a["status"] == "blocked":
                why = a.get("waiting_detail") or ""
                needs.append({"rank": 0, "kind": "blocked", "agent": a,
                              "why": "waiting on you: " + why if why else ""})
            elif a["status"] == "done":
                needs.append({"rank": 1, "kind": "done", "agent": a,
                              "why": snippet(a.get("said_full") or "")})
            elif (a["status"] == "working" and a.get("quiet") is not None
                  and a["quiet"] >= QUIET_ALARM_S and not a.get("tool_running")):
                needs.append({"rank": 2, "kind": "quiet", "agent": a,
                              "why": f"no output for {fmt_duration(a['quiet'])} — may be stuck"})
    needs.sort(key=lambda n: (n["rank"], -(n["agent"]["elapsed"] or 0)))
    return {"workspaces": workspaces, "order": order, "needs": needs,
            "events": list(events), "version": version}


def _agent_row(pane, name, tracker, now):
    pane_id = pane.get("pane_id") or "?"
    status = pane.get("agent_status") or "unknown"
    changed = tracker.changed_at(pane_id, status, now)
    transcript, subs = tracker.transcript_for(pane, now)

    activity = None
    live_subs, tasks, flow_agents = [], [], []
    if transcript:
        transcript.poll()
        activity = transcript.activity
        if subs:
            subs.scan(now)
            live_subs = subs.live
        tasks = tracker.background(transcript, now)
        flow_agents = [a for t in tasks for a in t.get("agents") or ()]
        for _, mtime in live_subs + flow_agents:
            activity = max(activity or 0, mtime)

    # Herdr reports "working" while background subagents or tasks run, even after
    # the main agent has ended its turn. Call that out as "waiting".
    if (status == "working" and transcript and transcript.turn_end
            and now - transcript.turn_end >= WAITING_AFTER_S):
        status = "waiting"

    if status == "working":
        start = (transcript.turn_start if transcript else None) or changed
    elif status == "waiting":
        start = transcript.turn_end
    else:
        start = changed or activity
    quiet = None
    watch_quiet = status == "working" or (status == "waiting" and (live_subs or flow_agents))
    if watch_quiet and activity and now - activity >= QUIET_WARN_S:
        quiet = now - activity

    cache_left = None
    if transcript and transcript.cache_ttl and transcript.last_request:
        cache_left = transcript.last_request + transcript.cache_ttl - now

    details = []  # (glyph, text, style)
    waiting_detail = ""
    if transcript:
        event = transcript.event
        if status == "blocked":
            pending = list(transcript.pending.values())[-1:]
            summary = pending[0][0] if pending else (event[1] if event else "")
            waiting_detail = pending[0][1] if pending else summary
            if summary:
                details.append(("?", "waiting on you: " + summary, STYLE["blocked"]))
        elif status == "working":
            if event:
                details.append(("⚙" if event[0] == "tool" else "✎", event[1], ""))
        elif transcript.last_text:
            details.append(("↳", transcript.last_text, DIM if status == "idle" else ""))
        behind = _behind_details(live_subs, tasks, now)
        # What a waiting agent is waiting on comes first.
        details = behind + details if status == "waiting" else details + behind
        prompt = transcript.human_prompt or transcript.last_prompt
        if prompt:
            details.append(("❯", clean(prompt)[:400], DIM))

    if status == "blocked" and not waiting_detail:
        # No transcript yet, or nothing pending in it: a startup dialog such as folder trust.
        waiting_detail = "a dialog on its screen"
        details.insert(0, ("?", "waiting on you: " + waiting_detail, STYLE["blocked"]))

    tag = " ".join(x for x in (name or pane.get("label"), pane_id.split(":")[-1]) if x)
    return {
        "pane_id": pane_id,
        "ws": "",
        "key": "",
        "status": status,
        "title": clean(pane.get("terminal_title_stripped") or pane.get("agent") or "agent"),
        "tag": tag,
        "elapsed": (now - start) if start else None,
        "quiet": quiet,
        "tool_running": bool(transcript and (transcript.pending or transcript.server_tool)),
        "ctx": fmt_tokens(transcript.ctx_tokens) if transcript else "",
        "ctx_tokens": (transcript.ctx_tokens or 0) if transcript else 0,
        "model": _short_model(transcript.model) if transcript else "",
        "cache_left": cache_left,
        "details": details,
        "doing": transcript.event if transcript else None,
        "prompt_full": (transcript.human_prompt or transcript.last_prompt or "") if transcript else "",
        "said_full": (transcript.last_text_full or "") if transcript else "",
        "waiting_detail": waiting_detail,
        "subs": [(n, now - m) for n, m in live_subs],
        "tasks": tasks,
        "cwd": pane.get("foreground_cwd") or pane.get("cwd"),
        "git": None,
    }


def _behind_details(live_subs, tasks, now):
    """Detail lines for work going on behind the main agent."""
    def aged(items):
        return ", ".join(f"{n} {fmt_duration(now - m)}" for n, m in items)

    out = []
    if live_subs:
        plural = "s" if len(live_subs) != 1 else ""
        out.append(("◇", f"{len(live_subs)} subagent{plural}: {aged(live_subs)}", "36"))
    for t in tasks:
        if t["kind"] == "workflow":
            text = f"{t['name']} {fmt_duration(t['age'])} · {_progress(t)}"
            out.append(("◆", text + (f": {aged(t['agents'])}" if t.get("agents") else ""), "36"))
    other = [t for t in tasks if t["kind"] != "workflow"]
    if other:
        listed = ", ".join(f"{t['name']} {fmt_duration(t['age'])}" for t in other)
        out.append(("▹", f"in background: {listed}", "36"))
    return out


def _progress(task):
    """'Verify · 3 running, 5 done' for a workflow run."""
    if not task.get("running") and not task.get("done"):
        return "starting"
    counts = f"{task['running']} running, {task['done']} done"
    return f"{task['phase']} · {counts}" if task.get("phase") else counts


def _short_model(model):
    if not model:
        return ""
    m = re.fullmatch(r"claude-([a-z]+)-(\d+)-(\d+)(?:-\d{8})?", model)
    return f"{m.group(1)}-{m.group(2)}.{m.group(3)}" if m else model.replace("claude-", "")


# ---------------------------------------------------------------- rendering

def _fit(segs, width):
    """Cut a segment list down to `width` columns."""
    out, used = [], 0
    for text, style in segs:
        room = width - used
        if room <= 0:
            break
        if display_width(text) > room:
            text = clip(text, room)
        out.append((text, style))
        used += display_width(text)
    return out, used


def compose(width, left, right=(), flex=None, fill=" ", fill_style=""):
    """Lay out styled segments in `width` columns: left, filler, right.

    `flex` is the index of the left segment that absorbs truncation. If the
    left side is still too long it is cut, so the right side always survives.
    Segments are (text, sgr_style) pairs. Never returns more than `width` columns.
    """
    left, right = list(left), list(right)
    right, right_w = _fit(right, width)
    gap = 1 if right and right_w < width else 0
    room = max(0, width - right_w - gap)
    if flex is not None:
        fixed = sum(display_width(t) for i, (t, _) in enumerate(left) if i != flex)
        text, style = left[flex]
        left[flex] = (clip(text, max(0, room - fixed)), style)
    left, left_w = _fit(left, room)
    if not right:
        return left
    return left + [(fill * (room - left_w + gap), fill_style)] + right


def rule(width, label, note=""):
    """A section title: ── label note ─────"""
    left = [("── ", DIM), (label, BOLD), (" ", "")]
    if note:
        left += [(note, DIM), (" ", "")]
    return compose(width, left, [("─", DIM)], fill="─", fill_style=DIM)


def allocate(agents, budget):
    """Share spare rows as detail lines, most urgent agents first."""
    extra = [0] * len(agents)
    order = sorted(range(len(agents)), key=lambda i: PRIORITY.get(agents[i]["status"], 3))
    progressed = True
    while budget > 0 and progressed:
        progressed = False
        for i in order:
            if budget <= 0:
                break
            if extra[i] < len(agents[i]["details"]):
                extra[i] += 1
                budget -= 1
                progressed = True
    return extra


class Frame:
    """Lines to draw plus, for each line, what a click on it does."""

    def __init__(self):
        self.lines = []
        self.targets = []

    def add(self, segs, target=None):
        self.lines.append(segs)
        self.targets.append(target)

    def blank(self):
        self.add([("", "")])


def _git_segments(git):
    if not git or not git.get("branch"):
        return []
    segs = [("  ⎇ " + clip(git["branch"], 24), "36")]
    dirty = git.get("changed", 0) + git.get("untracked", 0)
    if dirty:
        segs.append((f" ±{dirty}", "33"))
    if git.get("ahead"):
        segs.append((f" ↑{git['ahead']}", "36"))
    if git.get("behind"):
        segs.append((f" ↓{git['behind']}", "35"))
    return segs


def _status_parts(a, spin):
    style = STYLE.get(a["status"], "")
    sym = spin if a["status"] == "working" else SYMBOL.get(a["status"], "?")
    return sym, style


def _ctx_style(tokens):
    return "1;31" if tokens >= CTX_ALARM else "33" if tokens >= CTX_WARN else DIM


def _agent_line(a, width, spin, selected):
    sym, style = _status_parts(a, spin)
    right = []
    if a["quiet"] is not None and a.get("tool_running"):
        # Silent because a tool call is still running: expected, so keep it dim.
        right.append((f"tool {fmt_duration(a['quiet'])}  ", DIM))
    elif a["quiet"] is not None:
        right.append((f"quiet {fmt_duration(a['quiet'])}  ",
                      "1;31" if a["quiet"] >= QUIET_ALARM_S else "33"))
    elif a["status"] != "working" and (a.get("cache_left") or 0) > 0:
        # A warm prompt cache makes the next prompt cheaper and faster.
        right.append((f"cache {fmt_duration(a['cache_left'])}  ",
                      "33" if a["cache_left"] < CACHE_WARN_S else DIM))
    if width >= 100 and a["model"]:
        right.append((a["model"] + "  ", DIM))
    if a["ctx"]:
        right.append((a["ctx"].rjust(4), _ctx_style(a.get("ctx_tokens", 0))))
        right.append(("  ", ""))
    right.append((a["tag"] + " ", DIM))
    return compose(width, [
        (" ", ""), (a.get("key") or "·", "1;7" if selected else BOLD), (" ", ""),
        (sym, style), (" ", ""), (a["status"].ljust(7), style), (" ", ""),
        (fmt_duration(a["elapsed"]).rjust(4), DIM), ("  ", ""),
        (a["title"], DIM if a["status"] == "idle" else BOLD)], right, flex=9)


def _event_line(e, width):
    state = e["new"]
    sym = "+" if e["old"] is None else SYMBOL.get(state, "●")
    label = state
    after = f"after {fmt_duration(e['after'])} " if e.get("after") is not None else ""
    return compose(width, [
        (" " + datetime.fromtimestamp(e["ts"]).strftime("%H:%M") + "  ", DIM),
        (sym + " ", STYLE.get(state, "")), (label.ljust(8), STYLE.get(state, "")),
        (e["ws"], BOLD), (" · ", DIM), (e["title"], "")], [(after, DIM)] if after else [],
        flex=5)


def _footer(ui, model, width, now, error, latency, hints):
    if ui.input is not None:
        prefix = f" → {ui.input['label']} ❯ "
        hint = "enter send · esc cancel "
        room = width - display_width(prefix) - 1
        if room - display_width(ui.input["text"]) < display_width(hint) + 2:
            hint = ""
        text = clip_left(ui.input["text"], max(1, room - display_width(hint)))
        return compose(width, [(prefix, "1;36"), (text, ""), ("▏", "36")],
                       [(hint, DIM)] if hint else [])
    if ui.choosing:
        return compose(width, [(" prompt which agent? press its number", "1;36"),
                               (" · esc cancel", DIM)], flex=0)
    if error:
        return compose(width, [(" ⚠ " + clean(error), "1;31")], [("retrying ", DIM)], flex=0)
    if ui.flash and ui.flash[2] > now:
        return compose(width, [(" " + ui.flash[0], ui.flash[1])], flex=0)
    info = f"{latency * 1000:.0f}ms " if latency is not None else ""
    return compose(width, [(" " + hints, DIM)], [(info, DIM)] if info else [], flex=0)


def build_frame(model, ui, width, height, now, tick=0, error=None, latency=None):
    """Build the screen for the current view. Returns a Frame of exactly `height` lines."""
    width, height = max(20, width), max(4, height)
    spin = SPINNER[tick % len(SPINNER)]
    clock = datetime.fromtimestamp(now).strftime("%H:%M:%S")
    row = ui.rows.get(ui.selected) if ui.view == "detail" else None
    if row:
        frame = _detail_frame(row, ui, width, height - 1, spin, clock, now)
        hints = "esc back · enter go · p prompt · ↑↓ other agents"
    else:
        frame = _list_frame(model, ui, width, height - 1, spin, clock)
        hints = "1-9 go · ↑↓ select · enter peek · p prompt · z zoom · q quit"
    while len(frame.lines) < height - 1:
        frame.blank()
    frame.add(_footer(ui, model, width, now, error, latency, hints))
    return frame


def _list_frame(model, ui, width, rows, spin, clock):
    workspaces = model["workspaces"] if model else []
    needs = model["needs"] if model else []
    events = model["events"] if model else []
    agents = [a for ws in workspaces for a in ws["agents"]]
    counts = collections.Counter(a["status"] for a in agents)

    def header(compact):
        head = [(" maremma ", "1;7"), (" ", "")]
        if counts.get("blocked"):
            head += [(f" ▲ {counts['blocked']} blocked ", "1;97;41"), (" ", "")]
        for status in ("working", "waiting", "done", "idle", "unknown"):
            if counts.get(status):
                sym = spin if status == "working" else SYMBOL[status]
                label = f"{sym} {counts[status]}" if compact else f"{sym} {counts[status]} {status}"
                head += [(label, STYLE[status]), ("  ", "")]
        if not agents:
            head.append(("no agents running", DIM))
        return head

    head = header(compact=False)
    if sum(display_width(t) for t, _ in head) + len(clock) + 1 > width:
        head = header(compact=True)  # keep the clock; drop the state names
    frame = Frame()
    frame.add(compose(width, head, [(clock + " ", DIM)]))

    # Share out the rows: the fixed lines first, then extras in order of usefulness.
    body_rows = rows - 1
    spare = body_rows - (1 + len(needs) + len(workspaces) + len(agents))
    need_detail = []
    for need in needs:
        take = bool(need["why"]) and spare > 0
        need_detail.append(take)
        spare -= take
    n_events = 0
    if events and spare >= 2:
        n_events = min(3, len(events), spare - 1)
        spare -= n_events + 1
    extras = allocate(agents, spare)
    spare -= sum(extras)
    shell_rows = []
    for ws in workspaces:
        take = min(len(ws.get("busy_shells") or ()), max(0, spare))
        shell_rows.append(take)
        spare -= take
    if n_events:
        more = min(MAX_EVENT_ROWS - n_events, len(events) - n_events, max(0, spare))
        n_events += more
        spare -= more
    gaps = len(workspaces) + (1 if n_events else 0)
    spaced = gaps > 0 and spare >= gaps

    if needs:
        frame.add(rule(width, "needs you", f"({len(needs)})"))
    else:
        frame.add(rule(width, "needs you", "nothing right now"))
    for need, show_why in zip(needs, need_detail):
        a = need["agent"]
        kind = need["kind"]
        frame.add(compose(width, [
            (" ", ""), (SYMBOL[kind], STYLE[kind]), (" ", ""), (a.get("key") or "·", BOLD),
            ("  ", ""), (a["ws"], BOLD), (" · ", DIM), (a["title"], "")],
            [(kind + " " + fmt_duration(a["quiet"] if kind == "quiet" else a["elapsed"]) + " ",
              STYLE[kind])], flex=7), ("jump", a["pane_id"]))
        if show_why:
            frame.add(compose(width, [("      ", ""), (need["why"], DIM)], flex=1),
                      ("jump", a["pane_id"]))

    i = 0
    for ws, n_shells in zip(workspaces, shell_rows):
        if spaced:
            frame.blank()
        info = []
        if ws["tabs"] > 1:
            info.append(f"{ws['tabs']} tabs")
        if ws["shells"]:
            info.append(f"{ws['shells']} shell{'s' if ws['shells'] != 1 else ''}")
        right = [(" " + " · ".join(info) + " ", DIM)] if info else []
        if ws["focused"]:
            right.append(("◂ viewing ", "1;36"))
        left = [("━━ ", DIM), (ws["label"], BOLD)] + _git_segments(ws.get("git")) + [(" ", "")]
        frame.add(compose(width, left, right or [("─", DIM)], flex=1, fill="─", fill_style=DIM))
        for a in ws["agents"]:
            target = ("jump", a["pane_id"])
            frame.add(_agent_line(a, width, spin, a["pane_id"] == ui.selected), target)
            for glyph, text, d_style in a["details"][: extras[i]]:
                frame.add(compose(width, [
                    ("      ", ""), (glyph + " ", d_style or DIM), (text, d_style)], flex=2), target)
            i += 1
        for tag, command in (ws.get("busy_shells") or [])[:n_shells]:
            frame.add(compose(width, [("      ▸ ", DIM), (tag + "  ", DIM), (command, "")], flex=2))

    if n_events:
        if spaced:
            frame.blank()
        frame.add(rule(width, "recent"))
        for e in list(reversed(events))[:n_events]:
            frame.add(_event_line(e, width))

    if len(frame.lines) > rows:
        hidden = len(frame.lines) - rows + 1
        del frame.lines[rows - 1:], frame.targets[rows - 1:]
        frame.add(compose(width, [(f" … {hidden} more rows — press z to zoom", "33")], flex=0))
    return frame


def _detail_frame(a, ui, width, rows, spin, clock, now):
    """One agent, full pane: what you said, what it said, and its live screen."""
    frame = Frame()
    jump = ("jump", a["pane_id"])
    frame.add(compose(width, [(" ‹ back ", "7"), (" ", ""), (a["ws"], BOLD), (" ▸ ", DIM),
                              (a["title"], BOLD)], [(clock + " ", DIM)], flex=4), ("back",))
    sym, style = _status_parts(a, spin)
    facts = [x for x in (
        a["model"],
        a["ctx"] + " context" if a["ctx"] else "",
        ("cache " + fmt_duration(a["cache_left"]) if a["cache_left"] > 0 else "cache cold")
        if a.get("cache_left") is not None else "") if x]
    frame.add(compose(width, [
        (" ", ""), (a.get("key") or "·", "1;7"), (" ", ""), (sym, style), (" ", ""),
        (a["status"], style), (" ", ""), (fmt_duration(a["elapsed"]), DIM), ("  ", ""),
        (" · ".join(facts), _ctx_style(a.get("ctx_tokens", 0)))], [(a["tag"] + " ", DIM)],
        flex=9), jump)
    where = _git_segments(a.get("git"))
    frame.add(compose(width, where + [("  ", ""), (short_path(a.get("cwd")), DIM)],
                      flex=len(where) + 1))

    inner = max(1, width - 2)
    scale = 1 if rows >= 30 else 0.5
    sections = []
    if a["status"] == "blocked" and a.get("waiting_detail"):
        sections.append(("waiting on you", wrap(a["waiting_detail"], inner, int(6 * scale)),
                         STYLE["blocked"]))
    if a.get("quiet") is not None:
        kind = "running a tool" if a.get("tool_running") else "no output"
        sections.append(("silent", [f"{kind} for {fmt_duration(a['quiet'])}"], "33"))
    if a.get("prompt_full"):
        sections.append(("you said", wrap(tidy_prompt(a["prompt_full"])
                                          if not is_human_prompt(a["prompt_full"])
                                          else a["prompt_full"], inner, int(4 * scale) or 1), ""))
    if a["status"] == "working" and a.get("doing"):
        glyph = "⚙ " if a["doing"][0] == "tool" else "✎ "
        sections.append(("doing now", wrap(glyph + a["doing"][1], inner, 2), ""))
    if a.get("said_full"):
        sections.append(("it said", wrap(a["said_full"], inner, int(8 * scale) or 1), ""))
    if a.get("subs"):
        sections.append((f"subagents ({len(a['subs'])})",
                         [clip(f"◇ {name}  {fmt_duration(age)} ago", inner)
                          for name, age in a["subs"][:6]], "36"))
    for t in a.get("tasks") or []:
        if t["kind"] == "workflow":
            sections.append((f"workflow {t['name']}", [clip(
                f"◆ {_progress(t)} · started {fmt_duration(t['age'])} ago", inner)] + [
                clip(f"◇ {name}  {fmt_duration(now - mtime)} ago", inner)
                for name, mtime in (t.get("agents") or [])[:6]], "36"))
    other = [t for t in a.get("tasks") or [] if t["kind"] != "workflow"]
    if other:
        lines = []
        for t in other[:4]:
            lines.append(clip(f"▹ {t['name']}  {fmt_duration(t['age'])}", inner))
            output = last_output_line(t["output"]) if t.get("output") else ""
            if output:
                lines.append(clip("  " + output, inner))
        sections.append((f"in background ({len(other)})", lines, "36"))
    for title, lines, s_style in sections:
        if not lines or rows - len(frame.lines) < 2:
            continue
        frame.add(rule(width, title))
        for line in lines[: rows - len(frame.lines)]:
            frame.add([(" ", ""), (line, s_style)])

    room = rows - len(frame.lines) - 1
    peek = ui.peek[1] if ui.peek and ui.peek[0] == a["pane_id"] else None
    if room >= 2 and peek is not None:
        frame.add(rule(width, "its screen", "live"))
        for line in peek[-room:]:
            frame.add([("│", DIM), (clip(line, width - 1), "")], jump)
    del frame.lines[rows:], frame.targets[rows:]
    return frame


def error_frame(error, width, height):
    """The simplest possible screen, for when building the real one failed."""
    lines = [[(clip(" maremma hit an error and will retry:", width), "1;31")],
             [(clip(" " + clean(error), width), "")]]
    return (lines + [[("", "")]] * height)[:max(1, height)]


def render(lines, color=True, pad_to=0):
    """Segments to strings. `pad_to` fills each line with spaces to that width."""
    out = []
    for segs in lines:
        parts, used = [], 0
        for text, style in segs:
            parts.append(f"\x1b[{style}m{text}\x1b[0m" if color and style and text else text)
            used += display_width(text)
        parts.append(" " * max(0, pad_to - used))
        out.append("".join(parts))
    return out


# --------------------------------------------------------------------- main

def fetch_peek(pane_id):
    """The agent's visible screen as clean lines. Reads only; never scrolls it."""
    ok, out = run_herdr(["agent", "read", pane_id, "--source", "visible"], timeout=3)
    if not ok:
        return ["(could not read its screen: " + out + ")"]
    lines = ["".join(c if c >= " " else " " for c in line).rstrip()
             for line in out.replace("\t", "    ").splitlines()]
    while lines and not lines[-1]:
        lines.pop()
    return lines


class Screen:
    """Alternate screen, hidden cursor, cbreak input, mouse and paste modes - all restored."""

    def __init__(self, mouse=True):
        self.mouse = mouse

    def __enter__(self):
        self.fd = sys.stdin.fileno() if sys.stdin.isatty() else None
        self.saved = None
        if self.fd is not None:
            import termios
            import tty
            self.saved = termios.tcgetattr(self.fd)
            tty.setcbreak(self.fd)
        modes = "\x1b[?1049h\x1b[?25l\x1b[?7l\x1b[?2004h"
        if self.mouse:
            modes += "\x1b[?1000h\x1b[?1006h"  # report button presses, SGR coordinates
        sys.stdout.write(modes)
        sys.stdout.flush()
        return self

    def __exit__(self, *exc):
        sys.stdout.write("\x1b[?1006l\x1b[?1000l\x1b[?2004l\x1b[?7h\x1b[?25h\x1b[?1049l")
        sys.stdout.flush()
        if self.saved is not None:
            import termios
            termios.tcsetattr(self.fd, termios.TCSADRAIN, self.saved)

    def draw(self, lines):
        # Lines arrive padded to the full width, so nothing is erased with EL/ED:
        # erasing after writing the last column would wipe that cell.
        sys.stdout.write("\x1b[?2026h\x1b[H" + "\r\n".join(lines) + "\x1b[?2026l")
        sys.stdout.flush()


class Quit(BaseException):
    """Raised by signal handlers; a BaseException so no `except Exception` swallows it."""


def _raise_quit(*_):
    raise Quit()


def focused_pane():
    try:
        return fetch_snapshot().get("focused_pane_id")
    except Exception:
        return None


def jump_report(ok, out, label, target, focused):
    """What to tell the user after a jump: only claim it if focus really moved."""
    if not ok:
        return f"could not go to {label}: {out}", "1;31"
    if focused == target:
        return "went to " + label, "32"
    if focused is None:
        return f"asked Herdr to go to {label}", "33"
    return f"Herdr accepted the jump to {label}, but focus is on {focused}", "33"


def perform(action, ui, now):
    """Carry out something the user asked for. Returns "quit" / "refresh" / None."""
    kind = action[0]
    if kind in ("quit", "refresh"):
        return kind
    if kind == "zoom":
        ok, out = run_herdr(["pane", "zoom", "--current", "--toggle"])
        if not ok:
            ui.say("zoom failed: " + out, "1;31", now)
    elif kind == "jump":
        ok, out = run_herdr(["agent", "focus", action[1]])
        message, style = jump_report(ok, out, ui.label(action[1]), action[1],
                                     focused_pane() if ok else None)
        ui.say(message, style, now)
    elif kind == "send":
        # Straight to Herdr's API as data: no shell, and no CLI to misread a leading dash.
        ok, out = api_call("agent.prompt", {"target": action[1], "text": action[2]})
        if ok:
            ui.say("sent to " + ui.label(action[1]), "32", now)
        else:
            ui.say(f"not sent to {ui.label(action[1])}: {out}", "1;31", now)
        return "refresh"
    return None


def main(argv=None):
    ap = argparse.ArgumentParser(description="Live dashboard of every agent in a Herdr session.")
    ap.add_argument("--interval", type=float, default=1.0, help="seconds between polls")
    ap.add_argument("--no-mouse", action="store_true", help="do not capture mouse clicks")
    ap.add_argument("--once", action="store_true", help="print one plain frame and exit")
    ap.add_argument("--width", type=int, help="frame width for --once")
    ap.add_argument("--height", type=int, help="frame height for --once")
    args = ap.parse_args(argv)

    if os.environ.get("HERDR_ENV") != "1":
        print("maremma: not inside a Herdr pane (HERDR_ENV != 1)", file=sys.stderr)
        return 1
    own_pane = os.environ.get("HERDR_PANE_ID")
    tracker, slow, ui = Tracker(), SlowSources(), UI()

    if args.once:
        size = shutil.get_terminal_size((72, 21))
        now = time.time()
        snap = fetch_snapshot()
        build_model(snap, tracker, now, slow, own_pane)
        slow.refresh_git()
        slow.refresh_shells()
        model = build_model(snap, tracker, now, slow, own_pane)
        ui.sync(model, now)
        frame = build_frame(model, ui, args.width or size.columns, args.height or size.lines, now)
        print("\n".join(line.rstrip() for line in render(frame.lines, color=False)))
        return 0

    interval = max(0.2, args.interval)
    wake_r, wake_w = os.pipe()
    os.set_blocking(wake_r, False)
    os.set_blocking(wake_w, False)
    signal.set_wakeup_fd(wake_w, warn_on_full_buffer=False)
    signal.signal(signal.SIGWINCH, lambda *_: None)
    signal.signal(signal.SIGTERM, _raise_quit)
    signal.signal(signal.SIGHUP, _raise_quit)
    slow.start()

    model, error, latency, tick, next_poll, pending = None, None, None, 0, 0.0, b""
    try:
        with Screen(mouse=not args.no_mouse) as screen:
            while True:
                try:  # one bad tick must never kill the pane: show it and try again
                    now = time.time()
                    polled = now >= next_poll
                    if polled:
                        started = time.time()
                        next_poll = started + interval
                        tick += 1
                        try:
                            model = build_model(fetch_snapshot(), tracker, now, slow, own_pane)
                            ui.sync(model, now)
                            error, latency = slow.error, time.time() - started
                        except Exception as exc:  # keep the last good frame, show why
                            error = f"snapshot failed: {exc}"
                    if ui.view == "detail" and ui.selected and (
                            polled or not ui.peek or ui.peek[0] != ui.selected):
                        ui.peek = (ui.selected, fetch_peek(ui.selected))
                    size = shutil.get_terminal_size((72, 21))
                    frame = build_frame(model, ui, size.columns, size.lines, now, tick,
                                        error, latency)
                    ui.targets = frame.targets
                    screen.draw(render(frame.lines, pad_to=size.columns))
                except Exception as exc:
                    error = f"{type(exc).__name__}: {exc}"
                    next_poll = max(next_poll, time.time() + interval)
                    try:  # if drawing itself is what failed, say so instead of freezing
                        size = shutil.get_terminal_size((72, 21))
                        ui.targets = []
                        screen.draw(render(error_frame(error, size.columns, size.lines),
                                           pad_to=size.columns))
                    except Exception:
                        pass

                watch = [wake_r] + ([screen.fd] if screen.fd is not None else [])
                ready, _, _ = select.select(watch, [], [], max(0.0, next_poll - time.time()))
                if wake_r in ready:
                    try:
                        os.read(wake_r, 1024)
                    except OSError:
                        pass
                if screen.fd is None or screen.fd not in ready:
                    continue
                data = os.read(screen.fd, 4096)
                if not data:
                    break
                events, pending = parse_input(pending + data)
                if pending and not select.select([screen.fd], [], [], 0.05)[0]:
                    more, pending = parse_input(pending, final=True)  # a lone Esc, not a prefix
                    events += more
                try:
                    for event in events:
                        for action in ui.handle(event, time.time()):
                            result = perform(action, ui, time.time())
                            if result == "quit":
                                raise Quit()
                            if result == "refresh":
                                next_poll = 0.0
                except Exception as exc:
                    ui.say(f"{type(exc).__name__}: {exc}", "1;31", time.time())
    except (KeyboardInterrupt, Quit):
        pass
    finally:
        slow.stopping.set()
    return 0


if __name__ == "__main__":
    sys.exit(main())
