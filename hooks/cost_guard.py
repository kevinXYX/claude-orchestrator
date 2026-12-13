"""UserPromptSubmit hook: hold a prompt that would reload a large, expired prompt cache.

Claude Code caches the conversation for about an hour. After a longer pause, the next
message re-uploads the whole context at the cache-write rate (2x input price), which on
a 500k-token session is the most expensive single request you can send. This hook holds
that one prompt, says what it costs, and lets the next prompt through.

Fail-open: any error, missing transcript or unexpected input means the prompt goes through.
"""
import json
import os
import sys
import time
from datetime import datetime

HOME = os.environ.get("CCO_HOME") or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULTS = {
    "guard_mode": "block",          # block | off
    "guard_min_context": 250000,    # tokens
    "guard_idle_minutes": 60,       # main-thread cache TTL is 1h
    "guard_resubmit_minutes": 15,   # after a hold, prompts in this window go through
}
# $ per MTok at API list price: (input, cache read). A 1h cache write costs 2x input.
PRICES = [
    ("claude-opus-5-5", 4.0, 0.20), ("claude-opus-5", 5.0, 0.50), ("claude-opus-4", 5.0, 0.50),
    ("claude-fable-5-1", 10.0, 0.25), ("claude-fable", 10.0, 1.00), ("claude-mythos", 10.0, 1.00),
    ("claude-sonnet-5", 2.0, 0.20), ("claude-sonnet-4", 3.0, 0.30), ("claude-haiku", 1.0, 0.10),
]
SCAN_LIMIT = 16 * 1024 * 1024


def load_config():
    cfg = dict(DEFAULTS)
    try:
        with open(os.path.join(HOME, "config.json"), encoding="utf-8") as f:
            cfg.update({k: v for k, v in json.load(f).items() if k in DEFAULTS})
    except (OSError, ValueError):
        pass
    return cfg


def lines_reversed(path):
    """Yield complete lines from the end of a file, newest first."""
    with open(path, "rb") as f:
        f.seek(0, os.SEEK_END)
        pos, rest, scanned = f.tell(), b"", 0
        while pos > 0 and scanned < SCAN_LIMIT:
            n = min(262144, pos)
            pos -= n
            scanned += n
            f.seek(pos)
            parts = (f.read(n) + rest).split(b"\n")
            rest = parts[0]
            for line in reversed(parts[1:]):
                if line.strip():
                    yield line
        if pos == 0 and rest.strip():
            yield rest


def last_main_usage(path):
    """(context_tokens, unix_ts, model) of the newest main-thread reply, or None if the
    context was compacted since then or nothing usable is found."""
    for raw in lines_reversed(path):
        if b"compact_boundary" in raw:
            try:
                o = json.loads(raw)
            except ValueError:
                continue
            if o.get("type") == "system" and o.get("subtype") == "compact_boundary":
                return None
            continue
        if b'"assistant"' not in raw or b'"usage"' not in raw:
            continue
        try:
            o = json.loads(raw)
        except ValueError:
            continue
        msg = o.get("message") or {}
        if o.get("type") != "assistant" or o.get("isSidechain") or msg.get("model") == "<synthetic>":
            continue
        u = msg.get("usage") or {}
        ctx = sum(u.get(k) or 0 for k in (
            "input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens"))
        ts = datetime.fromisoformat(o["timestamp"].replace("Z", "+00:00")).timestamp()
        return ctx, ts, msg.get("model") or ""
    return None


def prices_for(model):
    for prefix, inp, read in PRICES:
        if model.startswith(prefix):
            return inp, read
    return 4.0, 0.20


def log(event):
    try:
        with open(os.path.join(HOME, "guard.log"), "a", encoding="utf-8") as f:
            f.write(json.dumps(event) + "\n")
    except OSError:
        pass


def decide(data, env, now):
    """Return a block reason, or None to let the prompt through."""
    cfg = load_config()
    if cfg["guard_mode"] == "off" or env.get("CCO_GUARD", "").lower() in ("0", "off", "false", "no"):
        return None
    if env.get("CLAUDE_CODE_ENTRYPOINT", "").startswith("sdk"):
        return None  # headless / scripted runs: never hold
    prompt = (data.get("prompt") or "").strip()
    if not prompt or prompt.startswith("/"):
        return None  # slash commands (/compact, /clear, ...) always pass
    path = data.get("transcript_path")
    if not path or not os.path.isfile(path):
        return None
    last = last_main_usage(path)
    if not last:
        return None
    ctx, ts, model = last
    idle_min = (now - ts) / 60
    if ctx < cfg["guard_min_context"] or idle_min < cfg["guard_idle_minutes"]:
        return None

    session = data.get("session_id") or "unknown"
    state_dir = os.path.join(HOME, "state")
    os.makedirs(state_dir, exist_ok=True)
    marker = os.path.join(state_dir, f"{session}.held")
    try:
        if now - os.path.getmtime(marker) < cfg["guard_resubmit_minutes"] * 60:
            os.remove(marker)
            log({"t": now, "session": session, "action": "released", "ctx": ctx, "idle_min": round(idle_min)})
            return None
    except OSError:
        pass

    held_dir = os.path.join(HOME, "held")
    os.makedirs(held_dir, exist_ok=True)
    held = os.path.join(held_dir, f"{session}.txt")
    with open(held, "w", encoding="utf-8") as f:
        f.write(prompt)
    with open(marker, "w", encoding="utf-8") as f:
        f.write(str(now))

    inp, read = prices_for(model)
    rebuild = ctx * inp * 2 / 1e6
    ratio = (inp * 2) / read
    hours, mins = divmod(int(idle_min), 60)
    idle = f"{hours}h {mins}m" if hours else f"{mins}m"
    log({"t": now, "session": session, "action": "held", "ctx": ctx, "idle_min": round(idle_min), "model": model})
    preview = prompt if len(prompt) <= 400 else prompt[:400] + " ..."
    return (
        f"Cost guard: this session holds about {ctx // 1000}k tokens and has been idle {idle}, so its prompt cache has expired. "
        f"Sending now re-uploads all of it (about ${rebuild:.2f} at API list price, roughly {ratio:.0f}x a normal step), "
        f"and every step after that re-reads it.\n"
        f"- Send any message within {cfg['guard_resubmit_minutes']} min to continue as-is.\n"
        f"- Or run /compact first, or /clear for a fresh start (plans live in ~/.claude/orchestrator/plans/).\n"
        f"Your message was saved to {held}:\n{preview}"
    )


def main():
    try:
        data = json.loads(sys.stdin.buffer.read().decode("utf-8", "replace") or "{}")
        reason = decide(data, os.environ, time.time())
    except Exception as exc:  # fail open
        log({"t": time.time(), "action": "error", "error": repr(exc)[:300]})
        return 0
    if reason:
        sys.stdout.write(json.dumps({"decision": "block", "reason": reason}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
