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
    return out.strip() if code == 0 and out.strip() != "HEAD" else None  # a detached HEAD has no branch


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


# --- agent copy: a detached worktree of the target repo, so a ticket run never touches the user's own checkout ---

def _git_slow(cwd, *args, timeout=120):
    """git() with a longer timeout, for checkouts that can write many files."""
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    try:
        p = subprocess.run(["git", "-c", "core.quotepath=false", "-C", cwd, *args], capture_output=True, timeout=timeout,
                           stdin=subprocess.DEVNULL, creationflags=flags)
    except (OSError, subprocess.SubprocessError) as exc:  # git missing, timeout
        return 1, "", str(exc)
    return p.returncode, p.stdout.decode("utf-8", "replace"), p.stderr.decode("utf-8", "replace")


def _bad_arg(value):
    """True for anything that can't be a folder or ref name: not a str, blank, or holding a NUL (subprocess would raise)."""
    return not isinstance(value, str) or not value.strip() or "\0" in value


def _error_line(err):
    """The line that says what failed: the last fatal:/error: line, else the last line (git adds progress lines first)."""
    if "missing but already registered worktree" in (err or "").lower():  # the folder was deleted by hand
        return "agent copy folder was deleted; run 'git worktree prune' in the target repo"
    lines = [line.strip() for line in (err or "").splitlines() if line.strip()]
    for line in reversed(lines):
        if line.startswith(("fatal:", "error:")):
            return line.split(":", 1)[1].strip()
    return lines[-1] if lines else ""


def _status(cwd):
    """(number of changed or untracked files, "") from `git status --porcelain`; (None, reason) when git fails."""
    if _bad_arg(cwd):
        return None, "invalid folder"
    code, out, err = _git_slow(cwd, "status", "--porcelain", timeout=60)  # a cold status on a big repo is slow
    if code != 0:
        return None, _error_line(err) or "git status failed"
    return sum(1 for line in out.splitlines() if line.strip()), ""


def is_clean(repo):
    """(True, "") when nothing is modified or untracked; else (False, "N changed files") or (False, git's reason)."""
    count, reason = _status(repo)
    if count is None:
        return False, reason
    return (True, "") if count == 0 else (False, f"{count} changed files")


def _resolve_base(cwd, base):
    """(commit sha, "") for a branch, tag or sha; (None, reason) when it is invalid or missing."""
    if _bad_arg(cwd) or _bad_arg(base):
        return None, "invalid base branch" if _bad_arg(base) else "invalid folder"
    base = base.strip()
    if base.startswith("-") or any(ord(c) < 32 for c in base):
        return None, "invalid base branch"
    code, out, err = git(cwd, "rev-parse", "--verify", "-q", f"{base}^{{commit}}")
    if code != 0 or not out.strip():
        return None, _error_line(err) or f"base branch '{base}' not found in the target repo"
    return out.strip(), ""


def _git_dirs(path):
    """(git dir, common dir, top level) of the work tree at `path`, resolved for comparing; None if it isn't one."""
    if _bad_arg(path):
        return None
    code, out, _ = git(path, "rev-parse", "--git-dir", "--git-common-dir", "--show-toplevel")
    lines = out.splitlines()
    if code != 0 or len(lines) != 3:
        return None
    # git prints these relative to `path` or absolute, with / separators on Windows
    return tuple(os.path.normcase(os.path.realpath(line if os.path.isabs(line) else os.path.join(path, line)))
                 for line in lines)


def _is_worktree_of(repo, path):
    """True when `path` is the root folder of a linked worktree of the repository at `repo`.

    Not the repo's own checkout (there the git dir is the common dir), and not a subfolder of a work tree.
    """
    mine, theirs = _git_dirs(repo), _git_dirs(path)
    if not mine or not theirs:
        return False
    git_dir, common, top = theirs
    return common == mine[1] and git_dir != common and top == os.path.normcase(os.path.realpath(path))


def ensure_worktree(repo, path, base):
    """Create (detached, at `base`) or reuse the agent copy of `repo` at `path`. Never raises; never deletes anything."""
    if _bad_arg(repo) or _bad_arg(path) or _bad_arg(base):
        return {"ok": False, "created": False, "path": path if isinstance(path, str) else "",
                "error": "invalid target repo, agent copy folder or base branch"}
    path = os.path.abspath(path)
    result = {"ok": False, "created": False, "path": path, "error": ""}
    if os.path.exists(path):
        if _is_worktree_of(repo, path):
            result["ok"] = True
        else:
            result["error"] = "folder exists and is not a worktree of the target repo"
        return result
    sha, reason = _resolve_base(repo, base)
    if sha is None:
        result["error"] = reason
        return result
    code, _, err = _git_slow(repo, "worktree", "add", "--detach", path, sha)
    if code != 0:
        result["error"] = _error_line(err) or "git worktree add failed"
        return result
    result["ok"] = result["created"] = True
    return result


def reset_to_base(path, base):
    """Detach the agent copy at `base` for the next ticket; refuses when it has uncommitted changes.

    Only `git switch --detach`: the commits and branches of earlier runs stay where they are.
    """
    result = {"ok": False, "error": "", "head": ""}
    if _bad_arg(path) or _bad_arg(base):
        result["error"] = "invalid agent copy folder or base branch"
        return result
    count, reason = _status(path)
    if count is None:
        result["error"] = f"agent copy is not usable: {reason}"
        return result
    if count:
        result["error"] = f"agent copy has uncommitted changes: {count} changed files"
        return result
    sha, reason = _resolve_base(path, base)
    if sha is None:
        result["error"] = reason
        return result
    code, _, err = _git_slow(path, "switch", "--detach", sha)
    if code != 0:
        result["error"] = _error_line(err) or "git switch failed"
        return result
    result["ok"] = True
    result["head"] = git(path, "rev-parse", "--short", "HEAD")[1].strip()
    return result
