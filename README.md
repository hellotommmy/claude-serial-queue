# serial-queue

A Claude Code plugin that delivers queued messages **one at a time** instead of
merging them into a single turn — plus an optional **advance gate** that holds
each item until it has actually been worked.

## The problem

Queue several messages during a turn (Ctrl+Enter) and Claude Code delivers them
as **one** prompt, joined by blank lines. Six follow-up requests become one
paragraph, and you get one blended answer instead of six focused ones.

That gets worse for long unattended runs. In the run this plugin was built for,
seven escalating research requirements were sent as queued messages before bed.
They arrived as a single 434-character prompt and were all "done" in 100
minutes — about 14 minutes and 31 tool calls each, where an hour each was
wanted.

Splitting alone does not fix that: seven separate turns can still be seven
shallow turns. So the plugin also ships a gate that refuses to advance until an
item has met a floor of elapsed time, tool calls, and commits.

## What it does

| Hook | Behavior |
|---|---|
| `UserPromptSubmit` | captures a burst of prompts into a per-session queue; with blank-line splitting on, splits one merged prompt back into its original messages |
| `Stop` | when a reply finishes, feeds exactly one queued message back as a continuation |

Item N+1 is never visible until item N's reply is complete, so each one is
answered in its own inference with the previous answer already in context.

Overnight mode adds the gate: before feeding the next item, the Stop hook
measures the current item's **elapsed time**, **tool calls** (counted from the
transcript's byte offset, so a multi-hour transcript is never re-parsed) and
**git commits**. Short of the bar, it re-injects a "keep working this item"
message rather than advancing. Each finished item is appended to
`overnight-report.md` in the project directory.

## Install

```
/plugin marketplace add hellotommmy/claude-serial-queue
/plugin install serial-queue
```

Or clone it anywhere and let it register itself:

```
bash hooks/run.sh install      # writes ~/.claude/settings.json, backup first
bash hooks/run.sh uninstall    # removes only its own entries
```

`install` is idempotent and leaves every other setting untouched. Restart
Claude Code afterwards so the hooks load.

Requires `bash` and any Python 3. `hooks/run.sh` probes `python3`, `python`,
then `py`, and exits quietly if none works, so a broken interpreter never
blocks a turn. Override with `SERIAL_QUEUE_PYTHON`. On Windows, note that
`python3` is a Microsoft Store stub — this is exactly why the launcher probes
instead of hardcoding a name.

## Everyday use

The client merges queued messages *before* any hook runs, so in practice the
separator between them is a blank line, not a second submit event. Splitting on
blank lines is therefore **opt-in** — a normal multi-paragraph message would
otherwise be torn into pieces:

```
bash hooks/run.sh split on      # blank-line splitting for ordinary sessions
bash hooks/run.sh split off
bash hooks/run.sh split status
```

With it off, the plugin still serialises any burst that does arrive as separate
submits, and still holds late additions behind the queue instead of letting
them jump the line.

```
/serial-queue list      # what is still queued
/serial-queue clean     # drop pseudo-prompts and junk retries
```

## Commands

Every command takes the session id, but `latest` (or nothing at all) resolves
to the most recently active session, so you never need to dig a UUID out of a
transcript path.

```
bash hooks/run.sh status                  # everything, one screen
bash hooks/run.sh preview batch.txt       # how a batch would split, before running it
bash hooks/run.sh queue list              # what is still queued
bash hooks/run.sh queue clean             # drop pseudo-prompts and junk retries
bash hooks/run.sh queue <src> move latest # rescue a queue stranded by a restart
```

Preview first. The most common batch mistake is an item that contains a blank
line of its own, which silently turns N items into N+1.

## Overnight mode

```
bash hooks/run.sh overnight on
```

Then paste your whole batch as **one message with blank lines between items**
(or queue them with Ctrl+Enter — the client merges them the same way). The hook
splits deterministically; the gate holds each item.

```
bash hooks/run.sh overnight on min_minutes=60 min_tools=120 hard_cap_minutes=150
bash hooks/run.sh overnight status
bash hooks/run.sh overnight off
```

| Key | Default | Meaning |
|---|---|---|
| `min_minutes` | 45 | wall-clock floor per item |
| `min_tools` | 80 | tool calls per item |
| `min_commits` | 1 | commits landed per item (waived outside a git repo) |
| `hard_cap_minutes` | 100 | force advance so one item cannot eat the night |
| `max_nudges` | 8 | give up pushing after this many rounds |
| `report` | `overnight-report.md` | per-item report, relative to the project dir |
| `split_blank` | `true` | split merged prompts on blank lines |
| `project` | `""` | limit the gate to one project tree; empty means anywhere |

Scope a run to the project it belongs to, so a gate armed for one repo does not
hold every other session on the machine to a 45-minute floor:

```
bash hooks/run.sh overnight on project=/path/to/repo min_minutes=60
```

The gate only applies to **batch** runs — a lone message in an unrelated
session is never held to the floor, even with overnight mode left on.

### Writing items worth an hour

The gate enforces effort, not direction. Items phrased as conversational
continuations ("looks good, keep improving") carry almost no information once
split into standalone messages, and that — more than merging — is what makes
unattended work shallow. Give each item a concrete goal, acceptance criteria,
comparison targets, and deliverables before starting a run.

## When a run wedges

A turn killed by a connection error never fires `Stop`, so the queue stops
draining. Recovery is automatic:

- after **15 minutes** of silence the next prompt passes through instead of
  being captured, and the chain resumes at the end of that turn with the
  current item's clock reset;
- a prompt starting with **`!!`** bypasses the queue at any time;
- client-injected pseudo-prompts (`<task-notification>`, `<system-reminder>`,
  slash-command echoes) are never queued.

To inspect or repair by hand:

```
bash hooks/run.sh queue <session-id> list
bash hooks/run.sh queue <session-id> clean
bash hooks/run.sh queue <src-session-id> move <dst-session-id>
```

## Files

State lives in `~/.claude/serial-queue/` (override with
`SERIAL_QUEUE_STATE_DIR`): one `<session-id>.queue.jsonl` per session, matching
`.state.json`, and a JSONL debug log at `serial-queue.log` recording every
`split_blank`, `stop_feed`, `gate_nudge`, `item_done` and `chain_resumed`.

Kill switch: create `~/.claude/serial-queue/serial-queue.off`.

## License

MIT
