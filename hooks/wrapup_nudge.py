"""PostToolUse hook: when plan usage is near its limit, tell the agent to wrap up after this step.

Fail-open: any error, or no fresh usage reading, adds nothing.
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import limits  # noqa: E402

WRAP_UP = ("{state}. Wrap up now so nothing is left half-done. If you are a worker or reviewer: finish only the change "
           "in progress, run its check once, and report (STATUS PARTIAL with exactly what's left, if it isn't finished). "
           "If you are the planner: start no new agents, wait for the running ones to report, update the plan file "
           "(statuses, log, what's next), then end your turn with a short summary of where things stand.")


def main():
    try:
        sys.stdin.buffer.read()
        hit = limits.over()
        if hit:
            sys.stdout.write(json.dumps({"hookSpecificOutput": {
                "hookEventName": "PostToolUse", "additionalContext": WRAP_UP.format(state=limits.describe(hit))}}))
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
