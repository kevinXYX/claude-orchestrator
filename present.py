"""Presentation mode: the dashboard's server-side masking of client projects.

When presentation mode is on, ui_server passes each allowed API payload through a Presenter built from
<orchestrator home>/showcase.json, the same config `cco.py showcase` uses. Only configured projects are listed, under
their alias and an opaque id. Client projects (show_titles false) lose every title, goal, log line, prompt and file name.
scrub() is the final net: any string that hits the showcase deny list becomes "(hidden)". Stdlib only.
"""
import os
import re

import showcase

HIDDEN = "(hidden)"
CONFIG_NAME = "showcase.json"
ERROR_PREFIX = ("Presentation mode needs a valid showcase.json in ~/.claude/orchestrator "
                "(see docs/showcase.example.json): ")
TASK_NAME = re.compile(r"task-([1-9][0-9]{0,5})")  # the plan names a masked project shows, task-1 = newest
SESSION_KEYS = ("last_active", "active", "idle_min", "cache_warm", "ctx", "subagents", "subagents_running", "cost_7d",
                "paused")  # counts and timestamps only: no id, title, prompt or path
RUN_KEYS = ("id", "status", "created", "started", "finished")
QUEUE_KEYS = ("id", "status")
BOARD_KEYS = ("title", "progress", "columns")  # the board.build_board shape; anything else is dropped for client boards
PROGRESS_KEYS = ("done", "total")
COLUMN_KEYS = ("key", "label", "cards")
CARD_KEYS = ("id", "title", "risk", "agent", "status", "raw_status", "holder", "decisions", "latest")
DECISION_KEYS = ("time", "who", "verdict", "text")
NUMBER_KEYS = frozenset(("total", "agent", "model", "days", "agents", "reviews", "fix_rate", "main", "subagent", "workflow",
                         "planner", "general-purpose", "Explore", "Plan") + showcase.ROLES + showcase.VERDICTS
                        + showcase.STATUSES)  # the usage/quality field, agent and outcome names a client project keeps
MODEL_KEY = re.compile(r"(?:opus|sonnet|haiku)(?:-[0-9.]+)?")  # cco.family names
_DROP = object()


class PresentError(Exception):
    """Presentation mode cannot start; the message is safe to show (it never echoes configured names or paths)."""


def slug(text):
    """Lowercase, every run of non-alphanumerics -> "-", trimmed."""
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def _safe_reason(reason, path, home):
    """The config error without the file's full path (the browser shows it; the path names the user)."""
    for variant in sorted({path, os.path.abspath(path), path.replace("\\", "\\\\"),
                           os.path.abspath(path).replace("\\", "\\\\")}, key=len, reverse=True):
        reason = reason.replace(variant, CONFIG_NAME)
    if showcase.leak_check(reason, showcase.build_deny_list({"projects": [], "never_show": []}, home)):
        return f"{CONFIG_NAME} could not be read"
    return reason


def _list(value):
    return value if isinstance(value, list) else []


def _pick(item, keys):
    return {k: item[k] for k in keys if k in item} if isinstance(item, dict) else {}


def _masked_plan(plan, n):
    plan = plan if isinstance(plan, dict) else {}
    steps = [{"id": s.get("id"), "status": s.get("status"), "risk": s.get("risk")}
             for s in _list(plan.get("steps")) if isinstance(s, dict)]
    return {"name": f"task-{n}", "title": "", "goal": "", "steps": steps, "log": []}


def _numbers(value):
    """Numbers, bools and None, in dicts/lists under the listed field names only; strings and other keys -> _DROP."""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if isinstance(k, str) and (k in NUMBER_KEYS or MODEL_KEY.fullmatch(k)):
                v = _numbers(v)
                if v is not _DROP:
                    out[k] = v
        return out
    if isinstance(value, list):
        return [v for v in map(_numbers, value) if v is not _DROP]
    return _DROP


def _blank_board(board):
    """A board with hide_text applied: no plan title, card titles or decision texts, and only the build_board keys."""
    if not isinstance(board, dict):
        return {}
    columns = []
    for col in _list(board.get("columns")):
        if not isinstance(col, dict):
            continue
        cards = [dict(_pick(card, CARD_KEYS), title="",
                      decisions=[dict(_pick(d, DECISION_KEYS), text="") for d in _list(card.get("decisions"))
                                 if isinstance(d, dict)])
                 for card in _list(col.get("cards")) if isinstance(card, dict)]
        columns.append(dict(_pick(col, COLUMN_KEYS), cards=cards))
    out = dict(_pick(board, BOARD_KEYS), title="", columns=columns)
    if "progress" in out:
        out["progress"] = _pick(out["progress"], PROGRESS_KEYS)
    return out


class Presenter:
    """The project mapping and deny list of one showcase.json. Labels are dashboard project labels (plan folder names)."""

    def __init__(self, cfg, home):
        self.cfg = cfg
        self.deny = showcase.build_deny_list(cfg, home)
        self._by_label, self._by_id, order = {}, {}, 0
        for pi, proj in enumerate(cfg["projects"], 1):
            base = slug(proj["alias"])
            if not base or showcase.leak_check(proj["alias"], self.deny) or self._spells(base):
                base = f"project-{pi}"  # an id must never spell a denied name, not even with "-" between the words
            for li, folder in enumerate(proj["plans"], 1):
                n, ident = li, base if li == 1 else f"{base}-{li}"
                # taken by an alias with the same slug, or the suffix completes a denied name; the bound keeps a
                # deny entry that matches every "project-<n>" from looping (scrub still hides such an id)
                while ident in self._by_id or (self._spells(ident) and n < li + 50):
                    n += 1
                    ident = f"{base}-{n}"
                entry = {"id": ident, "alias": proj["alias"], "show_titles": proj["show_titles"], "label": folder,
                         "order": order}
                order += 1
                self._by_id[ident] = entry
                self._by_label[folder.lower()] = entry

    @classmethod
    def load(cls, orch_dir, home):
        """The Presenter for <orch_dir>/showcase.json; PresentError when it is missing or invalid."""
        path = os.path.join(orch_dir, CONFIG_NAME)
        try:
            cfg = showcase.load_config(path)
        except showcase.ConfigError as exc:
            raise PresentError(ERROR_PREFIX + _safe_reason(str(exc), path, home)) from None
        return cls(cfg, home)

    # ------------------------------------------------------------ mapping

    def _entry(self, label):
        return self._by_label.get(label.lower()) if isinstance(label, str) else None

    def _require(self, label):
        entry = self._entry(label)
        if entry is None:
            raise KeyError("project")  # ui_server echoes the message in its 404: never the label
        return entry

    def resolve(self, ident):
        """The dashboard label behind an opaque id, else None. Real labels are not ids."""
        entry = self._by_id.get(ident) if isinstance(ident, str) else None
        return entry["label"] if entry else None

    def public(self, label):
        """{id, alias, show_titles} of a configured label (case-insensitive), else None."""
        entry = self._entry(label)
        return {"id": entry["id"], "alias": entry["alias"], "show_titles": entry["show_titles"]} if entry else None

    def _spells(self, text):
        """True when `text` hits the deny list as is, or with "-", "_" and "." read as spaces (big-corp spells Big Corp)."""
        if not isinstance(text, str):
            return False
        return bool(showcase.leak_check(text, self.deny) or showcase.leak_check(re.sub(r"[-_.]+", " ", text), self.deny))

    def _names(self, entry):
        # "name" carries the id too: the page routes on it
        return {"name": entry["id"], "id": entry["id"], "label": entry["alias"], "masked": not entry["show_titles"]}

    # ------------------------------------------------------------ payloads

    def scrub(self, obj):
        """Deep copy of a JSON-like value: deny-list hits in strings -> "(hidden)", dict entries with a hit in the key dropped.

        A hit is _spells(): the text as is, or with "-", "_" and "." read as spaces.
        """
        if isinstance(obj, str):
            return HIDDEN if self._spells(obj) else obj
        if isinstance(obj, dict):
            return {k: self.scrub(v) for k, v in obj.items() if not self._spells(k if isinstance(k, str) else str(k))}
        if isinstance(obj, (list, tuple)):
            items = [self.scrub(v) for v in obj]
            return items if isinstance(obj, list) else tuple(items)
        return obj

    def projects(self, payload):
        """The /api/projects payload with only configured projects, in config order, by id and alias; one row per id."""
        rows, seen = [], set()
        for row in _list(payload.get("projects")):
            entry = self._entry(row.get("label")) if isinstance(row, dict) else None
            if entry is None or entry["id"] in seen:
                continue
            seen.add(entry["id"])
            rows.append((entry["order"], {**{k: v for k, v in row.items() if k != "path"}, **self._names(entry)}))
        out = dict(payload, projects=[row for _, row in sorted(rows, key=lambda r: r[0])])
        return self.scrub(out)

    def detail(self, payload, label):
        """The /api/project payload of `label`. Client projects keep step ids, statuses, risks and the usage numbers only."""
        entry = self._require(label)
        out = self._names(entry)
        if entry["show_titles"]:
            out.update((k, v) for k, v in payload.items() if k not in out and k != "path")
            out["plans"] = []
            for n, p in enumerate(_list(payload.get("plans")), 1):  # n counts every plan, as plan_file's files do
                if not isinstance(p, dict):
                    continue
                plan = {k: v for k, v in p.items() if k not in ("text", "file")}
                if self._spells(plan.get("name")):
                    plan["name"] = f"task-{n}"  # scrub would make it "(hidden)" and unselectable; plan_file maps it back
                if self._spells(plan.get("title")):
                    plan["title"] = HIDDEN
                out["plans"].append(plan)
            out["sessions"] = [_pick(s, SESSION_KEYS) for s in _list(payload.get("sessions"))]
            out["runs"] = [_pick(r, RUN_KEYS) for r in _list(payload.get("runs"))]
            out["queue"] = [_pick(q, QUEUE_KEYS) for q in _list(payload.get("queue"))]
            design = payload.get("design")
            out["design"] = {"artboards": design.get("artboards")} if isinstance(design, dict) else None
        else:
            out.update(plans=[_masked_plan(p, n) for n, p in enumerate(_list(payload.get("plans")), 1)],
                       sessions=[], runs=[], queue=[], design=None)
            for key in ("usage", "usage_ready", "quality"):
                value = _numbers(payload.get(key))
                out[key] = None if value is _DROP else value
        return self.scrub(out)

    def board(self, board, label):
        """A board.build_board result for `label`; client boards are blanked here too, whatever the caller passed."""
        entry = self._require(label)
        return self.scrub(board if entry["show_titles"] else _blank_board(board))

    def plan_file(self, label, name, files):
        """The plan file (an item of `files`, newest first) a plan name from detail() points at, else None.

        Client projects accept only "task-<n>". Own projects accept the real file name, or "task-<n>" for a file whose
        name detail() hid that way (and only that).
        """
        entry = self._entry(label)
        if entry is None or not isinstance(name, str) or not name:
            return None
        files = list(files)
        if entry["show_titles"]:
            for f in files:
                if (f == name or os.path.basename(f) == name) and not self._spells(os.path.basename(f)):
                    return f
        m = TASK_NAME.fullmatch(name)
        if not m or int(m.group(1)) > len(files):
            return None
        found = files[int(m.group(1)) - 1]
        if entry["show_titles"] and not self._spells(os.path.basename(found)):
            return None
        return found
