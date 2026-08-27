---
name: serial-queue
description: Operate the serial message queue - inspect or repair a stalled queue, turn the overnight advance gate on or off, choose gate thresholds, and interpret gate nudges. Use when the user asks about queued messages being merged or delivered one at a time, about an overnight or batch run of several requests, about a queue that appears stuck or is swallowing their messages, or about the overnight report.
---

# Serial queue

Claude Code merges messages the user queues during a turn into a **single**
prompt joined by blank lines. This plugin splits them back apart and delivers
them one at a time, and can hold each one until it has actually been worked.

## How the pieces fit

- **UserPromptSubmit hook** — captures a burst into a per-session queue file,
  and, when splitting is enabled (`split on`, or overnight mode), splits one
  merged prompt back into its original messages at **delimiter lines** — a line
  containing only `***###***` (configurable via the `delimiter` gate key).
  A batch with no delimiter stays ONE item; blank-line splitting is only a
  legacy fallback (`split_blank=true` or `split on blank`), because it tears
  pasted markdown documents apart.
- **Stop hook** — when a reply ends, feeds exactly one queued message back as a
  continuation, so item N+1 is not visible until item N's reply is finished.
- **Advance gate** (overnight mode only) — before feeding the next item, checks
  the current item's elapsed time, tool-call count and git commits. Short of the
  bar, it re-injects a "keep going" message instead of advancing.

## When you receive an injected message

`[serial-queue 自动投递]` — treat the quoted text as a brand-new user message.
Answer it completely and on its own. Do not answer items still in the queue.

`[serial-queue 推进闸门]` — the current item is not done. Keep working **that
item**: run experiments, change code, write proofs, and commit at milestones.
Do not write a summary, do not ask whether to continue, do not start the next
item.

`serial-queue:...拆分入队` (context injected on submit) — the hook already
queued the later segments. Answer only the quoted first segment, and do **not**
call `enqueue` yourself.

## Operating the queue

Run the CLI through the launcher, which picks a working Python:

```
bash "${CLAUDE_PLUGIN_ROOT}/hooks/run.sh" <mode> [args]
```

| Mode | Effect |
|---|---|
| `status` | kill switch, split, gate config and every session's queue |
| `preview [file]` | show how a batch would split, before running it |
| `install` / `uninstall` | register or remove the hooks in `settings.json` |
| `queue <session-id> list` | show what is still queued |
| `queue <session-id> clean` | drop pseudo-prompts (`<task-notification>` etc.) and junk retries |
| `queue <session-id> clear` | drop everything queued |
| `queue <src-id> move <dst-id>` | hand a stranded queue to another session |
| `split on [blank]\|off\|status` | delimiter splitting for ordinary sessions (`blank` adds the legacy fallback) |
| `overnight on [k=v ...]` | enable delimiter splitting + the advance gate |
| `overnight off` | disable both |
| `overnight status` | print the active config |

Gate keys: `min_minutes`, `min_tools`, `min_commits`, `hard_cap_minutes`,
`max_nudges`, `report`, `delimiter`, `split_blank`, `project`.

An item can override the gate for itself with a `@gate k=v [k=v ...]` line
anywhere in its text (keys: min_minutes, min_tools, min_commits,
hard_cap_minutes, max_nudges) — hour-plus analyses raise hard_cap_minutes;
"launch in background and move on" items shrink the gate to minutes and a
later item collects the results.

The session id is optional: `latest` (or omitting it) resolves to the most
recently active session. Set `project=<path>` so a gate armed for one repo does
not hold unrelated sessions on the same machine to the same floor.

## Sizing the gate

Measure first, then set thresholds. Read the session transcript
(`~/.claude/projects/<slug>/<session>.jsonl`) and count tool calls between the
prompt and the next user message; a shallow item shows up as a small count.
Set `min_tools` at roughly 2-3x the shallow baseline, `min_minutes` to the time
the user actually wants per item, and keep `hard_cap_minutes` above
`min_minutes` so a single stuck item cannot consume the whole run.

Requirements written as conversational continuations ("looks good, keep
improving") carry almost no information once split into standalone messages.
Before a batch run, rewrite each item to be self-contained: concrete goal,
acceptance criteria, comparison targets, and deliverables. That matters more
for depth than the gate does.

## Diagnosing a stalled run

Everything is logged as JSONL at `~/.claude/serial-queue/serial-queue.log`.
Useful events: `split`, `stop_feed`, `gate_nudge`, `item_done`,
`chain_resumed`, `system_passthrough`.

A turn killed by a connection error never fires Stop, so the queue stops
draining. Recovery is automatic: after 15 minutes of silence the next prompt
passes through instead of being captured, and the chain resumes at the end of
that turn with the current item's clock reset. A prompt starting with `!!`
bypasses the queue at any time.
