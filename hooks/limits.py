"""Live plan-usage readings for the orchestrator's hooks, status line and dashboard.

Claude Code reports how much of the plan's 5-hour and weekly limits is used. The freshest of these wins:
- ~/.claude/orchestrator/limits.json, written by the status line and the dashboard
- the latest rate_limit_event in a dashboard run's event stream
Readings older than MAX_AGE are ignored, and a window whose reset time has passed counts as 0%.
"""
import json
import os
import time
from datetime import datetime

HOME = os.environ.get("CCO_HOME") or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIMITS = os.path.join(HOME, "limits.json")
MAX_AGE = 20 * 60
LABELS = {"five_hour": "5-hour", "seven_day": "weekly"}


def ts(value):
    """Reset time as epoch seconds; Claude Code uses epoch numbers in some places and ISO text in others."""
    if isinstance(value, (int, float)):
        return float(value) / 1000 if value > 1e12 else float(value)
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return None


def from_event(info, at):
    """A rate_limit_event's rate_limit_info -> reading. Utilization there is a fraction (0.76 = 76%)."""
    windows = {}
    for name, w in (info.get("unifiedWindows") or {}).items():
        if isinstance(w, dict) and w.get("utilization") is not None:
            windows[name] = {"pct": float(w["utilization"]) * 100, "resets_at": ts(w.get("resetsAt"))}
    kind = info.get("rateLimitType")
    if kind and kind not in windows and info.get("utilization") is not None:
        windows[kind] = {"pct": float(info["utilization"]) * 100, "resets_at": ts(info.get("resetsAt"))}
    return {"at": at, "source": "run", "windows": windows}


def _from_file():
    try:
        with open(LIMITS, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) and data.get("at") and data.get("windows") else None
    except (OSError, ValueError):
        return None


def _from_runs():
    newest = None
    try:
        for e in os.scandir(os.path.join(HOME, "runs")):
            p = os.path.join(e.path, "events.jsonl")
            try:
                m = os.path.getmtime(p)
            except OSError:
                continue
            if newest is None or m > newest[0]:
                newest = (m, p)
    except OSError:
        return None
    if newest is None or time.time() - newest[0] > MAX_AGE:
        return None
    with open(newest[1], "rb") as f:
        f.seek(0, os.SEEK_END)
        f.seek(max(0, f.tell() - 512 * 1024))
        data = f.read()
    for line in reversed(data.split(b"\n")):
        if b"rate_limit_event" in line:
            try:
                return from_event(json.loads(line).get("rate_limit_info") or {}, newest[0])
            except ValueError:
                continue
    return None


def current():
    """The freshest reading, with expired windows at 0%; None when nothing recent is known."""
    readings = [r for r in (_from_file(), _from_runs()) if r]
    if not readings:
        return None
    best = max(readings, key=lambda r: r["at"])
    if time.time() - best["at"] > MAX_AGE:
        return None
    now = time.time()
    windows = {}
    for name, w in best["windows"].items():
        if w.get("pct") is None:
            continue
        reset = w.get("resets_at")
        windows[name] = {"pct": 0.0 if reset and now >= reset else float(w["pct"]), "resets_at": reset}
    return {"at": best["at"], "source": best.get("source"), "windows": windows}


def write(windows, source):
    data = {"at": time.time(), "source": source, "windows": windows}
    tmp = f"{LIMITS}.{os.getpid()}.tmp"
    try:
        os.makedirs(HOME, exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(tmp, LIMITS)
    except OSError:
        pass


def threshold():
    try:
        with open(os.path.join(HOME, "config.json"), encoding="utf-8") as f:
            return float(json.load(f).get("wrapup_at_percent", 95))
    except (OSError, ValueError, TypeError):
        return 95.0


def over(reading=None):
    """(window, pct, resets_at) for the fullest window at or over the wrap-up threshold, else None."""
    reading = current() if reading is None else reading
    if not reading:
        return None
    fullest = max(((n, w["pct"], w.get("resets_at")) for n, w in reading["windows"].items() if n in LABELS),
                  key=lambda x: x[1], default=None)
    return fullest if fullest and fullest[1] >= threshold() else None


def describe(hit):
    name, pct, reset = hit
    when = datetime.fromtimestamp(reset).strftime("%I:%M %p").lstrip("0") if reset else "later"
    return f"Plan usage is at {pct:.0f}% of the {LABELS.get(name, name)} limit (resets {when})"
