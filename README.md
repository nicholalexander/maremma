# maremma

A live terminal dashboard for every coding agent in a [Herdr](https://herdr.dev) session.

It is named after the Maremma sheepdog, a livestock guardian. A guardian dog does not
herd; it stays with the flock and watches. Herdr moves the agents, maremma watches them.

On its own maremma only watches. It acts on another pane only when you tell it to:
jumping to an agent, or sending one a prompt.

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
│ wC:p3  second agent        │                            │
│ or a plain shell for       │                            │
│ ad-hoc commands            │                            │
└────────────────────────────┴────────────────────────────┘
```

| Pane | Position | What runs there |
|---|---|---|
| `wC:p1` | left, top | Claude Code steering agent |
| `wC:p3` | left, bottom | a second Claude Code agent, or a plain shell |
| `wC:p2` | right, full height | maremma (pane label `maremma`) |

The right column is full height on purpose. At about 70 columns by 44 rows, maremma
has room for the needs-you queue, every detail line of every agent and the event log.
In a half-height pane it drops the optional lines to fit.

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

| Flag | Meaning |
|---|---|
| `--interval SECONDS` | time between polls (default 1) |
| `--no-mouse` | do not capture mouse clicks |
| `--once` | print one plain-text frame and exit |
| `--width N`, `--height N` | frame size for `--once` |

To restart it from another pane, interrupt it and start it again. `ctrl+c` quits from
any view; `q` only quits from the list.

```bash
herdr pane send-keys <maremma-pane> ctrl+c
herdr pane run <maremma-pane> "clear; python3 -B ~/work/maremma/maremma.py"
```

## Keys and mouse

Every agent has a number at the start of its row.

| Key | Action |
|---|---|
| `1`-`9`, `0` | go to that agent's pane (`0` is the tenth) |
| click on an agent row | the same; rows in the needs-you queue work too |
| `↑` `↓` or `k` `j` | select an agent |
| `enter` or `→` | peek: open the selected agent's detail view |
| `g` | go to the selected agent |
| `p` | prompt the selected agent; with nothing selected, it asks for a number |
| `esc` or `←` | leave the detail view; in the list, clear the selection |
| `z` | zoom or un-zoom this pane |
| `r` | refresh now |
| `q` | back from the detail view, or quit from the list |

**Going to an agent** runs `herdr agent focus`. Your view moves to that agent's space,
tab and pane, and Herdr marks a `done` agent as seen.

**The detail view** shows one agent on the whole pane: model, context, cache time, git
state of its directory, what you last said, what it last said, its subagents, its
workflow runs and background commands, and a live copy of its screen. `enter` goes to
it, `↑` `↓` step through the other agents.

**Prompting** opens an input line at the bottom that names the target, for example
`→ mosswick·p1 ❯`. `enter` sends, `esc` cancels, `backspace` and `ctrl+u` edit. A
paste goes in as one line. The text is sent to Herdr as data over its socket API, so
nothing in it is read as a shell command or an option.

- A blocked agent cannot be prompted from here. Go to it and answer its dialog.
- If `p` is refused, maremma ignores the keyboard until you pause for a moment.
  Otherwise the sentence you were about to type would run as commands.
- A paste outside the input line is ignored for the same reason.

**The mouse.** With clicks captured, selecting text in this pane with the mouse may
not work; use `--no-mouse` if you need that. A click that lands on an agent row goes
to that agent even if you only meant to focus the pane, so click the header or a
blank row for that.

## Reading the display

```
 maremma   ▲ 1 blocked  ⠙ 2 working  ◌ 1 waiting  ○ 2 idle    16:24:40
── needs you (2) ──────────────────────────────────────────────────────
 ▲ 4  plainstep · stop-term-list-padding                    blocked 3m
      waiting on you: Push main — $ git push origin main
 ✓ 2  controlplane · Doorbell plane setup                      done 4m
      The doorbell space is up (workspace wH, number 6).

━━ controlplane ───────────────────────────────── 1 shell ◂ viewing
 1 ⠙ working  10m  Herdr controlplane situational awareness… 256k  p1
      ⚙ Bash: Run the test suite
      ❯ Why don't you build out the full set.
 2 ✓ done      4m  Doorbell plane setup           cache 52m   56k  p3
      ↳ The doorbell space is up (workspace wH, number 6).

━━ mother3  ⎇ main ±3 ↑2 ──────────────────────── 2 tabs · 7 shells
 3 ◌ waiting  10m  Sound design orchestration           432k  sound p3
      ◇ 2 subagents: sound-mix 30s, sound-fx 4m
      ◆ level-review 9m · Verify · 1 running, 4 done: check level 3 20s
      ▹ in background: Render the trailer 12m
      ▸ build-1 p5  bun run dev

── recent ─────────────────────────────────────────────────────────────
 16:21  ▲ blocked plainstep · stop-term-list-padding         after 12m
 16:20  ✓ done    controlplane · Doorbell plane setup         after 6m
 1-9 go · ↑↓ select · enter peek · p prompt · z zoom · q quit      7ms
```

**Header.** Agent counts by state and the clock. A blocked agent adds a red
`▲ N blocked` badge.

**Needs you.** The agents waiting on you, most urgent first:

1. `▲ blocked`: it needs an approval or an answer. The second line shows the command
   or question in full.
2. `✓ done`: it finished and you have not looked yet. The second line is its last
   message.
3. `! quiet`: it is working but has written nothing for 5 minutes and no tool call is
   running, so it may be stuck.

Within each group the longest wait comes first.

**Space line.** Space name, git state, tab count if more than one, and the number of
shell panes. `◂ viewing` marks the space you are looking at.

- `⎇ main ±3 ↑2 ↓1` is the branch, the number of changed or untracked files, and
  commits ahead of and behind the upstream. It describes the directory most panes of
  the space sit in, or the next most common one if that is not a git repo. The pane
  maremma runs in is not counted. The detail view shows the agent's own directory.
- `▸ build-1 p5  bun run dev` lines list shell panes with a command running in the
  foreground. Idle shells are only counted.

**Agent line.** Number, state, time, session title, then on the right: a silence or
cache marker if any, the model (only at 100 columns or wider), context size, and the
agent name or pane label with the pane number.

| State | Meaning | Time shown |
|---|---|---|
| `⠙ working` | the agent is in a turn | since the turn started |
| `◌ waiting` | the main agent ended its turn; subagents or a workflow are still running | since the turn ended |
| `▲ blocked` | it needs an approval or an answer from you | since it stopped |
| `✓ done` | finished, and you have not looked at it yet | since it finished |
| `○ idle` | ready for input | since its last activity |
| `? unknown` | Herdr cannot classify it | since its last activity |

`waiting` is maremma's own reading. Herdr reports those agents as `working`. An agent
whose only unfinished work is a background command counts as `done` or `idle` in Herdr;
its `▹` line says the command is still running.

**Detail lines.**

| Glyph | Meaning |
|---|---|
| `⚙` | the tool call it is running now |
| `✎` | the text it is writing now |
| `↳` | the last thing it said |
| `?` | what a blocked agent is waiting on you for |
| `◇` | live subagents, each with the time since it last wrote anything |
| `◆` | a workflow run: time since launch, current phase, agents running and finished, and the running agents |
| `▹` | commands and monitors running in the background, each with the time since it started |
| `❯` | the last thing you typed to it, including messages still queued |
| `❯ ✉` | shown instead when only an agent-to-agent message is found |

For a `waiting` agent, the work it is waiting on comes first. In the detail view each
background command also shows the last line of its output, so a run that prints its
progress can be followed from there.

**Markers on the right of an agent line.**

- `quiet 3m`: a working agent has written nothing for 90 seconds or more and no tool
  call is running. Yellow, then red after 5 minutes.
- `tool 3m`: the same silence, but a tool call is still running. This is normal for a
  long build or test run, so it stays dim. Tools that run on the API side, such as the
  advisor or a web search, count too.
- `cache 52m`: for an agent that is not working, the time left before its prompt
  cache expires. A prompt sent while the cache is warm is faster and cheaper. It turns
  yellow under 10 minutes and disappears when the cache is cold. It can differ from
  Claude Code's own status line by a few minutes.

**Context size** is a token count, not a percentage, because the transcript does not
record the window size. It turns yellow at 600k and red at 850k. Those thresholds only
make sense for sessions with a 1M-token window.

**Recent.** State changes maremma has seen since it started, newest first: an agent
starting (`+`), going back to work (`●`), blocking, finishing, going idle or closing
(`×`), with how long it spent in the state before. `working` and `waiting` count as
one state, and a change that reverses within 5 seconds is dropped. A new agent is
logged once Herdr knows its state. The log is kept in memory only.

**When the pane is short.** Rows go first to the header, the needs-you queue and one
line per agent. Spare rows then go, in order, to the needs-you second lines, three
recent events, agent detail lines (blocked agents first), busy shells, more events,
and blank lines between sections. If even the fixed lines do not fit, the last row
says how many are hidden.

## How it works

Once a second maremma:

1. runs `herdr api snapshot` for spaces, tabs, panes, agent states and focus;
2. finds each Claude Code session transcript at
   `~/.claude/projects/*/<session-id>.jsonl` and reads only the bytes added since the
   last poll. On first sight of a session it reads the tail, going further back until
   it finds an assistant turn and a human prompt;
3. reads `<session-id>/subagents/*.meta.json` to list subagents not yet marked
   finished and active in the last 30 minutes;
4. for each workflow run the transcript says is live, reads what was added to
   `<session-id>/subagents/workflows/<run-id>/journal.jsonl`;
5. redraws the whole pane at its current size.

A background thread adds the slower facts:

- **Git**, every 15 seconds per directory, with
  `git --no-optional-locks status --porcelain=v2 --branch`. It never fetches and never
  takes the index lock, so it cannot collide with an agent's own git command. A
  directory that takes more than 4 seconds is skipped for 5 minutes.
- **Shell panes**, every 5 seconds, with `herdr pane process-info`.

The detail view also runs `herdr agent read --source visible` once a second for the
one agent it shows. That reads the agent's screen and does not scroll it.

If a snapshot fails, the last good frame stays up and the footer shows the error until
the next poll succeeds. Any other error in a tick is shown the same way, and the next
tick tries again.

## Limits

- Detail lines, cache time and context size need a Claude Code transcript. Other agent
  kinds (Codex, Gemini and so on) get the state line only, as does a Claude session
  Herdr has no session ID for.
- Background commands and workflow runs are followed from their launch record to the
  notice that they ended. If maremma starts after a launch that is already far back in
  a long transcript, that task is missing until Claude Code next compacts the session.
- Background work dies with the Claude Code process that started it. maremma learns of a
  restart from the record left by a `SessionStart` hook that prints something, such as
  the one in [herdr-skills](https://github.com/nicholalexander/herdr-skills). Herdr's
  own hook is silent and leaves none. Without such a hook, a session resumed after a
  restart can show old `▹` or `◆` lines.
- The number of agents a workflow will still start is not recorded, so there is no
  percentage or time left.
- Herdr gives no timestamps. Times come from the transcripts, or from the moment
  maremma saw a state change. An agent with no transcript shows `—` until its state
  changes.
- The event log starts empty each time maremma starts.
- Only agent panes can be jumped to, not shell panes.
- The prompt line is append-only: there is no cursor movement inside it.
- Shell command lines are shown as the process reports them, so a secret passed as a
  command-line argument would be visible in this pane.

## Tests

```bash
python3 -B -m unittest discover -s ~/work/maremma
```

The tests cover input parsing, the key and mouse handling, transcript parsing,
background tasks and workflow runs, the event log, git and process parsing, and layout
at several pane sizes in every view. They use temporary files and a local test socket,
and do not need a running Herdr server.

## License

MIT. See [LICENSE](LICENSE).
