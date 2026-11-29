#!/usr/bin/env python3
"""maremma - a live terminal dashboard for every agent in a Herdr session.

Named after the Maremma sheepdog, a livestock guardian: it does not herd,
it stays with the flock and watches. Herdr moves the agents; maremma watches them.

Run it in any Herdr pane:

    python3 ~/work/maremma/maremma.py

It polls `herdr api snapshot` for spaces, panes and agent states, and reads
each Claude Code session transcript (~/.claude/projects/*/<session>.jsonl)
to show what the agent is doing: current tool, last prompt, context size and
live subagents. It is strictly read-only: it never sends input to, focuses or
scrolls another pane.

Keys: q quit, z zoom this pane, r refresh now.
Flags: --interval SECONDS, --once (print one plain frame and exit).
"""

import argparse
import glob
import json
import os
import re
import select
import shutil
import signal
import subprocess
import sys
import time
import unicodedata
from datetime import datetime

CLAUDE_PROJECTS = os.path.join(os.path.expanduser("~"), ".claude", "projects")
INITIAL_TAIL = 512 * 1024
MAX_TAIL = 64 * 1024 * 1024
PROMPT_TAIL = 8 * 1024 * 1024   # how far back to look for the last human prompt
SUBAGENT_STALE_S = 30 * 60
QUIET_WARN_S = 90
QUIET_ALARM_S = 300
WAITING_AFTER_S = 5      # main turn ended this long ago while Herdr still says working
CTX_WARN, CTX_ALARM = 600_000, 850_000

# Transcript record types that are large and carry nothing we display.
SKIP_PREFIXES = (
    b'{"type":"api-request',
    b'{"type":"data-flow',
    b'{"type":"file-history',
    b'{"type":"atis-latch',
    b'{"type":"session-owner',
)

STYLE = {"working": "33", "waiting": "36", "blocked": "1;31", "done": "32", "idle": "2",
         "unknown": "35"}
SYMBOL = {"waiting": "◌", "blocked": "▲", "done": "✓", "idle": "○", "unknown": "?"}
SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
# Who gets extra detail lines first when the pane is short.
PRIORITY = {"blocked": 0, "working": 1, "waiting": 2, "done": 3, "unknown": 4, "idle": 5}
DIM, BOLD = "2", "1"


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


def clean(s):
    """Collapse whitespace and drop control characters."""
    return " ".join("".join(c if c >= " " or c in "\n\t" else " " for c in str(s)).split())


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
    return bool(text) and not text.startswith("<") and \
        not text.startswith("Another Claude session sent a message")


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
    if name == "Skill":
        return f"Skill {clean(inp.get('skill') or '')}".strip()
    if name.startswith("mcp__"):
        parts = name.split("__")
        return ":".join(parts[1:]) if len(parts) > 2 else name
    for key in ("description", "query", "prompt", "url", "message"):
        if inp.get(key):
            return f"{name}: {clean(inp[key])}"
    return name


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
        self.last_prompt = None  # what Claude Code recorded as the last prompt
        self.human_prompt = None  # the last thing a person typed, including queued messages
        self.turn_start = None
        self.turn_end = None     # set while the main loop has finished its turn
        self.event = None        # ("tool" | "text", description) - the latest thing it did
        self.last_text = None    # the latest thing it said
        self.pending = {}        # tool_use_id -> description, calls with no result yet
        self.seen_assistant = False

    def poll(self):
        try:
            st = os.stat(self.path)
        except OSError:
            return
        self.mtime = st.st_mtime
        if self.offset is None or st.st_size < self.offset:
            self._initial(st.st_size)
            return
        if st.st_size == self.offset:
            return
        with open(self.path, "rb") as f:
            f.seek(self.offset)
            data = f.read()
        self.offset += len(data)
        self._feed(data)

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
                except (AttributeError, TypeError, KeyError, IndexError):
                    continue  # tolerate format drift: every field is optional

    def _record(self, rec):
        kind = rec.get("type")
        if kind == "last-prompt":
            if rec.get("lastPrompt"):
                self.last_prompt = tidy_prompt(rec["lastPrompt"])
            return
        if kind == "queue-operation":
            if rec.get("operation") == "enqueue" and is_human_prompt(rec.get("content") or ""):
                self.human_prompt = clean(rec["content"])[:400]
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
            ended = msg.get("stop_reason") == "end_turn"
            self.turn_end = parse_ts(rec.get("timestamp")) if ended else None
            if msg.get("model") and not str(msg["model"]).startswith("<"):
                self.model = msg["model"]
            usage = msg.get("usage") or {}
            total = sum(int(usage.get(k) or 0) for k in (
                "input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
            if total:
                self.ctx_tokens = total
            for block in content if isinstance(content, list) else []:
                if block.get("type") == "text" and (block.get("text") or "").strip():
                    text = snippet(block["text"])
                    if text:
                        self.last_text = text
                        self.event = ("text", text)
                elif block.get("type") == "tool_use":
                    desc = summarize_tool(block.get("name"), block.get("input"))
                    self.pending[block.get("id")] = desc
                    self.event = ("tool", desc)
        elif kind == "user":
            texts = []
            if isinstance(content, str):
                texts = [content] if content.strip() else []
            else:
                for block in content if isinstance(content, list) else []:
                    if block.get("type") == "tool_result":
                        self.pending.pop(block.get("tool_use_id"), None)
                        self.turn_end = None
                    elif block.get("type") == "text":
                        texts.append(block.get("text") or "")
            if texts and not rec.get("isMeta") and not rec.get("isCompactSummary"):
                ts = parse_ts(rec.get("timestamp"))
                if ts:
                    self.turn_start = ts
                self.turn_end = None
                self.pending.clear()
                if is_human_prompt(texts[0]):
                    self.human_prompt = clean(texts[0])[:400]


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


class Tracker:
    """State that outlives a single poll: transcripts, subagents, state timers."""

    def __init__(self):
        self.transcripts = {}   # session id -> Transcript | None
        self.lookup_at = {}     # session id -> last failed lookup time
        self.subagents = {}     # session id -> Subagents
        self.status = {}        # pane id -> (status, changed_at | None)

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

    def changed_at(self, pane_id, status, now):
        """When we saw this pane enter its current state (None if before we started)."""
        prev = self.status.get(pane_id)
        if prev is None:
            self.status[pane_id] = (status, None)
        elif prev[0] != status:
            self.status[pane_id] = (status, now)
        return self.status[pane_id][1]


# -------------------------------------------------------------------- model

def fetch_snapshot(timeout=5):
    proc = subprocess.run(["herdr", "api", "snapshot"], capture_output=True, text=True,
                          timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeError(clean(proc.stderr)[:200] or f"herdr exited {proc.returncode}")
    return json.loads(proc.stdout)["result"]["snapshot"]


def build_model(snap, tracker, now):
    """Turn a Herdr snapshot plus transcript state into plain rows to render."""
    names = {a.get("pane_id"): a.get("name") for a in snap.get("agents") or []}
    tab_count = {}
    for tab in snap.get("tabs") or []:
        tab_count[tab.get("workspace_id")] = tab_count.get(tab.get("workspace_id"), 0) + 1
    live_panes = set()
    workspaces = []
    for ws in snap.get("workspaces") or []:
        wid = ws.get("workspace_id")
        panes = [p for p in snap.get("panes") or [] if p.get("workspace_id") == wid]
        agents = []
        for pane in panes:
            if not pane.get("agent"):
                continue
            pane_id = pane.get("pane_id") or "?"
            live_panes.add(pane_id)
            agents.append(_agent_row(pane, names.get(pane_id), tracker, now))
        workspaces.append({
            "label": ws.get("label") or wid or "?",
            "focused": bool(ws.get("focused")),
            "tabs": tab_count.get(wid, ws.get("tab_count") or 1),
            "shells": len(panes) - len(agents),
            "agents": agents,
        })
    for pane_id in [p for p in tracker.status if p not in live_panes]:
        del tracker.status[pane_id]
    return {"workspaces": workspaces, "version": snap.get("version")}


def _agent_row(pane, name, tracker, now):
    pane_id = pane.get("pane_id") or "?"
    status = pane.get("agent_status") or "unknown"
    changed = tracker.changed_at(pane_id, status, now)
    transcript, subs = tracker.transcript_for(pane, now)

    activity = None
    live_subs = []
    if transcript:
        transcript.poll()
        activity = transcript.mtime
        if subs:
            subs.scan(now)
            live_subs = subs.live
            for _, mtime in live_subs:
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
    watch_quiet = status == "working" or (status == "waiting" and live_subs)
    if watch_quiet and activity and now - activity >= QUIET_WARN_S:
        quiet = now - activity

    details = []  # (glyph, text, style)
    if transcript:
        event = transcript.event
        if status == "blocked":
            waiting = list(transcript.pending.values())[-1:] or ([event[1]] if event else [])
            if waiting:
                details.append(("?", "waiting on you: " + waiting[0], STYLE["blocked"]))
        elif status == "working":
            if event:
                details.append(("⚙" if event[0] == "tool" else "✎", event[1], ""))
        elif transcript.last_text:
            details.append(("↳", transcript.last_text, DIM if status == "idle" else ""))
        if live_subs:
            listed = ", ".join(f"{n} {fmt_duration(now - m)}" for n, m in live_subs)
            plural = "s" if len(live_subs) != 1 else ""
            details.append(("◇", f"{len(live_subs)} subagent{plural}: {listed}", "36"))
        if status == "waiting" and live_subs:
            details.insert(0, details.pop())  # what it is waiting on comes first
        prompt = transcript.human_prompt or transcript.last_prompt
        if prompt:
            details.append(("❯", prompt, DIM))

    tag = " ".join(x for x in (name or pane.get("label"), pane_id.split(":")[-1]) if x)
    return {
        "status": status,
        "title": clean(pane.get("terminal_title_stripped") or pane.get("agent") or "agent"),
        "tag": tag,
        "elapsed": (now - start) if start else None,
        "quiet": quiet,
        "tool_running": bool(transcript and transcript.pending),
        "ctx": fmt_tokens(transcript.ctx_tokens) if transcript else "",
        "ctx_tokens": (transcript.ctx_tokens or 0) if transcript else 0,
        "model": _short_model(transcript.model) if transcript else "",
        "details": details,
    }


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


def build_frame(model, width, height, now, tick=0, error=None, latency=None):
    """Return the frame as a list of lines, each a list of (text, style) segments."""
    width, height = max(20, width), max(4, height)
    workspaces = model["workspaces"] if model else []
    agents = [a for ws in workspaces for a in ws["agents"]]
    counts = {}
    for a in agents:
        counts[a["status"]] = counts.get(a["status"], 0) + 1
    spin = SPINNER[tick % len(SPINNER)]

    clock = datetime.fromtimestamp(now).strftime("%H:%M:%S")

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
    lines = [compose(width, head, [(clock + " ", DIM)])]

    if error:
        footer = compose(width, [(" ⚠ " + clean(error), "1;31")], [("retrying ", DIM)], flex=0)
    else:
        info = " · ".join(x for x in (
            f"herdr {model['version']}" if model and model.get("version") else "",
            f"{latency * 1000:.0f}ms" if latency is not None else "") if x)
        footer = compose(width, [(" q quit · z zoom · r refresh", DIM)], [(info + " ", DIM)],
                         flex=0)

    body_rows = height - 2
    base = len(workspaces) + len(agents)
    extras = allocate(agents, body_rows - base)
    wide = width >= 100

    used = base + sum(extras)
    spaced = len(workspaces) > 1 and body_rows - used >= len(workspaces) - 1

    body, i = [], 0
    for ws in workspaces:
        if spaced and body:
            body.append([("", "")])
        info = []
        if ws["tabs"] > 1:
            info.append(f"{ws['tabs']} tabs")
        if ws["shells"]:
            info.append(f"{ws['shells']} shell{'s' if ws['shells'] != 1 else ''}")
        right = [(" " + " · ".join(info) + " ", DIM)] if info else []
        if ws["focused"]:
            right.append(("◂ viewing ", "1;36"))
        body.append(compose(width, [("━━ ", DIM), (ws["label"], BOLD), (" ", "")],
                            right or [("─", DIM)], flex=1, fill="─", fill_style=DIM))
        if not ws["agents"]:
            continue
        for a in ws["agents"]:
            style = STYLE.get(a["status"], "")
            sym = spin if a["status"] == "working" else SYMBOL.get(a["status"], "?")
            title_style = DIM if a["status"] == "idle" else BOLD
            right = []
            if a["quiet"] is not None and a.get("tool_running"):
                # Silent because a tool call is still running: expected, so keep it dim.
                right.append((f"tool {fmt_duration(a['quiet'])}  ", DIM))
            elif a["quiet"] is not None:
                q_style = "1;31" if a["quiet"] >= QUIET_ALARM_S else "33"
                right.append((f"quiet {fmt_duration(a['quiet'])}  ", q_style))
            if wide and a["model"]:
                right.append((a["model"] + "  ", DIM))
            if a["ctx"]:
                tokens = a.get("ctx_tokens", 0)
                c_style = "1;31" if tokens >= CTX_ALARM else "33" if tokens >= CTX_WARN else DIM
                right.append((a["ctx"].rjust(4), c_style))
                right.append(("  ", ""))
            right.append((a["tag"] + " ", DIM))
            body.append(compose(width, [
                (" ", ""), (sym, style), (" ", ""), (a["status"].ljust(7), style), (" ", ""),
                (fmt_duration(a["elapsed"]).rjust(4), DIM), ("  ", ""),
                (a["title"], title_style)], right, flex=7))
            for glyph, text, d_style in a["details"][: extras[i]]:
                body.append(compose(width, [
                    ("      ", ""), (glyph + " ", d_style or DIM), (text, d_style)], flex=2))
            i += 1

    if len(body) > body_rows:
        hidden = len(body) - body_rows + 1
        body = body[: body_rows - 1]
        body.append(compose(width, [(f" … {hidden} more rows — press z to zoom", "33")], flex=0))
    return lines + body + [[("", "")]] * (body_rows - len(body)) + [footer]


def render(frame, color=True, pad_to=0):
    """Segments to strings. `pad_to` fills each line with spaces to that width."""
    out = []
    for segs in frame:
        parts, used = [], 0
        for text, style in segs:
            parts.append(f"\x1b[{style}m{text}\x1b[0m" if color and style and text else text)
            used += display_width(text)
        parts.append(" " * max(0, pad_to - used))
        out.append("".join(parts))
    return out


# --------------------------------------------------------------------- main

class Screen:
    """Alternate screen + hidden cursor + cbreak input, always restored."""

    def __enter__(self):
        self.fd = sys.stdin.fileno() if sys.stdin.isatty() else None
        self.saved = None
        if self.fd is not None:
            import termios
            import tty
            self.saved = termios.tcgetattr(self.fd)
            tty.setcbreak(self.fd)
        sys.stdout.write("\x1b[?1049h\x1b[?25l\x1b[?7l")
        sys.stdout.flush()
        return self

    def __exit__(self, *exc):
        sys.stdout.write("\x1b[?7h\x1b[?25h\x1b[?1049l")
        sys.stdout.flush()
        if self.saved is not None:
            import termios
            termios.tcsetattr(self.fd, termios.TCSADRAIN, self.saved)

    def draw(self, lines):
        # Lines arrive padded to the full width, so nothing is erased with EL/ED:
        # erasing after writing the last column would wipe that cell.
        sys.stdout.write("\x1b[?2026h\x1b[H" + "\r\n".join(lines) + "\x1b[?2026l")
        sys.stdout.flush()


class Quit(Exception):
    pass


def _raise_quit(*_):
    raise Quit()


def main(argv=None):
    ap = argparse.ArgumentParser(description="Live dashboard of every agent in a Herdr session.")
    ap.add_argument("--interval", type=float, default=1.0, help="seconds between polls")
    ap.add_argument("--once", action="store_true", help="print one plain frame and exit")
    ap.add_argument("--width", type=int, help="frame width for --once")
    ap.add_argument("--height", type=int, help="frame height for --once")
    args = ap.parse_args(argv)

    if os.environ.get("HERDR_ENV") != "1":
        print("maremma: not inside a Herdr pane (HERDR_ENV != 1)", file=sys.stderr)
        return 1
    tracker = Tracker()

    if args.once:
        size = shutil.get_terminal_size((72, 21))
        now = time.time()
        model = build_model(fetch_snapshot(), tracker, now)
        frame = build_frame(model, args.width or size.columns, args.height or size.lines, now)
        print("\n".join(line.rstrip() for line in render(frame, color=False)))
        return 0

    interval = max(0.2, args.interval)
    wake_r, wake_w = os.pipe()
    os.set_blocking(wake_r, False)
    os.set_blocking(wake_w, False)
    signal.set_wakeup_fd(wake_w, warn_on_full_buffer=False)
    signal.signal(signal.SIGWINCH, lambda *_: None)
    signal.signal(signal.SIGTERM, _raise_quit)
    signal.signal(signal.SIGHUP, _raise_quit)

    model, error, latency, tick, next_poll = None, None, None, 0, 0.0
    try:
        with Screen() as screen:
            while True:
                now = time.time()
                if now >= next_poll:
                    started = time.time()
                    try:
                        model = build_model(fetch_snapshot(), tracker, now)
                        error, latency = None, time.time() - started
                    except Exception as exc:  # keep the last good frame, show why
                        error = f"snapshot failed: {exc}"
                    tick += 1
                    next_poll = time.time() + interval
                size = shutil.get_terminal_size((72, 21))
                frame = build_frame(model, size.columns, size.lines, now, tick, error, latency)
                screen.draw(render(frame, pad_to=size.columns))

                watch = [wake_r] + ([screen.fd] if screen.fd is not None else [])
                ready, _, _ = select.select(watch, [], [], max(0.0, next_poll - time.time()))
                if wake_r in ready:
                    try:
                        os.read(wake_r, 1024)
                    except OSError:
                        pass
                if screen.fd is not None and screen.fd in ready:
                    key = os.read(screen.fd, 64).decode("utf-8", "ignore")
                    if not key or "q" in key or "\x03" in key:
                        break
                    if "r" in key:
                        next_poll = 0.0
                    if "z" in key:
                        subprocess.run(["herdr", "pane", "zoom", "--current", "--toggle"],
                                       capture_output=True, timeout=5)
    except (KeyboardInterrupt, Quit):
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
