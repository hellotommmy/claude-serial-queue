# Porting the serial-queue design to other agent harnesses

Everything in this plugin except two entry points is harness-independent:
plain Python operating on plain files. This note separates the **portable
mechanism** from the **Claude Code attachment points**, and records the
hard-won rules that made overnight runs survivable — so a Codex CLI (or any
other agent harness) port can start from working decisions instead of
rediscovering them at 3am.

## The two orthogonal mechanisms

1. **Serialization** — deliver queued requests one per turn, never merged.
   Item N+1 must not be visible to the model until item N's reply is
   complete. This alone turns one blended shallow answer into N focused ones.
2. **Advance gate** — refuse to move to the next item until the current one
   shows *externally measured* work: wall-clock floor, tool-call floor, and
   at least one git commit. Falling short re-injects a "keep working THIS
   item" nudge, not the next item.

Both are pure control flow around the model. Nothing about them is
Claude-specific.

## State: plain files, no daemon

- `<session>.queue.jsonl` — one `{"ts": ..., "prompt": ...}` per line.
- `<session>.state.json` — current item snapshot: index, verbatim prompt,
  start time, transcript byte offset, git HEAD at start, nudge count.
- `serial-queue.log` — JSONL event log of every decision.

Why it matters: files survive restarts, are inspectable with `cat`, and are
**repairable from outside while a run is live** — mis-split queues were
rewritten externally mid-run more than once. Keep writes atomic (write a
temp file, then rename) so an external editor and the hook never interleave
half-written lines. Keep state under the user's home, not the install dir,
so upgrades don't orphan a running batch.

## Measuring work: objective signals only

Never ask the model whether it worked hard; measure:

- **Elapsed wall-clock** since item start.
- **Tool calls** counted from the harness transcript, parsed **from a saved
  byte offset** — a multi-hour transcript is never re-parsed in full (the
  hook may have a seconds-level budget). Any harness with a JSONL/event log
  can do this; save `size(transcript)` at item start, parse only the tail.
- **Git commits** since the HEAD recorded at item start
  (`git rev-list --count <head>..HEAD`). This is the strongest signal:
  universal, cheap, hard to satisfy accidentally, and it doubles as forcing
  deliverable checkpoints. Waive it outside a git repo.

Gate verdicts, in order: all floors met → advance; hard time cap exceeded →
force-advance (one stuck item must not eat the night); nudge budget
exhausted → advance; otherwise → nudge.

## The nudge message

The nudge must contain, verbatim: which floors are unmet with numbers
("耗时 37/60 分钟、commit 0/1 个"), an instruction to keep working the
*current* item (no summaries, no "shall I continue?", no starting the next
item), and — critically — **the item's original text, quoted in full**.
After a context compaction the agent may have lost the requirement; the
nudge re-grounds it every time. This pairs with on-disk guardrail files
(AGENTS.md / TASKS.yaml style) as anti-drift.

## Splitting batches: explicit delimiter, never blank lines

The costliest lesson here. Clients merge queued messages into one prompt,
so splitting is a text protocol between the human and the tool:

- The boundary is a line containing **only** a token that no markdown or
  semi-structured document produces by accident: `***###***` (configurable).
- A batch with **no** delimiter is delivered as **ONE** item. Never guess.
  Blank-line splitting shredded a pasted handoff document into 30 "tasks",
  and a gated run then dutifully spent ~60 minutes on each fragment of a
  status report.
- Ship a `preview` command that shows exactly how a batch will split
  *before* the run, and says which rule matched.

Corollary for batch authors: **context is not a task.** A handoff/status
document is a preamble — attach it to the first real task (or deliver it as
one ungated context item), never as N gated items.

## Escape hatches (all of these earned their place)

- **Bypass prefix** (`!!`): a prompt starting with it always skips the
  queue. Without it, an operator cannot talk to a session whose queue is
  armed — every rescue message gets swallowed into the tail.
- **Kill switch**: a sentinel file disables everything instantly.
- **Pseudo-prompt filter**: harness-injected messages (task notifications,
  system reminders, slash-command echoes) must never be queued — they are
  not the user talking. Three of them once polluted a run.
- **Stall recovery**: a turn killed by a network error never fires the
  "finished" hook, so the chain freezes. After N minutes of silence, let the
  next prompt pass through and resume the chain at that turn's end, with the
  current item's clock reset (measure the resumed work, don't double-count
  the outage).
- **Staleness is per batch, not per item**: tail items of a gated batch
  legitimately wait days and still carry the original submit timestamp. Age
  out a queue only when the queue *file* itself has been untouched for the
  whole window (its mtime moves on every append/pop). Judging per-item ts
  expired a live 5-item queue mid-run, 22 minutes before its turn came.
- **Runaway caps**: max feeds per cycle, max blocks (feeds+nudges) per
  cycle. Dumb counters, but they bound every failure mode.
- **Junk filter** (`queue clean`): drop queued "continue"/"ok" retries and
  pseudo-prompts before a run.

## Observability

Log every decision as JSONL with identifiers (session, queue file, counts,
fed prompt). Append a per-item section to a report file in the project
(`overnight-report.md`): verdict, elapsed, tool calls, nudges, and the
`git log --oneline` of exactly the commits that item produced. That report
is what lets you answer "was any of tonight wasted?" precisely.

## Item authoring discipline (model-agnostic, highest leverage)

The gate enforces effort, not direction. Items phrased as conversational
continuations ("looks good, keep improving") carry almost no information
once delivered standalone. Each item needs: a concrete goal, acceptance
criteria, comparison targets, deliverables. Do this before the run; it
matters more than the gate does.

## Attachment points: two strategies

### A. Harness with lifecycle hooks (Claude Code today)

- **on prompt submit**: filter pseudo-prompts and `!!`; capture bursts and
  late arrivals into the queue; split delimiter batches; arm item 1's state.
- **on turn finished**: evaluate the gate → nudge (block the stop with the
  nudge as continuation) or advance (pop the queue and block the stop with
  the next item as continuation).

The only Claude-specific trick is "block the stop with a continuation
message". Port needs an equivalent way to append a user turn to a live
session.

### B. No hooks: external driver loop (works for `codex exec`-style CLIs)

Invert control — the driver owns the loop, which is *simpler* than hooks:

```
while queue not empty:
    item = pop()
    snapshot: t0, git HEAD, (transcript offset if resuming a session)
    run agent one turn: agent-cli --resume <session> "<gate preamble + item>"
    loop:
        measure elapsed / tool calls / commits
        if floors met or hard cap or nudges exhausted: break
        run agent one turn: agent-cli --resume <session> "<nudge>"
    append report section
```

The "turn finished" event is just the process exiting. Session resumption
(`--resume`/`--continue`) preserves context between item and nudge; if the
CLI cannot resume, each item runs in a fresh context — then every item must
be self-contained and standing context (environment notes, conventions)
must ride inside item 1 or every item, which the delimiter protocol makes
easy. All queue/gate/report code from this repo drops in unchanged; only
the ~40 lines of hook plumbing are replaced by the loop above.

## Platform potholes

- Windows consoles default to a legacy codepage: `reconfigure` stdio to
  UTF-8 in the tool, and write files with explicit `encoding="utf-8"`.
- Probe for a working Python (`python3` is a Store stub on Windows); exit
  quietly if none — a broken interpreter must never block a turn.
- Hooks run under tight timeouts: no full-transcript parses, no network.
- Non-ASCII PowerShell scripts need a UTF-8 BOM; prefer writing scripts to
  files over inlining complex quoting.
