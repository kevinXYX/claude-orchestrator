"""PreToolUse hook for Agent/Task calls: block new agent dispatches while a session is paused, or while plan
usage is at the wrap-up threshold.

The dashboard's Pause button creates ~/.claude/orchestrator/pause/<session_id>. The step that is already running
finishes; when the planner tries to start the next agent it gets this message, records where it stopped in the
plan file, and ends its turn. Continue deletes the flag.

Fail-open: any error or unexpected input lets the call through.
"""
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import limits  # noqa: E402

HOME = limits.HOME


def pause_flag(data):
    session = str(data.get("session_id") or "")
    if not re.fullmatch(r"[0-9a-f-]{36}", session):
        return None
    flag = os.path.join(HOME, "pause", session)
    return flag if os.path.exists(flag) else None


def main():
    try:
        data = json.loads(sys.stdin.buffer.read().decode("utf-8", "replace") or "{}")
        flag = pause_flag(data)
        hit = None if flag else limits.over()
    except Exception:
        return 0
    if flag:
        sys.stderr.write(
            "Paused by the user from the orchestrator dashboard: don't start new agents. Update the plan file "
            "(set each step's Status, add a Log line saying paused), then end your turn with one line saying where "
            f"you stopped. The user resumes with Continue in the dashboard, or by deleting {flag} and saying continue.")
        return 2
    if hit:
        sys.stderr.write(
            f"{limits.describe(hit)}, so don't start new agents. Let the running ones report, update the plan file "
            "(statuses, a Log line saying paused for the usage limit, what's next), then end your turn with a short "
            "summary of where things stand. The user continues after the reset.")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
