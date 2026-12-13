"""Per-project task queue: items added from the dashboard wait for ui_server.queue_tick to start them.

Not named `queue`: that's a stdlib module name.
"""
import base64
import os
import re
import shutil
import threading
import time
import uuid
from datetime import datetime, timezone

import cco

QUEUE_FILE = os.path.join(cco.ORCH, "queue.json")
QUEUE_DIR = os.path.join(cco.ORCH, "queue")
_lock = threading.Lock()


def _norm(path):
    return os.path.normcase(os.path.normpath(path or ""))


def _load():
    """Tolerate a reader landing mid os.replace with one retry; then raise, so writers never save over a queue they couldn't read."""
    try:
        return cco.read_json(QUEUE_FILE, [])
    except (PermissionError, ValueError):
        time.sleep(0.05)
        return cco.read_json(QUEUE_FILE, [])


def _save(data):
    os.makedirs(os.path.dirname(QUEUE_FILE), exist_ok=True)
    cco.write_json_atomic(QUEUE_FILE, data)


def items(project_path=None):
    try:
        data = _load()
    except (PermissionError, ValueError):  # read-only callers (page refresh, dispatcher) just see an empty queue
        data = []
    return data if project_path is None else [it for it in data if _norm(it["project_path"]) == _norm(project_path)]


def _write_images(item_id, decoded):
    if not decoded:
        return []
    d = os.path.join(QUEUE_DIR, item_id)
    os.makedirs(d, exist_ok=True)
    paths = []
    for i, (stem, ext, data) in enumerate(decoded, start=1):
        path = os.path.join(d, f"{i}-{stem}{ext}")
        with open(path, "wb") as f:
            f.write(data)
        paths.append(path)
    return paths


def add(body):
    import ui_server  # local: ui_server imports this module too, at module load time
    path, task = body.get("project_path") or "", (body.get("task") or "").strip()
    if not task or not os.path.isdir(path):
        raise ValueError("pick a project folder and describe the task")
    decoded = ui_server.decode_images(body.get("images"))
    item_id = uuid.uuid4().hex[:12]
    item = {"id": item_id, "project_path": os.path.abspath(path), "task": task, "mode": body.get("mode") or "plan",
            "permission_mode": body.get("permission_mode"), "planner_model": body.get("planner_model"),
            "planner_effort": body.get("planner_effort"),
            "commit_steps": body.get("commit_steps") if isinstance(body.get("commit_steps"), bool) else None,
            "attachments": _write_images(item_id, decoded), "created": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "status": "queued", "error": None}
    with _lock:
        data = _load()
        data.append(item)
        _save(data)
    return item


def remove(item_id):
    with _lock:
        data = _load()
        kept = [it for it in data if it["id"] != item_id]
        if len(kept) == len(data):
            raise KeyError(item_id)
        _save(kept)
    drop_files(item_id)


def drop_files(item_id):
    shutil.rmtree(os.path.join(QUEUE_DIR, item_id), ignore_errors=True)


def move(item_id, by):
    """Swap with the nearest item of the SAME project in that direction; a no-op at that project's ends."""
    if by not in (-1, 1):
        raise ValueError("by must be -1 or 1")
    with _lock:
        data = _load()
        idx = next((i for i, it in enumerate(data) if it["id"] == item_id), None)
        if idx is None:
            raise KeyError(item_id)
        proj = _norm(data[idx]["project_path"])
        rng = range(idx - 1, -1, -1) if by < 0 else range(idx + 1, len(data))
        target = next((j for j in rng if _norm(data[j]["project_path"]) == proj), None)
        if target is not None:
            data[idx], data[target] = data[target], data[idx]
        _save(data)


def take(item_id):
    """Pop an item for ui_server to start; put_back() restores it (as failed) if starting raises."""
    with _lock:
        data = _load()
        idx = next((i for i, it in enumerate(data) if it["id"] == item_id), None)
        if idx is None:
            raise KeyError(item_id)
        item = data.pop(idx)
        _save(data)
    return item, idx


def put_back(item, idx, error):
    item["status"], item["error"] = "failed", error
    with _lock:
        data = _load()
        data.insert(max(0, min(len(data), idx)), item)
        _save(data)


def images_for(item):
    """Attachments saved on disk, re-encoded the way decode_images expects, to relaunch a queued item."""
    out = []
    for p in item.get("attachments") or []:
        try:
            with open(p, "rb") as f:
                data = base64.b64encode(f.read()).decode()
        except OSError:
            continue
        out.append({"name": re.sub(r"^\d+-", "", os.path.basename(p)), "data": data})
    return out
