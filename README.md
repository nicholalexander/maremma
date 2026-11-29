# maremma

A live terminal dashboard for every coding agent in a [Herdr](https://herdr.dev) session.

It is named after the Maremma sheepdog, a livestock guardian. A guardian dog does not
herd; it stays with the flock and watches. Herdr moves the agents, maremma watches them.

maremma is read-only. It never sends input to another pane, never focuses one and
never scrolls one.

It is one Python file using only the standard library, with no install step.

## The controlplane space

`controlplane` is the first space in the Herdr list. Its job is to watch and steer the
other spaces. It has one tab with three panes:

```
┌────────────────────────────┬────────────────────────────┐
│ wC:p1  steering agent      │ wC:p2  maremma             │
│ Claude Code, cwd ~         │ full height                │
│ ask it to inspect or       │                            │
│ direct the other spaces    │ every space, every agent,  │
├────────────────────────────┤ refreshed once a second    │
│ wC:p3  shell               │                            │
│ free for ad-hoc commands   │                            │
│ and future steering tools  │                            │
└────────────────────────────┴────────────────────────────┘
```

| Pane | Position | What runs there |
|---|---|---|
| `wC:p1` | left, top | Claude Code steering agent |
| `wC:p3` | left, bottom | plain shell |
| `wC:p2` | right, full height | maremma (pane label `maremma`) |

The right column is full height on purpose. At about 70 columns by 43 rows, maremma
has room for every detail line of every agent. In a half-height pane it has to drop
detail lines to fit.

Pane IDs are whatever Herdr assigned and will differ if the space is rebuilt.

### Rebuilding the layout

Read each new ID from the JSON a command returns; do not guess them.

```bash
herdr workspace create --label controlplane --cwd ~ --no-focus   # returns the root pane
herdr pane split <root-pane> --direction right --cwd ~ --no-focus # returns the right pane
herdr pane split <root-pane> --direction down  --cwd ~ --no-focus # returns the bottom-left pane
herdr pane rename <right-pane> maremma
herdr pane run <right-pane> "python3 -B ~/work/maremma/maremma.py"
```

The Herdr CLI (0.9.1) has no command to reorder spaces. Moving `controlplane` to the
top of the list was done once with a `workspace.move` request to the Herdr socket API.

## Running it

In any Herdr pane:

```bash
python3 -B ~/work/maremma/maremma.py
```

| Key | Action |
|---|---|
| `q` | quit |
| `r` | refresh now |
| `z` | zoom or un-zoom this pane |

| Flag | Meaning |
|---|---|
| `--interval SECONDS` | time between polls (default 1) |
| `--once` | print one plain-text frame and exit |
| `--width N`, `--height N` | frame size for `--once` |

To restart it from another pane:

```bash
herdr pane send-text <maremma-pane> q
herdr pane run <maremma-pane> "clear; python3 -B ~/work/maremma/maremma.py"
```

## Reading the display

```
 maremma  ⠙ 3 working  ◌ 1 waiting  ○ 2 idle                 16:24:40
━━ mother3 ────────────────────────────── 2 tabs · 5 shells ◂ viewing
 ○ idle     11m  Controlplane space setup        69k  orchestrator p1
      ↳ I've created the controlplane space, and it's now #1 in your …
 ⠙ working   7s  Mother3 sound design orchestration    432k  sound p3
      ⚙ Bash: Read the gate result, then merge the mix lane's final h…
      ◇ 1 subagent: sound-mix 1m
━━ mosswick ──────────────────────────────────────────────── 3 shells
 ⠙ working  49m  Sorrel and Tobble game features    tool 3m  787k  p1
      ⚙ Bash: Run the whole verify on the final merged tree
      ❯ when you are done, lets merge it to main so we can playtest.
━━ asdste ────────────────────────────────────────────────── 3 shells
 ◌ waiting  10m  build-ste100-linter                242k  asdste-1 p1
      ◇ 3 subagents: stream-b-text-engine 30s, stream-c-cli-rules 1m,…
 q quit · z zoom · r refresh                        herdr 0.9.1 · 7ms
```

**Header.** Agent counts by state and the clock. A blocked agent adds a red
`▲ N blocked` badge.

**Space line.** Space name, tab count if more than one, and the number of plain shell
panes. `◂ viewing` marks the space you are looking at. Shell panes are only counted.

**Agent line.** State, time, session title, then on the right: a silence marker if
any, the model (only at 100 columns or wider), context size, and the agent name or
pane label with the pane number.

| State | Meaning | Time shown |
|---|---|---|
| `⠙ working` | the agent is in a turn | since the turn started |
| `◌ waiting` | the main agent ended its turn; subagents or background tasks are still running | since the turn ended |
| `▲ blocked` | it needs an approval or an answer from you | since it stopped |
| `✓ done` | finished, and you have not looked at it yet | since it finished |
| `○ idle` | ready for input | since its last activity |
| `? unknown` | Herdr cannot classify it | since its last activity |

`waiting` is maremma's own reading. Herdr reports those agents as `working`.

**Detail lines.**

| Glyph | Meaning |
|---|---|
| `⚙` | the tool call it is running now |
| `✎` | the text it is writing now |
| `↳` | the last thing it said |
| `?` | what a blocked agent is waiting on you for |
| `◇` | live subagents, each with the time since it last wrote anything |
| `❯` | the last thing you typed to it, including messages still queued |
| `❯ ✉` | shown instead when only an agent-to-agent message is found |

When the pane is too short for everything, spare rows go to blocked agents first, then
working, waiting, done and idle. If even one line per agent does not fit, the last row
says how many rows are hidden.

**Silence markers.**

- `quiet 3m`: a working agent has written nothing for 90 seconds or more and no tool
  call is running. Yellow, then red after 5 minutes.
- `tool 3m`: the same silence, but a tool call is still running. This is normal for a
  long build or test run, so it stays dim.

**Context size** is a token count, not a percentage, because the transcript does not
record the window size. It turns yellow at 600k and red at 850k. Those thresholds only
make sense for sessions with a 1M-token window.

## How it works

Once a second maremma:

1. runs `herdr api snapshot` for spaces, tabs, panes, agent states and focus;
2. finds each Claude Code session transcript at
   `~/.claude/projects/*/<session-id>.jsonl` and reads only the bytes added since the
   last poll. On first sight of a session it reads the tail, going further back until
   it finds an assistant turn and a human prompt;
3. reads `<session-id>/subagents/*.meta.json` to list subagents not yet marked
   finished and active in the last 30 minutes;
4. redraws the whole pane at its current size.

If a snapshot fails, the last good frame stays up and the footer shows the error until
the next poll succeeds.

## Limits

- Detail lines need a Claude Code transcript. Other agent kinds (Codex, Gemini and so
  on) get the state line only.
- Herdr gives no timestamps. Times come from the transcripts, or from the moment
  maremma saw a state change. An agent with no transcript shows `—` until its state
  changes.
- Shell panes are counted, not inspected. A long-running command in a shell is not
  shown.
- The `z` key runs `herdr pane zoom --current --toggle`. From the CLI, zooming a pane
  in a space you are not viewing moves your view to that space.

## Tests

```bash
python3 -B -m unittest discover -s ~/work/maremma
```

The tests cover transcript parsing, subagent detection, state timing and layout. They
use temporary files and do not need a running Herdr server.
