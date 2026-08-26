---
description: Inspect or control the serial message queue (status, list, clean, overnight mode)
argument-hint: "[status|list|clean|clear|split on|split off|overnight on|overnight off]"
allowed-tools: Bash
---

Run the serial-queue CLI for the request in `$ARGUMENTS` (default: `status`).

The CLI lives at `${CLAUDE_PLUGIN_ROOT}/hooks/run.sh`. The session id is
optional — `latest`, or omitting it, resolves to the most recently active
session. Map the request to one of:

| Request | Command |
|---|---|
| `status` | `bash "${CLAUDE_PLUGIN_ROOT}/hooks/run.sh" status` — one screen: kill switch, split, gate config, every session's queue |
| `preview <file>` | `... preview <file>` — how a batch would split, before running it |
| `install` / `uninstall` | `... install` — register the hooks in settings.json (backs up first, idempotent) |
| `list` | `bash "${CLAUDE_PLUGIN_ROOT}/hooks/run.sh" queue <session-id> list` |
| `clean` | `... queue <session-id> clean` — drops client-injected pseudo-prompts and junk retries |
| `clear` | `... queue <session-id> clear` — drops everything still queued |
| `split on` / `split off` | `bash "${CLAUDE_PLUGIN_ROOT}/hooks/run.sh" split on` — delimiter splitting outside overnight mode (`split on blank` adds the legacy blank-line fallback) |
| `overnight on` | `... overnight on [min_minutes=45 min_tools=80 min_commits=1 hard_cap_minutes=100]` |
| `overnight off` | `... overnight off` |

After running, report what the queue holds and — if overnight mode is on — the
gate thresholds in effect. Do not invent queue contents; print what the CLI
returned.

If the user is trying to recover a wedged run, tell them the queue is only
frozen until the next message goes through: after 15 minutes of silence a new
prompt passes rather than being captured, and a prompt starting with `!!`
always bypasses the queue.
