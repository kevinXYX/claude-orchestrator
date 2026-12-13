"""Git branch per dashboard run: create it at the start, keep the project on it, list its commits.

Only creates and switches branches. Never stashes, resets, deletes branches or discards changes.
"""
import os
import re
import subprocess

IN_PROGRESS = ("MERGE_HEAD", "rebase-merge", "rebase-apply", "CHERRY_PICK_HEAD")


def git(cwd, *args):
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    try:
        p = subprocess.run(["git", "-c", "core.quotepath=false", "-C", cwd, *args], capture_output=True, timeout=15,
                           stdin=subprocess.DEVNULL, creationflags=flags)
    except (OSError, subprocess.SubprocessError) as exc:  # git missing, timeout
        return 1, "", str(exc)
    return p.returncode, p.stdout.decode("utf-8", "replace"), p.stderr.decode("utf-8", "replace")


def first_line(text):
    return (text or "").strip().split("\n", 1)[0].strip()


def slug(task):
    words = (task or "").strip().split("\n", 1)[0].split()[:6]
    return re.sub(r"[^a-z0-9]+", "-", " ".join(words).lower()).strip("-")[:40].strip("-") or "task"


def current_branch(cwd):
    code, out, _ = git(cwd, "rev-parse", "--abbrev-ref", "HEAD")
    return out.strip() if code == 0 else None


def dirty_paths(cwd):
    """Changed and untracked files (rename targets, not sources), from `git status -z`; None on error."""
    code, out, _ = git(cwd, "status", "--porcelain=v1", "-z", "-uall")
    if code != 0:
        return None
    fields, paths, i = out.split("\0"), [], 0
    while i < len(fields):
        entry = fields[i]
        if len(entry) > 3:
            paths.append(entry[3:])
        i += 2 if set(entry[:2]) & {"R", "C"} else 1  # with -z a rename is "XY target\0source\0"
    return paths


def prepare_branch(project_path, run_id, task):
    """Create cco/<slug>-<id6> from HEAD and switch to it; uncommitted changes carry over."""
    code, out, _ = git(project_path, "rev-parse", "--is-inside-work-tree")
    if code != 0 or out.strip() != "true":
        return {"enabled": False, "reason": "not a git repository"}
    if git(project_path, "rev-parse", "--verify", "-q", "HEAD")[0] != 0:
        return {"enabled": False, "reason": "the repository has no commits yet"}
    code, out, err = git(project_path, "rev-parse", *[a for name in IN_PROGRESS for a in ("--git-path", name)])
    if code != 0:
        return {"enabled": False, "reason": first_line(err) or "git rev-parse failed"}
    if any(os.path.exists(os.path.join(project_path, p)) for p in out.splitlines() if p.strip()):  # relative to cwd
        return {"enabled": False, "reason": "a merge or rebase is in progress"}
    dirty = dirty_paths(project_path)
    if dirty is None:  # an empty list would tell the planner nothing was dirty
        return {"enabled": False, "reason": "git status failed"}
    from_branch = current_branch(project_path) or "HEAD"
    base = git(project_path, "rev-parse", "--short", "HEAD")[1].strip()
    name = branch = f"cco/{slug(task)}-{run_id[:6]}"
    n = 2
    while git(project_path, "rev-parse", "--verify", "-q", f"refs/heads/{branch}")[0] == 0:
        branch, n = f"{name}-{n}", n + 1
    code, _, err = git(project_path, "switch", "-c", branch)
    if code != 0 and current_branch(project_path) != branch:  # a timed-out switch may still have happened
        return {"enabled": False, "reason": first_line(err) or "git switch failed"}
    return {"enabled": True, "branch": branch, "base": base, "from_branch": from_branch, "dirty_at_start": dirty}


def ensure_branch(project_path, git_info):
    """Put the project back on the run's branch before a relaunch; refuse (ValueError) rather than lose work."""
    if not (git_info or {}).get("enabled"):
        return
    branch = git_info["branch"]
    code, out, err = git(project_path, "rev-parse", "--abbrev-ref", "HEAD")
    if code != 0:
        raise ValueError(f"Couldn't read the project's git branch: {first_line(err)}")
    current = out.strip()
    if current == branch:
        return
    if git(project_path, "rev-parse", "--verify", "-q", f"refs/heads/{branch}")[0] != 0:
        raise ValueError(f"This run's branch {branch} no longer exists; start a new task instead.")
    code, out, err = git(project_path, "status", "--porcelain=v1")
    if code != 0:
        raise ValueError(f"Couldn't read the project's git status: {first_line(err)}")
    if out.strip():
        raise ValueError(f"The project is on branch {current}, not this run's branch {branch}. Commit or stash your "
                         "changes there, or switch back, then try again.")
    code, _, err = git(project_path, "switch", branch)
    if code != 0:
        raise ValueError(f"Couldn't switch the project back to this run's branch {branch}: {first_line(err)}")


def switch_back(project_path, git_info):
    """The run never started: return from its new branch to where it began (same commit). Returns git's error or ""."""
    if current_branch(project_path) != git_info["branch"]:
        return "the project is no longer on the run's branch"
    detached = git_info["from_branch"] == "HEAD"
    code, _, err = git(project_path, "switch", *(("--detach", git_info["base"]) if detached else (git_info["from_branch"],)))
    return "" if code == 0 else first_line(err) or "git switch failed"


def branch_commits(project_path, git_info):
    """Commits on the run's branch since its base, newest first."""
    if not (git_info or {}).get("enabled"):
        return []
    code, out, _ = git(project_path, "log", "--max-count=50", "--format=%h%x09%s",
                       f"{git_info['base']}..{git_info['branch']}", "--")
    if code != 0:
        return []
    return [dict(zip(("sha", "subject"), line.split("\t", 1))) for line in out.splitlines() if "\t" in line]
