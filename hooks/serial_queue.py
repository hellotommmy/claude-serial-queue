#!/usr/bin/env python3
"""serial-queue.py — make queued messages deliver one-at-a-time, globally.

Mechanism (two hooks, registered by the plugin or in settings.json):
  * UserPromptSubmit ("prompt-submit" mode): when several prompts arrive in a
    rapid burst (the client flushing its message queue), let the FIRST one
    through and capture the rest into a per-session queue file, blocking them.
    Any prompt that arrives while the queue is non-empty is also captured, so
    late additions join the tail instead of racing the feeder.
  * Stop ("stop" mode): when a reply finishes, pop ONE message from the queue
    and block the stop with it as the continuation, so each queued message is
    processed to completion before the next is delivered.

Overnight mode (opt-in, ~/.claude/serial-queue/serial-queue.overnight):
  * The client merges Ctrl+Enter-queued messages into ONE prompt joined by
    blank lines, so nothing downstream ever sees a burst. In overnight mode the
    submit hook splits the merged prompt back apart at delimiter lines — a line
    containing only ***###*** (configurable). Markdown and pasted documents are
    full of blank lines, so blank-line splitting survives only as the opt-in
    split_blank fallback for batches that contain no delimiter.
  * An ADVANCE GATE holds each item until it has actually been worked: minimum
    wall-clock, minimum tool calls, and at least one git commit. Falling short
    re-injects a "keep going" nudge rather than delivering the next item.
  * Each finished item is appended to an overnight report in the project dir.

Kill switch: create the file ~/.claude/serial-queue/serial-queue.off to disable.
Debug log:   ~/.claude/serial-queue/serial-queue.log (JSONL).
Queues:      ~/.claude/serial-queue/<session_id>.queue.jsonl
"""
import json
import os
import re
import subprocess
import sys
import time

# Windows consoles default to a legacy codepage; hook payloads are UTF-8.
for stream in (sys.stdin, sys.stdout, sys.stderr):
    try:
        stream.reconfigure(encoding="utf-8")
    except Exception:
        pass

# State lives under the user's home, not the plugin dir, so it survives
# plugin updates and works the same for a manual (non-plugin) install.
HOME_DIR = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(
    os.path.expanduser("~"), ".claude")
STATE_DIR = os.environ.get("SERIAL_QUEUE_STATE_DIR") or os.path.join(
    HOME_DIR, "serial-queue")
OFF_FILE = os.path.join(STATE_DIR, "serial-queue.off")
OVERNIGHT_FILE = os.path.join(STATE_DIR, "serial-queue.overnight")
SPLIT_FILE = os.path.join(STATE_DIR, "serial-queue.split")
LOG_FILE = os.path.join(STATE_DIR, "serial-queue.log")
SETTINGS_PATH = os.path.join(HOME_DIR, "settings.json")
LOG_MAX_BYTES = 5 * 1024 * 1024   # roll over instead of growing forever

BURST_WINDOW_SECS = 3.0   # prompts closer together than this = one flushed batch
# A queued item can legitimately wait DAYS (the tail of a gated batch drains
# at 60-100 minutes per item), so this window is measured against the queue
# file's mtime — activity — never against an item's own enqueue time while the
# chain is alive. Only an abandoned queue ages out. See read_queue.
STALE_QUEUE_SECS = 24 * 60 * 60
MAX_FEEDS_PER_CYCLE = 50   # hard cap against any runaway continuation loop
MAX_BLOCKS_PER_CYCLE = 400  # feeds + nudges combined
# A turn killed by a connection error never fires Stop, so the queue would
# freeze forever while every rescue message the user types gets swallowed.
# After this much silence the chain is presumed dead and prompts pass through.
RESUME_AFTER_SECS = 15 * 60
BYPASS_PREFIX = "!!"   # a prompt starting with this always bypasses the queue
# Item boundary for batch splitting: a line containing only this token. Chosen
# so no markdown / semi-structured document produces one by accident (a pasted
# handoff full of blank lines and --- rules once became 30 "tasks").
DEFAULT_DELIMITER = "***###***"

# Client-injected pseudo-prompts. These are not the user talking, so they must
# never be captured into the queue (3 of them polluted the 2026-08-20 run).
SYSTEM_PROMPT_PREFIXES = (
    "<task-notification>", "<local-command-", "<command-name>",
    "<command-message>", "<command-args>", "<system-reminder>",
    "<user-memory-input>", "<bash-input>", "<bash-stdout>", "<bash-stderr>",
    # Cross-session mail is a coordinator talking, not the user queueing work.
    # It arrives wrapped in this tag, so even a "!!" bypass prefix inside is
    # invisible to the prefix check - one such kick got swallowed whole.
    "<cross-session-message",
)

ITEM_KEYS = ("item_index", "item_prompt", "item_started_ts", "item_offset",
             "item_git_head", "item_nudges", "item_total")

OVERNIGHT_DEFAULTS = {
    "min_minutes": 45,      # wall-clock floor per item
    "min_tools": 80,        # tool calls floor per item
    "min_commits": 1,       # at least one commit lands per item
    "hard_cap_minutes": 100,  # force advance so one item cannot eat the night
    "max_nudges": 8,        # give up nudging after this many pushbacks
    "report": "overnight-report.md",
    "delimiter": DEFAULT_DELIMITER,  # item boundary: a line with only this
    "split_blank": False,   # legacy fallback when no delimiter is present
    "project": "",          # limit the gate to one project tree; "" = anywhere
}


def log(event, **fields):
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        if os.path.exists(LOG_FILE) and os.path.getsize(LOG_FILE) > LOG_MAX_BYTES:
            previous = LOG_FILE + ".1"
            if os.path.exists(previous):
                os.remove(previous)
            os.replace(LOG_FILE, previous)
        fields.update({"ts": round(time.time(), 3), "event": event})
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(fields, ensure_ascii=False) + "\n")
    except Exception:
        pass


def load_overnight():
    """Return the overnight config dict, or None when the mode is off."""
    if not os.path.exists(OVERNIGHT_FILE):
        return None
    cfg = dict(OVERNIGHT_DEFAULTS)
    try:
        with open(OVERNIGHT_FILE, "r", encoding="utf-8") as f:
            text = f.read().strip()
        if text:
            cfg.update(json.loads(text))
    except Exception:
        pass
    return cfg


def is_system_prompt(text):
    """True for client-injected pseudo-prompts that must bypass the queue."""
    head = (text or "").lstrip()
    return head.startswith(SYSTEM_PROMPT_PREFIXES)


def overnight_for(cwd):
    """Overnight config, or None when this session is outside its project scope.

    Overnight mode is a machine-wide sentinel, so without scoping a gate armed
    for one project would hold every other session on the machine to a
    45-minute floor.
    """
    cfg = load_overnight()
    if not cfg:
        return None
    scope = cfg.get("project")
    if not scope:
        return cfg
    try:
        root = os.path.normcase(os.path.abspath(scope))
        here = os.path.normcase(os.path.abspath(cwd or "."))
    except Exception:
        return cfg
    if here == root or here.startswith(root + os.sep):
        return cfg
    return None


def resolve_session(session_id):
    """Map 'latest' / '.' / empty to the most recently touched session."""
    if session_id and session_id not in ("latest", ".", "-"):
        return session_id
    newest, newest_ts = None, -1.0
    try:
        for name in os.listdir(STATE_DIR):
            if not (name.endswith(".state.json") or name.endswith(".queue.jsonl")):
                continue
            stamp = os.path.getmtime(os.path.join(STATE_DIR, name))
            if stamp > newest_ts:
                newest, newest_ts = name.split(".")[0], stamp
    except OSError:
        pass
    return newest or "unknown"


def paths(session_id):
    sid = "".join(c for c in (session_id or "unknown") if c.isalnum() or c == "-")
    return (
        os.path.join(STATE_DIR, sid + ".queue.jsonl"),
        os.path.join(STATE_DIR, sid + ".state.json"),
    )


def load_state(state_file):
    try:
        with open(state_file, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(state_file, state):
    os.makedirs(STATE_DIR, exist_ok=True)
    with open(state_file, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False)


def read_queue(queue_file, cfg=None):
    """Return live queue items, dropping abandoned ones (and logging it).

    Staleness is judged per BATCH, not per item. A gated overnight batch
    legitimately drains for longer than any per-item window (16 items at
    60-100 minutes each is over a day), and its tail items carry the ts of
    the original submit — they must not age out while the queue is still
    actively being fed from. The file's mtime moves on every append and
    every pop, so an actively draining queue is never stale; only a file
    untouched for the whole window is an abandoned chain, and then the
    per-item check drops what is old.
    """
    window = STALE_QUEUE_SECS
    try:
        untouched = time.time() - os.path.getmtime(queue_file)
    except OSError:
        untouched = 0.0
    items, dropped = [], 0
    try:
        with open(queue_file, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                except Exception:
                    continue
                if untouched <= window or time.time() - item.get("ts", 0) <= window:
                    items.append(item)
                else:
                    dropped += 1
    except FileNotFoundError:
        pass
    if dropped:
        log("queue_stale_drop", queue_file=os.path.basename(queue_file),
            dropped=dropped, kept=len(items),
            window_hours=round(window / 3600.0, 1))
    return items


def write_queue(queue_file, items):
    os.makedirs(STATE_DIR, exist_ok=True)
    with open(queue_file, "w", encoding="utf-8") as f:
        for item in items:
            f.write(json.dumps(item, ensure_ascii=False) + "\n")


# --------------------------------------------------------------------------
# Overnight mode: measuring what an item actually did
# --------------------------------------------------------------------------

def split_blank_lines(text):
    """Split a client-merged prompt back into its original messages."""
    parts = [p.strip() for p in re.split(r"\n\s*\n", text or "")]
    return [p for p in parts if p]


def split_on_delimiter(text, delimiter):
    """Split a batch at lines holding only the delimiter; None when absent."""
    boundary = re.compile(
        r"^[ \t]*%s[ \t]*\r?$" % re.escape(delimiter), re.MULTILINE)
    if not boundary.search(text or ""):
        return None
    parts = [p.strip() for p in boundary.split(text)]
    return [p for p in parts if p]


def split_file_mode():
    """None when the split sentinel is absent, else "delimiter" or "blank"."""
    try:
        with open(SPLIT_FILE, "r", encoding="utf-8") as f:
            return "blank" if "blank" in f.read() else "delimiter"
    except OSError:
        return None


def transcript_size(path):
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def tool_uses_since(path, offset):
    """Count tool_use blocks appended to the transcript after `offset` bytes.

    Reads binary from the offset so a multi-hour transcript is never re-parsed
    in full — the Stop hook has a 10s budget.
    """
    n = 0
    try:
        with open(path, "rb") as f:
            f.seek(offset)
            for raw in f:
                if b'"tool_use"' not in raw:
                    continue
                try:
                    d = json.loads(raw.decode("utf-8", "replace"))
                except Exception:
                    continue  # first line may be a partial record; skip it
                msg = d.get("message") or {}
                for b in (msg.get("content") or []):
                    if isinstance(b, dict) and b.get("type") == "tool_use":
                        n += 1
    except Exception:
        pass
    return n


def _git(cwd, *args, timeout=5):
    if not cwd:
        return None
    try:
        out = subprocess.run(("git", "-C", cwd) + args, capture_output=True,
                             text=True, encoding="utf-8", errors="replace",
                             timeout=timeout)
        return out.stdout if out.returncode == 0 else None
    except Exception:
        return None


def git_head(cwd):
    out = _git(cwd, "rev-parse", "HEAD")
    return out.strip() if out else ""


def git_commits_since(cwd, head):
    if not head:
        return 0
    out = _git(cwd, "rev-list", "--count", head + "..HEAD")
    try:
        return int(out.strip()) if out else 0
    except ValueError:
        return 0


def git_log_since(cwd, head, limit=25):
    if not head:
        return []
    out = _git(cwd, "log", "--oneline", "-n", str(limit), head + "..HEAD")
    return [l for l in (out or "").splitlines() if l.strip()]


def start_item_state(index, prompt, transcript, cwd, total=0):
    """Snapshot the counters an item's progress is measured against."""
    return {
        "item_index": index,
        "item_prompt": prompt,
        "item_started_ts": time.time(),
        "item_offset": transcript_size(transcript),
        "item_git_head": git_head(cwd),
        "item_nudges": 0,
        "item_total": total,
    }


# Keys one item may override via a line "@gate k=v [k=v ...]" in its text.
# A batch is not uniform: a full-corpus analysis legitimately needs a hard cap
# of hours, while a "launch it in the background and move on" item should
# advance after minutes (that is how concurrency works here - the item starts
# a nohup'd process, the serial lane moves on, a later item collects results).
# The global gate stays the default; the item itself carries the exception.
GATE_OVERRIDE_KEYS = ("min_minutes", "min_tools", "min_commits",
                      "hard_cap_minutes", "max_nudges")


def item_gate(cfg, prompt):
    """The gate config for one item: global cfg plus the item's @gate line."""
    eff = dict(cfg)
    m = re.search(r"^[ \t]*@gate[ \t]+(.+)$", prompt or "", re.MULTILINE)
    if not m:
        return eff
    for kv in m.group(1).split():
        if "=" not in kv:
            continue
        key, value = kv.split("=", 1)
        if key not in GATE_OVERRIDE_KEYS:
            continue
        try:
            eff[key] = json.loads(value)
        except ValueError:
            pass
    return eff


def evaluate_gate(cfg, state, transcript, cwd):
    """Decide whether the current item has been worked hard enough to advance."""
    now = time.time()
    elapsed = (now - state.get("item_started_ts", now)) / 60.0
    tools = tool_uses_since(transcript, state.get("item_offset", 0))
    commits = git_commits_since(cwd, state.get("item_git_head", ""))
    nudges = state.get("item_nudges", 0)
    metrics = {
        "index": state.get("item_index", 0),
        "elapsed_min": round(elapsed, 1),
        "tools": tools,
        "commits": commits,
        "nudges": nudges,
    }

    missing = []
    if elapsed < cfg["min_minutes"]:
        missing.append("耗时 %.0f/%d 分钟" % (elapsed, cfg["min_minutes"]))
    if tools < cfg["min_tools"]:
        missing.append("工具调用 %d/%d 次" % (tools, cfg["min_tools"]))
    if commits < cfg["min_commits"] and state.get("item_git_head"):
        missing.append("commit %d/%d 个" % (commits, cfg["min_commits"]))

    if not missing:
        return {"pass": True, "nudge": False, "status": "达标",
                "metrics": metrics, "missing": []}

    if elapsed >= cfg["hard_cap_minutes"]:
        return {"pass": True, "nudge": False, "status": "超时强制推进",
                "metrics": metrics, "missing": missing}
    if nudges >= cfg["max_nudges"]:
        return {"pass": True, "nudge": False, "status": "推动次数用尽",
                "metrics": metrics, "missing": missing}

    reason = (
        "[serial-queue 推进闸门] 当前这条(第 %d 条)还没达到深度门槛,**不要结束**,"
        "继续做实事。还差:%s。\n\n"
        "现在要做的是继续推进这一条本身 —— 深入代码/实验/证明,产出可检验的结果,"
        "到里程碑就 git commit。不要写总结、不要问我要不要继续、更不要开始下一条"
        "(下一条会在本条达标后自动送达)。\n\n"
        "当前这条的原始要求:\n%s"
        % (metrics["index"], "、".join(missing), state.get("item_prompt", ""))
    )
    return {"pass": False, "nudge": True, "nudges": nudges + 1,
            "reason": reason, "metrics": metrics, "missing": missing}


def append_report(cwd, cfg, record):
    """Append one finished item's section to the overnight report file."""
    path = cfg.get("report") or "overnight-report.md"
    if not os.path.isabs(path):
        path = os.path.join(cwd or ".", path)
    try:
        fresh = not os.path.exists(path)
        with open(path, "a", encoding="utf-8") as f:
            if fresh:
                f.write("# Overnight run report\n\n"
                        "由 serial-queue 推进闸门自动生成,每条需求一节。\n\n")
            f.write("## 第 %d 条 — %s\n\n" % (record["index"], record["status"]))
            quoted = (record["prompt"] or "").replace("\n", "\n> ")
            f.write("**原始要求**\n\n> %s\n\n" % quoted)
            f.write("- 完成时刻:%s\n" % record["finished_at"])
            f.write("- 耗时:%.1f 分钟(门槛 %d)\n"
                    % (record["elapsed_min"], record["min_minutes"]))
            f.write("- 工具调用:%d 次(门槛 %d)\n"
                    % (record["tools"], record["min_tools"]))
            f.write("- commit:%d 个(门槛 %d)\n"
                    % (record["commits"], record["min_commits"]))
            f.write("- 被推动次数:%d\n" % record["nudges"])
            if record["log"]:
                f.write("\n**本条产生的 commit**\n\n```\n%s\n```\n"
                        % "\n".join(record["log"]))
            f.write("\n")
    except Exception as exc:
        log("report_write_failed", error=str(exc), path=path)


def finish_item(cfg, state, cwd, verdict):
    """Record a finished item and clear its tracking state."""
    m = verdict["metrics"]
    record = {
        "index": m["index"],
        "status": verdict["status"],
        "prompt": state.get("item_prompt", ""),
        "elapsed_min": m["elapsed_min"],
        "tools": m["tools"],
        "commits": m["commits"],
        "nudges": m["nudges"],
        "min_minutes": cfg["min_minutes"],
        "min_tools": cfg["min_tools"],
        "min_commits": cfg["min_commits"],
        "finished_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "log": git_log_since(cwd, state.get("item_git_head", "")),
    }
    append_report(cwd, cfg, record)
    log("item_done", index=record["index"], status=record["status"],
        elapsed_min=record["elapsed_min"], tools=record["tools"],
        commits=record["commits"], nudges=record["nudges"])
    for k in ITEM_KEYS:
        state.pop(k, None)


# --------------------------------------------------------------------------
# Hook entry points
# --------------------------------------------------------------------------

def handle_prompt_submit(payload):
    session_id = payload.get("session_id", "")
    prompt = payload.get("prompt", "")
    cwd = payload.get("cwd", "")
    transcript = payload.get("transcript_path", "")
    queue_file, state_file = paths(session_id)
    state = load_state(state_file)
    now = time.time()
    cfg = overnight_for(cwd)

    queue = read_queue(queue_file, cfg)
    last_ts = state.get("last_submit_ts", 0)
    in_burst = (now - last_ts) < BURST_WINDOW_SECS
    state["last_submit_ts"] = now

    log("prompt_submit", session_id=session_id, prompt=prompt,
        in_burst=in_burst, queue_len=len(queue), overnight=bool(cfg),
        gap=round(now - last_ts, 3))

    # Client-injected pseudo-prompts are not the user talking: never queue them.
    if is_system_prompt(prompt):
        log("system_passthrough", session_id=session_id, queue_len=len(queue))
        sys.exit(0)

    # Explicit escape hatch, in case the chain wedges in some unforeseen way.
    if prompt.lstrip().startswith(BYPASS_PREFIX):
        log("bypass_prefix", session_id=session_id, queue_len=len(queue))
        sys.exit(0)

    idle = now - state.get("last_activity_ts", last_ts or now)
    stale = bool(queue) and idle > RESUME_AFTER_SECS
    state["last_activity_ts"] = now
    if stale:
        log("chain_resumed", session_id=session_id, idle_min=round(idle / 60, 1),
            queue_len=len(queue))

    # A genuine burst, or a late addition while the queue drains: tail it.
    if (in_burst or queue) and not stale:
        queue.append({"ts": now, "prompt": prompt})
        write_queue(queue_file, queue)
        save_state(state_file, state)
        print(json.dumps({
            "decision": "block",
            "reason": ("serial-queue:此消息已进入串行队列(第 %d 条),"
                       "将在当前回复结束后单独投递。" % len(queue)),
        }, ensure_ascii=False))
        return

    # The client merges queued messages into one prompt before any hook sees
    # them, so the burst path above almost never fires in practice; splitting
    # the merged prompt is what actually separates them. The boundary is a
    # line containing only the delimiter. A batch without any delimiter stays
    # ONE item — blank-line splitting once shredded a pasted handoff document
    # into 30 "tasks", so it is only a fallback the user asks for by name.
    mode = split_file_mode()
    delimiter = (cfg or {}).get("delimiter") or DEFAULT_DELIMITER
    segments, via = [prompt], "delimiter"
    if cfg or mode:
        parts = split_on_delimiter(prompt, delimiter)
        if parts is None and ((cfg or {}).get("split_blank") or mode == "blank"):
            parts, via = split_blank_lines(prompt), "blank"
        segments = parts or [prompt]

    if len(segments) > 1:
        for seg in segments[1:]:
            queue.append({"ts": now, "prompt": seg})
        write_queue(queue_file, queue)
        log("split", session_id=session_id, parts=len(segments),
            via=via, queue_len=len(queue))

    state["feeds_this_cycle"] = 0
    state["blocks_this_cycle"] = 0
    batch = len(segments) > 1 or bool(queue)
    if cfg and batch:
        if stale and state.get("item_prompt"):
            # Resuming an item whose turn died: keep which item it is, but
            # restart its clock/counters so the gate measures the resumed work.
            state.update(start_item_state(state.get("item_index", 1),
                                          state["item_prompt"], transcript, cwd))
        else:
            state.update(start_item_state(1, segments[0], transcript, cwd,
                                          total=len(segments)))
    elif cfg:
        for k in ITEM_KEYS:
            state.pop(k, None)
    save_state(state_file, state)

    if stale:
        print("serial-queue:上一轮疑似异常中断(静默 %.0f 分钟),队列里还有 %d 条未投递。"
              "本条正常处理;本轮结束后队列会继续按序推进。"
              % (idle / 60, len(queue)))

    if len(segments) > 1:
        # stdout from an allowed UserPromptSubmit hook is injected as context.
        when = "在每条达标后" if (cfg and batch) else "在每条回复结束后"
        print("serial-queue:本次提交被识别为 %d 条排队消息,已由 hook 自动拆分入队。"
              "本轮只处理下面这第 1 条,不要回答其余条目,也不要再调用 enqueue —— "
              "其余 %d 条会%s自动投递。\n\n第 1 条原文:\n%s"
              % (len(segments), len(segments) - 1, when, segments[0]))
    sys.exit(0)


def handle_stop(payload):
    session_id = payload.get("session_id", "")
    cwd = payload.get("cwd", "")
    transcript = payload.get("transcript_path", "")
    cfg = overnight_for(cwd)
    queue_file, state_file = paths(session_id)
    queue = read_queue(queue_file, cfg)
    state = load_state(state_file)

    blocks = state.get("blocks_this_cycle", 0)
    if blocks >= MAX_BLOCKS_PER_CYCLE:
        log("block_cap_hit", session_id=session_id, remaining=len(queue))
        sys.exit(0)

    # Overnight mode: hold the current item until it has actually been worked.
    if cfg and state.get("item_started_ts"):
        gate_cfg = item_gate(cfg, state.get("item_prompt", ""))
        verdict = evaluate_gate(gate_cfg, state, transcript, cwd)
        if verdict["nudge"]:
            state["item_nudges"] = verdict["nudges"]
            state["blocks_this_cycle"] = blocks + 1
            state["last_activity_ts"] = time.time()
            save_state(state_file, state)
            log("gate_nudge", session_id=session_id,
                missing=verdict["missing"], **verdict["metrics"])
            print(json.dumps({"decision": "block", "reason": verdict["reason"]},
                             ensure_ascii=False))
            return
        finish_item(gate_cfg, state, cwd, verdict)

    if not queue:
        for k in ITEM_KEYS:
            state.pop(k, None)
        state["last_activity_ts"] = time.time()
        save_state(state_file, state)
        try:
            os.remove(queue_file)
        except OSError:
            pass
        log("stop_allow", session_id=session_id,
            stop_hook_active=payload.get("stop_hook_active", False))
        sys.exit(0)

    feeds = state.get("feeds_this_cycle", 0) + 1
    if feeds > MAX_FEEDS_PER_CYCLE:
        log("stop_feed_cap_hit", session_id=session_id, remaining=len(queue))
        sys.exit(0)

    item = queue.pop(0)
    write_queue(queue_file, queue)
    state["feeds_this_cycle"] = feeds
    state["blocks_this_cycle"] = blocks + 1
    state["last_activity_ts"] = time.time()
    if cfg:
        state.update(start_item_state(feeds + 1, item.get("prompt", ""),
                                      transcript, cwd))
    save_state(state_file, state)

    log("stop_feed", session_id=session_id, fed_prompt=item.get("prompt", ""),
        remaining=len(queue), feeds_this_cycle=feeds, overnight=bool(cfg))

    reason = (
        "[serial-queue 自动投递] 下面是用户先前排队的下一条消息,请把它当作一条全新的用户消息、"
        "完整处理并单独回复(队列中还剩 %d 条,会在本条处理完后依次送达):\n\n%s"
        % (len(queue), item.get("prompt", ""))
    )
    if cfg:
        fed_gate = item_gate(cfg, item.get("prompt", ""))
        reason += (
            "\n\n[推进闸门已生效] 这一条必须达到:耗时 >= %d 分钟、工具调用 >= %d 次、"
            "至少 %d 个 git commit,否则不会推进到下一条。请深入做实事并在里程碑处提交。"
            % (fed_gate["min_minutes"], fed_gate["min_tools"],
               fed_gate["min_commits"])
        )
    print(json.dumps({"decision": "block", "reason": reason}, ensure_ascii=False))


def handle_enqueue(session_id):
    """CLI helper for the model: pipe one message's raw text on stdin."""
    text = sys.stdin.read().strip()
    if os.path.exists(OFF_FILE):
        log("enqueue_refused_disabled", session_id=session_id)
        print("serial-queue DISABLED (serial-queue.off exists) - do not split; "
              "answer all items in this turn normally.")
        sys.exit(3)
    if not text:
        print("empty input - nothing enqueued")
        sys.exit(4)
    queue_file, _ = paths(session_id)
    queue = read_queue(queue_file, load_overnight())
    queue.append({"ts": time.time(), "prompt": text})
    write_queue(queue_file, queue)
    log("enqueue", session_id=session_id, prompt=text, queue_len=len(queue))
    print("enqueued as item #%d for session %s" % (len(queue), session_id))


JUNK_PROMPTS = ("try again", "continue", "继续", "go", "ok")


def handle_queue(argv):
    """CLI: queue <session-id> [list | clean | clear | move <dst-session-id>]"""
    known = ("list", "clean", "clear", "move")
    if not argv:
        argv = ["list"]
    if argv[0] in known:
        sid, rest = resolve_session("latest"), argv
    else:
        sid, rest = resolve_session(argv[0]), argv[1:] or ["list"]
    action = rest[0]
    queue_file, _ = paths(sid)
    queue = read_queue(queue_file, load_overnight())

    if action == "list":
        if not queue:
            print("queue empty for %s" % sid)
            return
        for i, item in enumerate(queue, 1):
            text = " ".join((item.get("prompt") or "").split())
            print("%2d. %.90s" % (i, text))
        return

    if action == "clean":
        kept, dropped = [], []
        for item in queue:
            text = (item.get("prompt") or "").strip()
            if is_system_prompt(text) or text.lower() in JUNK_PROMPTS:
                dropped.append(text)
            else:
                kept.append(item)
        write_queue(queue_file, kept)
        log("queue_clean", session_id=sid, kept=len(kept), dropped=len(dropped))
        print("kept %d, dropped %d" % (len(kept), len(dropped)))
        for text in dropped:
            print("  - %.70s" % " ".join(text.split()))
        return

    if action == "clear":
        write_queue(queue_file, [])
        log("queue_clear", session_id=sid, dropped=len(queue))
        print("cleared %d items" % len(queue))
        return

    if action == "move":
        if len(rest) < 2:
            print("usage: queue <src-session-id> move <dst-session-id|latest>")
            sys.exit(2)
        dst_sid = resolve_session(rest[1])
        dst_file, _ = paths(dst_sid)
        dst = read_queue(dst_file, load_overnight())
        write_queue(dst_file, dst + queue)
        write_queue(queue_file, [])
        log("queue_move", session_id=sid, dst=dst_sid, moved=len(queue))
        print("moved %d items to %s" % (len(queue), dst_sid))
        return

    print("unknown action: %s" % action)
    sys.exit(2)


def handle_split(argv):
    """CLI: split on [blank] | off | status - batch splitting outside overnight."""
    action = argv[0] if argv else "status"
    if action == "on":
        mode = "blank" if "blank" in argv[1:] else "delimiter"
        os.makedirs(STATE_DIR, exist_ok=True)
        with open(SPLIT_FILE, "w", encoding="utf-8") as f:
            f.write(mode)
        log("split_on", mode=mode)
        print("splitting ON - boundary: a line containing only %s%s"
              % (DEFAULT_DELIMITER,
                 ", plus blank-line fallback" if mode == "blank" else ""))
    elif action == "off":
        try:
            os.remove(SPLIT_FILE)
            print("splitting OFF")
        except OSError:
            print("splitting already off")
        log("split_off")
    elif action == "status":
        mode = split_file_mode()
        print("splitting %s" % ({"delimiter": "ON (delimiter lines)",
                                 "blank": "ON (delimiter lines + blank fallback)",
                                 None: "OFF"}[mode]))
    else:
        print("usage: split on [blank] | off | status")
        sys.exit(2)


def handle_overnight(argv):
    """CLI: overnight on [key=value ...] | off | status"""
    action = argv[0] if argv else "status"

    if action == "off":
        try:
            os.remove(OVERNIGHT_FILE)
            print("overnight mode OFF")
        except OSError:
            print("overnight mode already off")
        log("overnight_off")
        return

    if action == "status":
        cfg = load_overnight()
        print(json.dumps(cfg, ensure_ascii=False, indent=1) if cfg
              else "overnight mode OFF")
        return

    if action != "on":
        print("usage: overnight on [min_minutes=45 ...] | off | status")
        sys.exit(2)

    cfg = dict(OVERNIGHT_DEFAULTS)
    for kv in argv[1:]:
        if "=" not in kv:
            continue
        key, value = kv.split("=", 1)
        if key not in cfg:
            print("unknown key: %s" % key)
            sys.exit(2)
        try:
            cfg[key] = json.loads(value)
        except ValueError:
            cfg[key] = value
    with open(OVERNIGHT_FILE, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=1)
    log("overnight_on", **cfg)
    print("overnight mode ON")
    print(json.dumps(cfg, ensure_ascii=False, indent=1))


def handle_status():
    """CLI: status - everything worth knowing, in one screen."""
    cfg = load_overnight()
    print("kill switch : %s"
          % ("ON - serial-queue disabled" if os.path.exists(OFF_FILE) else "off"))
    mode = split_file_mode()
    blank_on = bool((cfg or {}).get("split_blank")) or mode == "blank"
    print("split       : %s   boundary: %s%s"
          % (mode or ("overnight batches" if cfg else "off"),
             (cfg or {}).get("delimiter") or DEFAULT_DELIMITER,
             " (+blank fallback)" if blank_on else ""))
    if cfg:
        scope = cfg.get("project") or "(any project)"
        print("overnight   : ON   scope=%s" % scope)
        print("              gate: %s min / %s tools / %s commits"
              " (hard cap %s min, max %s nudges)"
              % (cfg["min_minutes"], cfg["min_tools"], cfg["min_commits"],
                 cfg["hard_cap_minutes"], cfg["max_nudges"]))
    else:
        print("overnight   : off")
    print("state dir   : %s" % STATE_DIR)

    try:
        names = [n for n in os.listdir(STATE_DIR) if n.endswith(".queue.jsonl")]
    except OSError:
        names = []
    if not names:
        print("")
        print("no session queues")
        return

    now = time.time()
    print("")
    print("%-38s %5s %9s  %s" % ("session", "queued", "idle_min", "current item"))
    for name in sorted(names):
        sid = name.split(".")[0]
        queue_file, state_file = paths(sid)
        queue = read_queue(queue_file)
        state = load_state(state_file)
        seen = state.get("last_activity_ts") or state.get("last_submit_ts") or now
        item = " ".join((state.get("item_prompt") or "").split())[:38]
        print("%-38s %6d %9.1f  %s"
              % (sid, len(queue), (now - seen) / 60.0, item or "-"))


def handle_preview(argv):
    """CLI: preview [file] - show how a batch would split, before running it."""
    if argv and argv[0] != "-":
        try:
            with open(argv[0], "r", encoding="utf-8") as f:
                text = f.read()
        except OSError as exc:
            print("cannot read %s: %s" % (argv[0], exc))
            sys.exit(1)
    else:
        text = sys.stdin.read()

    cfg = load_overnight()
    delimiter = (cfg or {}).get("delimiter") or DEFAULT_DELIMITER
    segments = split_on_delimiter(text, delimiter)
    via = "delimiter %s" % delimiter
    if segments is None:
        if (cfg or {}).get("split_blank") or split_file_mode() == "blank":
            segments = split_blank_lines(text)
            via = "blank lines (fallback - no delimiter found)"
        else:
            segments = [text.strip()] if text.strip() else []
            via = "none - no delimiter found, delivered as ONE item"
    print("%d item(s) would be delivered (split: %s):" % (len(segments), via))
    for i, seg in enumerate(segments, 1):
        print("%2d. [%5d chars] %s" % (i, len(seg), " ".join(seg.split())[:66]))
    if len(segments) < 2:
        print("")
        print("Separate items with a line containing only:  %s" % delimiter)


def _hook_command(mode):
    """The command line to register for a hook, preferring the bash launcher."""
    here = os.path.dirname(os.path.abspath(__file__))
    launcher = os.path.join(here, "run.sh")
    if os.path.exists(launcher):
        return 'bash "%s" %s' % (launcher.replace(chr(92), "/"), mode)
    script = os.path.abspath(__file__).replace(chr(92), "/")
    return '"%s" "%s" %s' % (sys.executable.replace(chr(92), "/"), script, mode)


def _is_ours(entry):
    return "serial" in json.dumps(entry, ensure_ascii=False).lower()


def handle_install(argv):
    """CLI: install | uninstall - register the hooks in settings.json."""
    removing = bool(argv) and argv[0] == "uninstall"
    settings = {}
    if os.path.exists(SETTINGS_PATH):
        try:
            with open(SETTINGS_PATH, "r", encoding="utf-8") as f:
                settings = json.load(f)
        except Exception as exc:
            print("refusing to touch unparseable %s: %s" % (SETTINGS_PATH, exc))
            sys.exit(1)
        backup = SETTINGS_PATH + ".serial-queue-backup"
        with open(backup, "w", encoding="utf-8") as f:
            json.dump(settings, f, ensure_ascii=False, indent=2)
        print("backup: %s" % backup)
    elif removing:
        print("nothing to uninstall: %s does not exist" % SETTINGS_PATH)
        return

    wanted = (("UserPromptSubmit", "prompt-submit",
               "serial-queue: checking message burst..."),
              ("Stop", "stop", "serial-queue: feeding next queued message..."))
    hooks = settings.setdefault("hooks", {})
    for event, mode, message in wanted:
        kept = [e for e in hooks.get(event, []) if not _is_ours(e)]
        if not removing:
            kept.append({"hooks": [{"type": "command",
                                    "command": _hook_command(mode),
                                    "timeout": 10,
                                    "statusMessage": message}]})
        if kept:
            hooks[event] = kept
        else:
            hooks.pop(event, None)
    if not hooks:
        settings.pop("hooks", None)

    os.makedirs(os.path.dirname(SETTINGS_PATH), exist_ok=True)
    with open(SETTINGS_PATH, "w", encoding="utf-8") as f:
        json.dump(settings, f, ensure_ascii=False, indent=2)
    log("uninstall" if removing else "install", settings=SETTINGS_PATH)

    if removing:
        print("removed serial-queue hooks from %s" % SETTINGS_PATH)
        return
    print("installed into %s" % SETTINGS_PATH)
    for event, mode, _ in wanted:
        print("  %-17s %s" % (event, _hook_command(mode)))
    print("")
    print("Restart Claude Code (or start a new session) for the hooks to load.")


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else ""

    if mode == "enqueue":
        handle_enqueue(sys.argv[2] if len(sys.argv) > 2 else "unknown")
        return
    if mode == "overnight":
        handle_overnight(sys.argv[2:])
        return
    if mode == "queue":
        handle_queue(sys.argv[2:])
        return
    if mode == "split":
        handle_split(sys.argv[2:])
        return
    if mode == "status":
        handle_status()
        return
    if mode == "preview":
        handle_preview(sys.argv[2:])
        return
    if mode in ("install", "uninstall"):
        handle_install([mode])
        return

    try:
        payload = json.load(sys.stdin)
    except Exception:
        payload = {}

    if os.path.exists(OFF_FILE):
        log("disabled_passthrough", mode=mode,
            session_id=payload.get("session_id", ""))
        sys.exit(0)

    if mode == "prompt-submit":
        handle_prompt_submit(payload)
    elif mode == "stop":
        handle_stop(payload)
    else:
        log("unknown_mode", mode=mode)
        sys.exit(0)


if __name__ == "__main__":
    main()
