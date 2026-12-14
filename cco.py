"""claude-orchestrator: wire the orchestrate workflow into Claude Code, and measure usage.

  python cco.py install [--dry-run] [--compact-window N] [--no-guard]
  python cco.py uninstall [--dry-run]
  python cco.py status
  python cco.py report [--days 7]
  python cco.py roles [ROLE MODEL [EFFORT]]     e.g. roles coder opus high | roles vscode sonnet[1m]
  python cco.py ui [--port 8765] [--no-browser]
  python cco.py autostart [on|off]             start the dashboard when you sign in to Windows
  python cco.py team seed|status               bot team demo: reset the fictional data / count the queued messages
  python cco.py showcase [--days N] [--out PATH]   write a self-contained HTML page of the dev team's work, clients masked
"""
import argparse
import glob
import hashlib
import json
import os
import re
import shutil
import statistics
import subprocess
import sys
import time
from collections import Counter, defaultdict
from contextlib import closing
from datetime import date, datetime, timedelta, timezone

REPO = os.path.dirname(os.path.abspath(__file__))
CLAUDE = os.path.join(os.path.expanduser("~"), ".claude")
ORCH = os.path.join(CLAUDE, "orchestrator")
SETTINGS = os.path.join(CLAUDE, "settings.json")
CLAUDE_MD = os.path.join(CLAUDE, "CLAUDE.md")
MANIFEST = os.path.join(ORCH, "manifest.json")
MARK_START = "<!-- cco:start - managed by claude-orchestrator; edit claude_md_block.md in the repo and re-run install -->"
MARK_END = "<!-- cco:end -->"
CAP_ENV = "CLAUDE_CODE_MAX_CONCURRENT_SUBAGENTS"
BG_WAIT_ENV = "CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS"  # headless runs stop waiting for busy agents after 600 s by default
BG_WAIT_MS = str(3 * 3600 * 1000)
HOOK_DEST = os.path.join(ORCH, "hooks", "cost_guard.py")
PAUSE_DEST = os.path.join(ORCH, "hooks", "pause_gate.py")
WRAP_DEST = os.path.join(ORCH, "hooks", "wrapup_nudge.py")
STATUS_DEST = os.path.join(ORCH, "hooks", "statusline.py")
# event -> (script tag, matcher, installed script, timeout seconds)
HOOKS = {"UserPromptSubmit": ("cost_guard.py", None, HOOK_DEST, 10),
         "PreToolUse": ("pause_gate.py", "Agent|Task", PAUSE_DEST, 10),
         "PostToolUse": ("wrapup_nudge.py", None, WRAP_DEST, 10)}
HOOK_TAGS = tuple(v[0] for v in HOOKS.values())
FILES = [  # (source in repo, destination)
    ("agents/scout.md", os.path.join(CLAUDE, "agents", "scout.md")),
    ("agents/coder.md", os.path.join(CLAUDE, "agents", "coder.md")),
    ("agents/senior-coder.md", os.path.join(CLAUDE, "agents", "senior-coder.md")),
    ("agents/reviewer.md", os.path.join(CLAUDE, "agents", "reviewer.md")),
    ("agents/design-reviewer.md", os.path.join(CLAUDE, "agents", "design-reviewer.md")),
    ("agents/final-reviewer.md", os.path.join(CLAUDE, "agents", "final-reviewer.md")),
    ("skills/orchestrate/SKILL.md", os.path.join(CLAUDE, "skills", "orchestrate", "SKILL.md")),
    ("hooks/cost_guard.py", HOOK_DEST),
    ("hooks/pause_gate.py", PAUSE_DEST),
    ("hooks/limits.py", os.path.join(ORCH, "hooks", "limits.py")),
    ("hooks/wrapup_nudge.py", WRAP_DEST),
    ("hooks/statusline.py", STATUS_DEST),
]
# Roles: who does what, on which model. Edited with `cco.py roles` or the dashboard.
ROLE_DEFAULTS = {
    "planner": {"model": "opus", "effort": "xhigh"},
    "scout": {"model": "sonnet", "effort": "medium"},
    "coder": {"model": "sonnet", "effort": "xhigh"},
    "high_risk_coder": {"model": "opus", "effort": "xhigh"},
    "reviewer": {"model": "opus", "effort": "xhigh"},
    "design_reviewer": {"model": "sonnet", "effort": "xhigh"},
    "final_reviewer": {"model": "opus", "effort": "xhigh"},
}
ROLE_INFO = {
    "planner": ("Planner (main thread)", "Scopes, plans, routes and decides. Used by dashboard runs; VS Code sessions use the VS Code default model below."),
    "scout": ("Scout", "Read-only code search before planning."),
    "coder": ("Coder", "Implements low and medium risk steps."),
    "high_risk_coder": ("Senior coder", "Implements high-risk steps and steps escalated after failed reviews."),
    "reviewer": ("Step reviewer", "Reviews each code change against its spec and runs its checks."),
    "design_reviewer": ("Design reviewer", "Compares built screens with the design's artboards, one screen per review."),
    "final_reviewer": ("Final reviewer", "Final gate over the whole change against the Acceptance list."),
}
AGENT_ROLES = {"agents/scout.md": "scout", "agents/coder.md": "coder", "agents/senior-coder.md": "high_risk_coder",
               "agents/reviewer.md": "reviewer", "agents/design-reviewer.md": "design_reviewer",
               "agents/final-reviewer.md": "final_reviewer"}
MODELS = ["opus", "sonnet", "haiku", "fable", "inherit"]
EFFORTS = ["low", "medium", "high", "xhigh", "max"]
VSCODE_MODELS = ["opus[1m]", "opus", "sonnet[1m]", "sonnet", "opusplan", "fable", "haiku"]
MODEL_ID = re.compile(r"claude-[a-z0-9-]+(\[1m\])?")


def sha(path):
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def installed_config():
    """Repo defaults overlaid with the installed config, so new keys show up after an upgrade."""
    return {**read_json(os.path.join(REPO, "config.json"), {}), **(read_json(os.path.join(ORCH, "config.json"), None) or {})}


def save_config(cfg):
    os.makedirs(ORCH, exist_ok=True)
    write_json_atomic(os.path.join(ORCH, "config.json"), cfg)


def get_roles(cfg):
    out = {k: dict(v) for k, v in ROLE_DEFAULTS.items()}
    for key, value in (cfg.get("roles") or {}).items():
        if key in out and isinstance(value, dict):
            out[key].update({k: v for k, v in value.items() if k in ("model", "effort") and v})
    return out


def check_role(model, effort):
    if model not in MODELS and not MODEL_ID.fullmatch(model or ""):
        raise ValueError(f"unknown model {model!r}: use {', '.join(MODELS)} or a full model id")
    if effort not in EFFORTS:
        raise ValueError(f"unknown effort {effort!r}: use {', '.join(EFFORTS)}")


def role_text(role):
    return role["model"] if role["model"] == "haiku" else f"{role['model']}, effort {role['effort']}"


def rendered(rel, cfg):
    """Bytes to install for a repo file. Agent model/effort and the skill's Models list come from the roles."""
    with open(os.path.join(REPO, rel), encoding="utf-8") as f:
        text = f.read()
    roles = get_roles(cfg)
    if rel in AGENT_ROLES:
        role = roles[AGENT_ROLES[rel]]
        text = re.sub(r"(?m)^model: .*$", f"model: {role['model']}", text, count=1)
        # Haiku doesn't take an effort level.
        text = re.sub(r"(?m)^effort: .*\n", "" if role["model"] == "haiku" else f"effort: {role['effort']}\n", text, count=1)
    elif rel.endswith("SKILL.md"):
        for key, role in roles.items():
            text = text.replace("{{%s}}" % key, role_text(role))
    return text.encode("utf-8")


def sync_files(cfg, man, dry=False, say=print, backup_dir=None):
    """Write each managed file whose rendered content changed; back up files someone edited by hand."""
    known = dict(man.get("files", {}))
    backups = man.setdefault("backups", {})
    backup_dir = backup_dir or os.path.join(ORCH, "backups", time.strftime("%Y%m%d-%H%M%S"))
    for rel, dest in FILES:
        data = rendered(rel, cfg)
        digest = hashlib.sha256(data).hexdigest()
        man.setdefault("files", {})[dest] = digest
        if os.path.exists(dest):
            current = sha(dest)
            if current == digest:
                continue
            if known.get(dest) != current and dest not in backups:
                b = os.path.join(backup_dir, os.path.relpath(dest, CLAUDE))
                say(f"back up existing {dest} -> {b}")
                backups[dest] = b
                if not dry:
                    copy(dest, b)
        say(f"write {dest}")
        if not dry:
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            with open(dest, "wb") as f:
                f.write(data)


def set_roles(updates, vscode_model=None):
    """Validate and save role changes, then re-render the installed agents and skill."""
    cfg = installed_config()
    roles = get_roles(cfg)
    for key, value in (updates or {}).items():
        if key not in roles:
            raise ValueError(f"unknown role {key!r}: use {', '.join(roles)}")
        model, effort = value.get("model") or roles[key]["model"], value.get("effort") or roles[key]["effort"]
        check_role(model, effort)
        roles[key] = {"model": model, "effort": effort}
    cfg["roles"] = roles
    save_config(cfg)
    man = read_json(MANIFEST, None)
    if man:
        sync_files(cfg, man, say=lambda _msg: None)
        write_json_atomic(MANIFEST, man)
    if vscode_model:
        set_vscode_model(vscode_model)
    return roles


def set_vscode_model(model):
    if model not in VSCODE_MODELS and not MODEL_ID.fullmatch(model):
        raise ValueError(f"unknown VS Code model {model!r}: use {', '.join(VSCODE_MODELS)} or a full model id")
    settings = read_json(SETTINGS, {})
    if settings.get("model") == model:
        return
    copy(SETTINGS, os.path.join(ORCH, "backups", time.strftime("%Y%m%d-%H%M%S"), "settings.json"))
    settings["model"] = model
    write_json_atomic(SETTINGS, settings)


def read_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def write_json_atomic(path, data):
    tmp = f"{path}.cco-tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    os.replace(tmp, path)


def copy(src, dest):
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    shutil.copy2(src, dest)


def hook_command(script):
    exe = sys.executable.replace("\\", "/")
    script = script.replace("\\", "/")
    q = lambda p: f'"{p}"' if " " in p else p
    return f"{q(exe)} {q(script)}"


def our_hook(group, tags=HOOK_TAGS):
    return any(tag in (h.get("command") or "") for h in group.get("hooks", []) for tag in tags)


def drop_our_hooks(settings):
    hooks = settings.get("hooks") or {}
    changed = False
    for event in HOOKS:
        groups = hooks.get(event)
        if not groups:
            continue
        kept = [g for g in groups if not our_hook(g)]
        if len(kept) == len(groups):
            continue
        changed = True
        if kept:
            hooks[event] = kept
        else:
            del hooks[event]
    if not hooks:
        settings.pop("hooks", None)
    return changed


def add_our_hooks(settings, guard=True):
    for event, (tag, matcher, script, timeout) in HOOKS.items():
        if event == "UserPromptSubmit" and not guard:
            continue
        group = {"hooks": [{"type": "command", "command": hook_command(script), "timeout": timeout}]}
        if matcher:
            group = {"matcher": matcher, **group}
        settings.setdefault("hooks", {}).setdefault(event, []).append(group)


def strip_block(text):
    if MARK_START not in text:
        return text
    head, rest = text.split(MARK_START, 1)
    tail = rest.split(MARK_END, 1)[1] if MARK_END in rest else ""
    return (head.rstrip() + "\n\n" + tail.lstrip()).strip() + "\n" if (head.strip() or tail.strip()) else ""


# ---------------------------------------------------------------- install / uninstall

def install(args):
    dry = args.dry_run
    stamp = time.strftime("%Y%m%d-%H%M%S")
    backup_dir = os.path.join(ORCH, "backups", stamp)
    old = read_json(MANIFEST, {})
    man = {"installed_at": stamp, "repo": REPO, "files": dict(old.get("files", {})), "backups": dict(old.get("backups", {})),
           "settings": dict(old.get("settings", {})), "claude_md_created": old.get("claude_md_created", False)}
    say = lambda msg: print(("[dry-run] " if dry else "") + msg)

    cfg = installed_config()
    cfg_dest = os.path.join(ORCH, "config.json")
    if read_json(cfg_dest, None) != cfg:
        say(f"write {cfg_dest} (your values kept, new defaults added)")
        if not dry:
            save_config(cfg)
    sync_files(cfg, man, dry, say, backup_dir)

    # settings.json: guard hook + auto-compact window
    settings = read_json(SETTINGS, {})
    before = json.dumps(settings, sort_keys=True)
    drop_our_hooks(settings)
    add_our_hooks(settings, guard=not args.no_guard)
    window = args.compact_window or cfg.get("auto_compact_window", 400000)
    current = settings.get("autoCompactWindow")
    if "autoCompactWindow" not in man["settings"]:
        man["settings"]["autoCompactWindow"] = {"had": "autoCompactWindow" in settings, "previous": current}
    if current is None or args.compact_window:
        settings["autoCompactWindow"] = window
        man["settings"]["autoCompactWindow"]["set_to"] = window
    elif current != window:
        say(f"keeping your autoCompactWindow={current} (pass --compact-window N to change it)")
    # Hard cap on parallel subagents: Claude Code refuses launches beyond it. And let headless runs wait for
    # their agents instead of killing them 600 s after the planner's turn ends.
    env = settings.setdefault("env", {})
    for key, name, value in (("maxAgents", CAP_ENV, str(cfg.get("max_concurrent_agents", 3))), ("bgWait", BG_WAIT_ENV, BG_WAIT_MS)):
        if key not in man["settings"]:
            man["settings"][key] = {"had": name in env, "previous": env.get(name)}
        if env.get(name) != value:
            env[name] = value
            man["settings"][key]["set_to"] = value
    # Status line: shows plan usage and records it for the wrap-up hooks. Only when you don't have your own.
    line = settings.get("statusLine")
    ours = isinstance(line, dict) and "statusline.py" in (line.get("command") or "")
    if line is None or ours:
        settings["statusLine"] = {"type": "command", "command": hook_command(STATUS_DEST), "padding": 0}
        man["settings"]["statusLine"] = True
    else:
        say("keeping your own statusLine; plan usage then comes from dashboard runs only")
    if json.dumps(settings, sort_keys=True) != before:
        b = os.path.join(backup_dir, "settings.json")
        say(f"update {SETTINGS} (backup -> {b})")
        if not dry:
            if os.path.exists(SETTINGS):
                copy(SETTINGS, b)
            write_json_atomic(SETTINGS, settings)

    # global CLAUDE.md block
    with open(os.path.join(REPO, "claude_md_block.md"), encoding="utf-8") as f:
        block = f"{MARK_START}\n{f.read().strip()}\n{MARK_END}\n"
    if os.path.exists(CLAUDE_MD):
        with open(CLAUDE_MD, encoding="utf-8") as f:
            text = f.read()
        new = strip_block(text)
        new = (new.rstrip() + "\n\n" if new.strip() else "") + block
    else:
        text, new = None, block
        man["claude_md_created"] = True
    if new != text:
        say(f"update {CLAUDE_MD}")
        if not dry:
            with open(CLAUDE_MD, "w", encoding="utf-8", newline="\n") as f:
                f.write(new)

    if not dry:
        os.makedirs(os.path.join(ORCH, "plans"), exist_ok=True)
        write_json_atomic(MANIFEST, man)
    print("done." if not dry else "dry run only; nothing changed.")
    if not dry:
        print("Open a new Claude Code session (or restart VS Code) so the new agents directory is picked up.")


def uninstall(args):
    dry = args.dry_run
    man = read_json(MANIFEST, None)
    if not man:
        print("nothing to uninstall (no manifest).")
        return
    say = lambda msg: print(("[dry-run] " if dry else "") + msg)
    for dest, digest in man.get("files", {}).items():
        if not os.path.exists(dest):
            continue
        if sha(dest) != digest:
            say(f"left {dest} in place: it changed since install")
            continue
        say(f"remove {dest}")
        backup = man.get("backups", {}).get(dest)
        if not dry:
            os.remove(dest)
            if backup and os.path.exists(backup):
                copy(backup, dest)
                print(f"  restored your earlier version from {backup}")
    for d in (os.path.join(CLAUDE, "skills", "orchestrate"), os.path.join(CLAUDE, "agents"), os.path.join(ORCH, "hooks")):
        if not dry and os.path.isdir(d) and not os.listdir(d):
            os.rmdir(d)

    settings = read_json(SETTINGS, {})
    changed = drop_our_hooks(settings)
    acw = man.get("settings", {}).get("autoCompactWindow")
    if acw and "set_to" in acw:
        if settings.get("autoCompactWindow") == acw["set_to"]:
            if acw["had"]:
                settings["autoCompactWindow"] = acw["previous"]
            else:
                settings.pop("autoCompactWindow", None)
            changed = True
        else:
            say(f"left autoCompactWindow={settings.get('autoCompactWindow')} (you changed it since install)")
    line = settings.get("statusLine")
    if man.get("settings", {}).get("statusLine") and isinstance(line, dict) and "statusline.py" in (line.get("command") or ""):
        settings.pop("statusLine")
        changed = True
    env = settings.get("env") or {}
    for key, name in (("maxAgents", CAP_ENV), ("bgWait", BG_WAIT_ENV)):
        rec = man.get("settings", {}).get(key)
        if rec and "set_to" in rec and env.get(name) == rec["set_to"]:
            if rec["had"]:
                env[name] = rec["previous"]
            else:
                env.pop(name, None)
            changed = True
    if not env:
        settings.pop("env", None)
    if changed:
        say(f"update {SETTINGS}")
        if not dry:
            write_json_atomic(SETTINGS, settings)

    if os.path.exists(CLAUDE_MD):
        with open(CLAUDE_MD, encoding="utf-8") as f:
            text = f.read()
        new = strip_block(text)
        if new != text:
            if not new.strip() and man.get("claude_md_created"):
                say(f"remove {CLAUDE_MD}")
                if not dry:
                    os.remove(CLAUDE_MD)
            else:
                say(f"remove the managed block from {CLAUDE_MD}")
                if not dry:
                    with open(CLAUDE_MD, "w", encoding="utf-8", newline="\n") as f:
                        f.write(new)
    if os.path.exists(STARTUP_LINK):
        say(f"remove {STARTUP_LINK}")
        if not dry:
            os.remove(STARTUP_LINK)
    if not dry:
        os.remove(MANIFEST)
    print(f"done. Plans, held prompts, guard.log and backups stay in {ORCH}." if not dry else "dry run only; nothing changed.")


STARTUP_LINK = os.path.join(os.environ.get("APPDATA", ""), "Microsoft", "Windows", "Start Menu", "Programs",
                            "Startup", "Claude Orchestrator dashboard.lnk")


def ps_quote(text):
    for q in "'‘’‚‛":  # PowerShell ends single-quoted strings at curly quotes too
        text = text.replace(q, q + q)
    return "'" + text + "'"


def set_autostart(on):
    """Add or remove a Startup-folder shortcut that runs the dashboard minimized, without opening a browser."""
    if os.name != "nt":
        raise SystemExit("autostart is only set up for Windows; add `python cco.py ui --no-browser` to your login items.")
    if not on:
        if os.path.exists(STARTUP_LINK):
            os.remove(STARTUP_LINK)
        return
    script = (f"$s = (New-Object -ComObject WScript.Shell).CreateShortcut({ps_quote(STARTUP_LINK)}); "
              f"$s.TargetPath = {ps_quote(sys.executable)}; "
              f"$s.Arguments = {ps_quote(chr(34) + os.path.join(REPO, 'cco.py') + chr(34) + ' ui --no-browser')}; "
              f"$s.WorkingDirectory = {ps_quote(REPO)}; $s.WindowStyle = 7; "
              f"$s.Description = 'Claude Orchestrator dashboard (http://127.0.0.1:8765)'; $s.Save()")
    subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script], check=True, capture_output=True)


def autostart_cmd(args):
    if args.state:
        set_autostart(args.state == "on")
    on = os.path.exists(STARTUP_LINK)
    print(f"autostart: {'on' if on else 'off'}" + (f" ({STARTUP_LINK})" if on else ""))
    if on:
        print("The dashboard starts minimized when you sign in; open http://127.0.0.1:8765 or the desktop shortcut.")


def status(_args):
    man = read_json(MANIFEST, None)
    cfg = installed_config()
    print(f"installed: {'yes, ' + man['installed_at'] if man else 'no'}")
    print_roles(cfg)
    for rel, dest in FILES:
        state = "missing"
        if os.path.exists(dest):
            state = "ok" if sha(dest) == hashlib.sha256(rendered(rel, cfg)).hexdigest() else "differs from repo (re-run install)"
        print(f"  {dest}: {state}")
    s = read_json(SETTINGS, {})
    hooks = s.get("hooks") or {}
    on = lambda event: "on" if any(our_hook(g, (HOOKS[event][0],)) for g in hooks.get(event, [])) else "off"
    print(f"settings: model={s.get('model')} autoCompactWindow={s.get('autoCompactWindow')} "
          f"cost_guard={on('UserPromptSubmit')} pause_gate={on('PreToolUse')}")
    for model, ms in (s.get("modelSettings") or {}).items():
        print(f"  {model}: {ms}")
    md = open(CLAUDE_MD, encoding="utf-8").read() if os.path.exists(CLAUDE_MD) else ""
    print(f"CLAUDE.md block: {'present' if MARK_START in md else 'absent'}")
    print(f"dashboard autostart: {'on' if os.path.exists(STARTUP_LINK) else 'off'}")
    week = time.time() - 7 * 86400
    events = Counter()
    try:
        with open(os.path.join(ORCH, "guard.log"), encoding="utf-8") as f:
            for line in f:
                e = json.loads(line)
                if e.get("t", 0) >= week:
                    events[e.get("action")] += 1
    except (OSError, ValueError):
        pass
    print(f"guard, last 7 days: {dict(events) or 'no events'}")
    plans = sum(len(fs) for _, _, fs in os.walk(os.path.join(ORCH, "plans")))
    print(f"plan files: {plans} in {os.path.join(ORCH, 'plans')}")


def print_roles(cfg):
    print("roles:")
    for key, role in get_roles(cfg).items():
        print(f"  {key:16s} {role_text(role):24s} {ROLE_INFO[key][1]}")
    print(f"  {'vscode default':16s} {str(read_json(SETTINGS, {}).get('model')):24s} The planner model in your VS Code sessions (settings.json).")


def roles_cmd(args):
    if args.role:
        if not args.model:
            raise SystemExit("usage: cco.py roles ROLE MODEL [EFFORT]   e.g. cco.py roles coder opus high")
        try:
            if args.role == "vscode":
                set_vscode_model(args.model)
            else:
                set_roles({args.role: {"model": args.model, "effort": args.effort}})
        except ValueError as exc:
            raise SystemExit(f"error: {exc}")
        print("saved; Claude Code picks up agent changes within a few seconds.")
    print_roles(installed_config())


# ---------------------------------------------------------------- usage report

# $ per MTok at API list price: (input, output, cache read). Cache writes: 5m 1.25x, 1h 2x input.
PRICES = [
    ("claude-opus-5-5", 4.0, 20.0, 0.20), ("claude-opus-5", 5.0, 25.0, 0.50), ("claude-opus-4-1", 15.0, 75.0, 1.50),
    ("claude-opus-4-0", 15.0, 75.0, 1.50), ("claude-opus-4", 5.0, 25.0, 0.50), ("claude-fable-5-1", 10.0, 50.0, 0.25),
    ("claude-mythos-5-1", 10.0, 50.0, 0.25), ("claude-fable", 10.0, 50.0, 1.00), ("claude-mythos", 10.0, 50.0, 1.00),
    ("claude-sonnet-5", 2.0, 10.0, 0.20), ("claude-sonnet-4", 3.0, 15.0, 0.30), ("claude-haiku-4-5", 1.0, 5.0, 0.10),
]


def family(model):
    parts = model.replace("claude-", "").split("-")
    nums = [p for p in parts[1:] if p.isdigit() and len(p) <= 2]
    return f"{parts[0]}-{'.'.join(nums)}" if nums else model


OUTCOME = re.compile(r"\b(?:VERDICT|STATUS):\s*\**\s*(PASS|FIX|ESCALATE|DONE|PARTIAL|BLOCKED)\b")
GRADED = ("reviewer", "design-reviewer", "final-reviewer", "coder", "senior-coder")


def block_outcome(block):
    """(is_handback, outcome) for one assistant content block: the verdict or status named in a SubagentHandback
    message or in plain text, else None. Shared by scan and the showcase page."""
    handback = block.get("name") == "SubagentHandback"
    text = (block.get("input") or {}).get("message") if handback else block.get("text")
    m = OUTCOME.search(text) if isinstance(text, str) else None
    return handback, (m.group(1) if m else None)


def scan(since):
    """Usage rows, limit hits and agent outcomes (review verdicts, coder statuses) since a time."""
    root = os.path.join(CLAUDE, "projects")
    since_iso = since.strftime("%Y-%m-%dT%H:%M:%S")
    rows, limits, outcomes, seen, graded = [], [], [], set(), set()
    for dirpath, _, files in os.walk(root):
        for fn in files:
            path = os.path.join(dirpath, fn)
            if not fn.endswith(".jsonl") or os.path.getmtime(path) < since.timestamp():
                continue
            parts = os.path.relpath(path, root).split(os.sep)
            lane = "workflow" if "workflows" in parts else "subagent" if "subagents" in parts else "main"
            agent = "main"
            if lane != "main":
                agent = (read_json(path[:-6] + ".meta.json", {}) or {}).get("agentType") or lane
            handbacks, last_text = [], None
            with open(path, "rb") as fh:
                for raw in fh:
                    if b'"assistant"' not in raw:
                        continue
                    try:
                        o = json.loads(raw)
                    except ValueError:
                        continue
                    ts = o.get("timestamp") or ""
                    if o.get("type") != "assistant" or ts < since_iso:
                        continue
                    msg = o.get("message") or {}
                    model = msg.get("model") or ""
                    if model == "<synthetic>":
                        text = next((c.get("text", "") for c in msg.get("content") or [] if isinstance(c, dict)), "")
                        if "hit your" in text and "limit" in text:
                            limits.append((ts, "weekly" if "weekly" in text else "session"))
                        continue
                    if agent in GRADED:
                        # Count the formal handback; a verdict only in plain text counts once per file, as a fallback.
                        for c in msg.get("content") or []:
                            handback, found = block_outcome(c)
                            if found and handback and c.get("id") not in graded:
                                graded.add(c.get("id"))
                                handbacks.append({"ts": ts, "agent": agent, "outcome": found, "project": parts[0]})
                            elif found and not handback:
                                last_text = {"ts": ts, "agent": agent, "outcome": found, "project": parts[0]}
                    u = msg.get("usage")
                    key = (msg.get("id"), o.get("requestId"))
                    if not u or key in seen:
                        continue
                    seen.add(key)
                    cc = u.get("cache_creation") or {}
                    w1h = cc.get("ephemeral_1h_input_tokens") or 0
                    w5m = cc.get("ephemeral_5m_input_tokens") or 0
                    if not cc:
                        w5m = u.get("cache_creation_input_tokens") or 0
                    inp, rd, out = (u.get(k) or 0 for k in ("input_tokens", "cache_read_input_tokens", "output_tokens"))
                    pi, po, pr = next(((a, b, c) for p, a, b, c in PRICES if model.startswith(p)), (0, 0, 0))
                    fast = 2.0 if u.get("speed") == "fast" else 1.0
                    write_cost = (w5m * 1.25 + w1h * 2.0) * pi / 1e6 * fast
                    rows.append({
                        "ts": ts, "model": family(model), "lane": lane, "agent": agent, "session": o.get("sessionId"),
                        "project": parts[0], "file": path, "ctx": inp + w5m + w1h + rd, "writes": w5m + w1h,
                        "cost": (inp * pi + rd * pr + out * po) / 1e6 * fast + write_cost, "write_cost": write_cost,
                    })
            outcomes.extend(handbacks or ([last_text] if last_text else []))
    rows.sort(key=lambda r: r["ts"])
    return rows, limits, outcomes


def summarize(rows, limits, outcomes, window):
    total = sum(r["cost"] for r in rows)
    main = [r for r in rows if r["lane"] == "main"]
    main_cost = sum(r["cost"] for r in main)
    rebuild_cost, rebuilds, last = 0.0, 0, {}
    for r in rows:
        t = datetime.fromisoformat(r["ts"].replace("Z", "+00:00"))
        prev = last.get(r["file"])
        last[r["file"]] = t
        if prev and r["writes"] >= 100000 and (t - prev) > timedelta(minutes=55):
            rebuilds += 1
            rebuild_cost += r["write_cost"]
    hours = {(ts[:13], kind) for ts, kind in limits}
    by = lambda key: Counter({k: v for k, v in _sum_by(rows, key).items()})
    return {
        "total": total, "requests": len(rows),
        "lane": by("lane"), "agent": by("agent"), "model": by("model"),
        "main_ctx_median": statistics.median(r["ctx"] for r in main) if main else 0,
        "main_cost_over_window": sum(r["cost"] for r in main if r["ctx"] > window) / main_cost if main_cost else 0,
        "rebuilds": rebuilds, "rebuild_cost": rebuild_cost,
        "session_limit_hours": sum(1 for _, k in hours if k == "session"),
        "weekly_limit_hours": sum(1 for _, k in hours if k == "weekly"),
        "outcomes": Counter((o["agent"], o["outcome"]) for o in outcomes),
    }


def _sum_by(rows, key):
    out = defaultdict(float)
    for r in rows:
        out[r[key]] += r["cost"]
    return out


def session_title(rows, session):
    files = {r["file"] for r in rows if r["session"] == session and r["lane"] == "main"}
    for path in files:
        title = None
        with open(path, "rb") as fh:
            for raw in fh:
                if b'"ai-title"' in raw:
                    try:
                        title = json.loads(raw).get("aiTitle") or title
                    except ValueError:
                        pass
        if title:
            return title
    return "?"


def report(args):
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    days = args.days
    now = datetime.now(timezone.utc)
    cur_start, prev_start = now - timedelta(days=days), now - timedelta(days=2 * days)
    window = read_json(SETTINGS, {}).get("autoCompactWindow") or 400000
    rows, limits, outcomes = scan(prev_start)
    cur_iso = cur_start.strftime("%Y-%m-%dT%H:%M:%S")
    cur = [r for r in rows if r["ts"] >= cur_iso]
    prev = [r for r in rows if r["ts"] < cur_iso]
    a = summarize(prev, [x for x in limits if x[0] < cur_iso], [o for o in outcomes if o["ts"] < cur_iso], window)
    b = summarize(cur, [x for x in limits if x[0] >= cur_iso], [o for o in outcomes if o["ts"] >= cur_iso], window)

    print(f"Claude Code usage, last {days} days vs the {days} days before (API list prices as a proxy for plan usage)\n")
    line = lambda label, x, y: print(f"  {label:44s} {x:>12} {y:>12}")
    line("", "previous", "current")
    money = lambda v: f"${v:,.0f}"
    pct = lambda v, t: f"{100 * v / t:.0f}%" if t else "-"
    line("total", money(a["total"]), money(b["total"]))
    line("requests", f"{a['requests']:,}", f"{b['requests']:,}")
    line("session-limit hits (hours with a hit)", a["session_limit_hours"], b["session_limit_hours"])
    line("weekly-limit hits (hours with a hit)", a["weekly_limit_hours"], b["weekly_limit_hours"])
    line("main thread: median context", f"{a['main_ctx_median'] / 1000:.0f}k", f"{b['main_ctx_median'] / 1000:.0f}k")
    line(f"main thread: share of cost above {window // 1000}k ctx", pct(a["main_cost_over_window"], 1), pct(b["main_cost_over_window"], 1))
    line("cache rebuilds after >55 min idle", f"{a['rebuilds']} / {money(a['rebuild_cost'])}", f"{b['rebuilds']} / {money(b['rebuild_cost'])}")
    for title, key in (("by lane", "lane"), ("by agent", "agent"), ("by model", "model")):
        print(f"\n  {title}")
        for k in sorted(set(a[key]) | set(b[key]), key=lambda k: -b[key].get(k, 0) - a[key].get(k, 0) / 1e6):
            line(f"  {k}", f"{money(a[key].get(k, 0))} {pct(a[key].get(k, 0), a['total']):>4}",
                 f"{money(b[key].get(k, 0))} {pct(b[key].get(k, 0), b['total']):>4}")

    print("\n  quality signals (from agent reports)")
    groups = (("step reviews: pass/fix/escalate", "reviewer", ("PASS", "FIX", "ESCALATE")),
              ("design reviews: pass/fix/escalate", "design-reviewer", ("PASS", "FIX", "ESCALATE")),
              ("final reviews: pass/fix/escalate", "final-reviewer", ("PASS", "FIX", "ESCALATE")),
              ("coder: done/partial/blocked", "coder", ("DONE", "PARTIAL", "BLOCKED")),
              ("senior-coder: done/partial/blocked", "senior-coder", ("DONE", "PARTIAL", "BLOCKED")))
    for label, agent, keys in groups:
        fmt = lambda s: "/".join(str(s["outcomes"].get((agent, k), 0)) for k in keys)
        line(f"  {label}", fmt(a), fmt(b))
    reviews = sum(v for (ag, _), v in b["outcomes"].items() if ag in ("reviewer", "design-reviewer", "final-reviewer"))
    bounced = sum(v for (ag, k), v in b["outcomes"].items() if ag in ("reviewer", "design-reviewer", "final-reviewer") and k != "PASS")
    if reviews >= 5 and bounced / reviews > 0.3:
        print(f"  {bounced} of {reviews} reviews sent work back. If one project dominates, put a rule in its CLAUDE.md"
              " ('orchestrator: senior-coder for every step') or raise the coder model: cco.py roles coder opus")

    print("\n  top sessions (current window)")
    by_session = _sum_by(cur, "session")
    for sid, cost in sorted(by_session.items(), key=lambda kv: -kv[1])[:5]:
        rs = [r for r in cur if r["session"] == sid]
        peak = max((r["ctx"] for r in rs if r["lane"] == "main"), default=0)
        print(f"    {money(cost):>7}  peak {peak // 1000:>4}k  {rs[0]['project'][-30:]:30s}  {session_title(cur, sid)[:60]}")


# ---------------------------------------------------------------- bot team demo

TEAM_RUNNING = ("planning", "executing", "running", "pausing")  # the same states as ui_server.RUNNING


def team_db_path():
    """The demo database: team.db in config.json, else CCO_TEAM_DB, else the default (same rule as ui_server.team_db)."""
    from team import loan_crm
    block = installed_config().get("team")
    configured = block.get("db") if isinstance(block, dict) else ""
    configured = configured.strip() if isinstance(configured, str) else ""
    return os.path.expanduser(configured) if configured else str(loan_crm.db_path())


def pid_alive(pid):
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":  # os.kill(pid, 0) would terminate the process on Windows
        out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH", "/FO", "CSV"], capture_output=True, text=True).stdout
        return f'"{pid}"' in out
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def running_team_run():
    """Id of a bot team run that is still working, else None.

    The dashboard knows its runs by their processes; another process can't, so this reads each run's meta.json and
    checks that the claude process it recorded is still alive (a run left "executing" by a closed dashboard is not).
    """
    for path in glob.glob(os.path.join(ORCH, "runs", "*", "meta.json")):
        try:
            meta = read_json(path, None)
        except (OSError, ValueError):
            continue
        if (isinstance(meta, dict) and meta.get("kind") == "team" and meta.get("status") in TEAM_RUNNING
                and pid_alive(meta.get("pid"))):
            return meta.get("id")
    return None


def team_trace(args):
    from team import trace
    run = getattr(args, "run", None)
    if not run:
        raise SystemExit("usage: python cco.py team trace <run id or run folder> [--out DIR]")
    try:
        got = trace.export(run, getattr(args, "out", None))
    except trace.TraceError as exc:
        raise SystemExit(str(exc))
    counts = ", ".join(f"{n} {k}" for k, n in sorted(got["counts"].items()) if k != "events")
    print(f"Run {got['run_id']}: {got['counts']['events']} events, {counts}")
    print(f"trace:  {got['trace']}")
    print(f"events: {got['events']}")


def team_cmd(args):
    if args.action == "trace":
        return team_trace(args)
    from team import loan_crm
    db = team_db_path()
    if args.action == "seed":
        busy = running_team_run()
        if busy:
            raise SystemExit(f"A bot team run is still running ({busy}). Wait for it to finish or stop it in the dashboard, "
                             "then run this again.")
        with closing(loan_crm.connect(db)) as conn:
            deals = loan_crm.seed(conn, date.today())
        print(f"Demo data reset: {deals} deals, no messages, empty outbox.")
        print(f"database: {db}")
        return
    if not os.path.exists(db):
        print(f"No demo database yet at {db}. Run `python cco.py team seed` to create it.")
        return
    with closing(loan_crm.connect(db)) as conn:
        counts = Counter(a["status"] for a in loan_crm.list_actions(conn))
        deals = len(loan_crm.list_deals(conn))
    print(f"database: {db}")
    print(f"deals: {deals}")
    for status in ("pending", "approved", "rejected", "sent", "applied"):
        print(f"{status}: {counts[status]}")


def showcase_cmd(args):
    """Write the real-work showcase page (see showcase.py). Reads and writes only under the orchestrator home."""
    import showcase
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    code = showcase.run(ORCH, CLAUDE, REPO, args.days, args.out, block_outcome)
    if code:
        sys.exit(code)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("install")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--compact-window", type=int, help="auto-compact threshold in tokens (default from config.json)")
    p.add_argument("--no-guard", action="store_true", help="don't register the idle-cache guard hook")
    p = sub.add_parser("roles", help="show or change which model each role uses",
                       description="Roles: " + ", ".join(ROLE_DEFAULTS) + ", vscode. Models: " + ", ".join(MODELS)
                       + " or a full model id. Efforts: " + ", ".join(EFFORTS) + ".")
    p.add_argument("role", nargs="?", choices=list(ROLE_DEFAULTS) + ["vscode"])
    p.add_argument("model", nargs="?")
    p.add_argument("effort", nargs="?", choices=EFFORTS)
    p = sub.add_parser("uninstall")
    p.add_argument("--dry-run", action="store_true")
    sub.add_parser("status")
    p = sub.add_parser("report")
    p.add_argument("--days", type=int, default=7)
    p = sub.add_parser("ui", help="open the local dashboard")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--no-browser", action="store_true")
    p = sub.add_parser("autostart", help="start the dashboard when you sign in to Windows")
    p.add_argument("state", nargs="?", choices=["on", "off"])
    p = sub.add_parser("team", help="bot team demo: reset the fictional data, count the queued messages, or export a run trace")
    p.add_argument("action", choices=["seed", "status", "trace"])
    p.add_argument("run", nargs="?", help="trace: the run id, or the path of a run folder")
    p.add_argument("--out", help="trace: folder for trace.md and events.sanitized.jsonl (default: trace-<run id> here)")
    p = sub.add_parser("showcase", help="write a self-contained HTML page of the dev team's real work, client projects masked",
                       description="Reads <orchestrator home>/showcase.json (see docs/showcase.example.json) and writes one HTML "
                       "page, by default <orchestrator home>/showcase/index.html. Exit 2 and nothing written if the config is "
                       "wrong, --out is inside this repo, or anything identifying slips into the page.")
    p.add_argument("--days", type=int, help="count only agent runs from the last N days (default: every transcript on disk)")
    p.add_argument("--out", help="where to write the page (default: <orchestrator home>/showcase/index.html; never inside the repo)")
    args = ap.parse_args()
    if args.cmd == "ui":
        import ui_server
        ui_server.serve(args.port, not args.no_browser)
        return
    {"install": install, "uninstall": uninstall, "status": status, "report": report, "roles": roles_cmd,
     "autostart": autostart_cmd, "team": team_cmd, "showcase": showcase_cmd}[args.cmd](args)


if __name__ == "__main__":
    main()
