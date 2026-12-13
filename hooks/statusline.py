"""Status line: shows plan usage and context, and records the usage reading for the orchestrator's hooks."""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import limits  # noqa: E402


def main():
    try:
        data = json.loads(sys.stdin.buffer.read().decode("utf-8", "replace") or "{}")
    except ValueError:
        data = {}
    windows = {}
    for name in limits.LABELS:
        w = (data.get("rate_limits") or {}).get(name) or {}
        if w.get("used_percentage") is not None:
            windows[name] = {"pct": float(w["used_percentage"]), "resets_at": limits.ts(w.get("resets_at"))}
    if windows:
        limits.write(windows, "statusline")
    parts = [(data.get("model") or {}).get("display_name")]
    parts += [f"{'5h' if n == 'five_hour' else 'week'} {w['pct']:.0f}%" for n, w in windows.items()]
    used = (data.get("context_window") or {}).get("used_percentage")
    if used is not None:
        parts.append(f"context {float(used):.0f}%")
    hit = limits.over({"at": 0, "windows": windows}) if windows else None
    sys.stdout.write(" | ".join(p for p in parts if p) + (" | wrapping up" if hit else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
