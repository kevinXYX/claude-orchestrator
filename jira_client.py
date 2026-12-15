"""Minimal Jira Cloud REST v3 client for the ticket watcher. Stdlib only (urllib).

Auth is Basic base64(email:token). The token is held only to build the Authorization header: it is
never logged, never in an exception, a reason string or a repr, and server/network text is scrubbed
of it before it reaches an error. Redirects are refused, so the header can't be replayed to another host.
"""
import base64
import http.client
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

TOKEN_ENV = "CCO_JIRA_TOKEN"
TOKEN_FILES = ("jira_token", "jira_token.txt")
USER_AGENT = "claude-orchestrator"
DEFAULT_RETRY_AFTER = 60
REASON_MAX = 200
PARAGRAPH_MAX = 2000
SUMMARY_MAX = 255
LABEL_MAX = 255
PAGE_SIZE = 50
ISSUE_FIELDS = ("summary", "description", "status", "labels", "reporter", "created", "updated")

_SITE_RE = re.compile(r"https://([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)\.atlassian\.net/?", re.ASCII | re.IGNORECASE)
_API_BASE_RE = re.compile(r"(?i:https://api\.atlassian\.com)/ex/jira/([A-Za-z0-9-]{8,64})/?", re.ASCII)
_KEY_RE = re.compile(r"[A-Z][A-Z0-9_]{0,19}-\d{1,9}", re.ASCII)
_PROJECT_RE = re.compile(r"[A-Z][A-Z0-9_]{0,19}", re.ASCII)
# A credential we don't know (the client's own are replaced exactly): "Basic" plus a base64-looking blob
# with a digit, '+', '/' or '=' in it, so prose like "Basic authentication is disabled" survives.
_BASIC_RE = re.compile(r"basic\s+(?=[A-Za-z0-9+/]*[0-9+/=])[A-Za-z0-9+/=]{12,}", re.IGNORECASE)
MAX_RETRY_AFTER = 3600

# Node types that start and end on their own line in the plain-text rendering.
_ADF_BLOCKS = frozenset({"paragraph", "heading", "listItem", "codeBlock", "blockquote", "panel",
                         "taskItem", "decisionItem", "tableRow"})
_ADF_MAX_DEPTH = 40


class JiraError(Exception):
    """A failed Jira call. .status is the HTTP status (None for network/local errors); .reason is short
    text that never holds the token or the Authorization header."""

    def __init__(self, status, reason):
        super().__init__(status, reason)
        self.status = status
        self.reason = reason

    def __str__(self):
        return str(self.reason)


class RateLimited(JiraError):
    """HTTP 429. .retry_after is the Retry-After header in whole seconds (60 when missing or bad)."""

    def __init__(self, retry_after=DEFAULT_RETRY_AFTER, reason=None):
        self.retry_after = retry_after
        super().__init__(429, reason or f"HTTP 429: retry after {retry_after}s")


def issue_fields():
    return list(ISSUE_FIELDS)


def _first_line(path):
    """First line of a text file, stripped ("" when missing, unreadable or empty). Accepts a UTF-8 BOM
    (Notepad) and UTF-16; only the first line counts, so trailing blank lines don't matter."""
    try:
        with open(path, "rb") as f:
            raw = f.read(8192)
        if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
            text = raw.decode("utf-16", errors="replace")
        else:
            text = raw.decode("utf-8-sig", errors="replace")
        lines = text.splitlines()
        return lines[0].strip() if lines else ""
    except Exception:
        return ""


def read_token(orch_dir):
    """(token, source): env CCO_JIRA_TOKEN -> "env"; else the first line of <orch_dir>/jira_token, then of
    <orch_dir>/jira_token.txt (Notepad adds .txt) -> "file"; else (None, None). An unreadable or empty file
    counts as missing."""
    env = (os.environ.get(TOKEN_ENV) or "").strip()
    if env:
        return env, "env"
    try:
        base = Path(orch_dir)
    except Exception:
        return None, None
    for name in TOKEN_FILES:
        token = _first_line(base / name)
        if token:
            return token, "file"
    return None, None


def normalize_site(url):
    """'https://<name>.atlassian.net' (one optional trailing '/') -> without the slash; anything else
    (http, other hosts, paths, query, user-info, port, spaces) -> None."""
    if not isinstance(url, str):
        return None
    m = _SITE_RE.fullmatch(url)
    return f"https://{m.group(1).lower()}.atlassian.net" if m else None


def normalize_api_base(url):
    """'https://api.atlassian.com/ex/jira/<cloudId>' (scoped tokens) -> without a trailing slash, else None."""
    if not isinstance(url, str):
        return None
    m = _API_BASE_RE.fullmatch(url)
    return f"https://api.atlassian.com/ex/jira/{m.group(1)}" if m else None


def adf_text(node):
    """Plain text of an Atlassian Document Format value. None -> "", str -> itself."""
    if node is None:
        return ""
    if isinstance(node, str):
        return node
    parts = []
    _adf_walk(node, parts, 0)
    return re.sub(r"\n{3,}", "\n\n", "".join(parts)).strip()


def _adf_newline(parts):
    if parts and not parts[-1].endswith("\n"):
        parts.append("\n")


def _adf_walk(node, parts, depth):
    if depth > _ADF_MAX_DEPTH:
        return
    if isinstance(node, list):
        for child in node:
            _adf_walk(child, parts, depth + 1)
        return
    if not isinstance(node, dict):
        return
    kind = node.get("type")
    if kind == "text":
        text = node.get("text")
        if isinstance(text, str) and text:
            parts.append(text)
        return
    if kind == "hardBreak":
        parts.append("\n")
        return
    content = node.get("content")
    if not isinstance(content, list):
        # Leaf nodes (mention, emoji, inline card, status) carry their words in attrs.
        attrs = node.get("attrs") if isinstance(node.get("attrs"), dict) else {}
        for k in ("text", "url", "shortName"):
            if isinstance(attrs.get(k), str) and attrs[k]:
                parts.append(attrs[k])
                break
        return
    block = kind in _ADF_BLOCKS
    if block:
        _adf_newline(parts)
    for child in content:
        _adf_walk(child, parts, depth + 1)
    if block:
        _adf_newline(parts)


def _adf_doc(paragraphs):
    """An ADF document with one plain-text paragraph per non-empty entry, each clipped to 2000 chars."""
    content = [{"type": "paragraph", "content": [{"type": "text", "text": str(p)[:PARAGRAPH_MAX]}]}
               for p in paragraphs if p]
    return {"type": "doc", "version": 1, "content": content}


def _clip(text, n=REASON_MAX):
    text = str(text)
    return text if len(text) <= n else text[:n]


def _header(headers, name):
    if headers is None:
        return None
    try:
        value = headers.get(name)
        if value is None:
            for k, v in headers.items():
                if str(k).lower() == name.lower():
                    return v
        return value
    except Exception:
        return None


def _retry_after(headers):
    try:
        n = int(str(_header(headers, "Retry-After")).strip())
    except (TypeError, ValueError):
        return DEFAULT_RETRY_AFTER
    return min(max(n, 0), MAX_RETRY_AFTER)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow a redirect: urllib would replay the Authorization header to the new location."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class JiraClient:
    def __init__(self, site, email, token, api_base=None, opener=None, timeout=20):
        clean_site = normalize_site(site)
        if clean_site is None:
            raise ValueError("invalid Jira site URL")
        clean_base = None
        if api_base:
            clean_base = normalize_api_base(api_base)
            if clean_base is None:
                raise ValueError("invalid Jira api_base URL")
        if not email or not token:
            raise ValueError("Jira email and token are required")
        self.site = clean_site
        self.api_base = clean_base
        self.base = clean_base or clean_site
        self.email = str(email)
        self.timeout = timeout
        self._cred = base64.b64encode(f"{email}:{token}".encode("utf-8")).decode("ascii")
        self._secrets = (str(token), self._cred)
        self._opener = opener or urllib.request.build_opener(_NoRedirect).open
        self._use_search_fallback = False

    def __repr__(self):
        return f"JiraClient(site={self.site!r})"

    # -- transport -----------------------------------------------------------------------------
    def _scrub(self, text):
        text = str(text)
        for secret in self._secrets:
            if secret:
                # take a leading "Basic " along, so the header is redacted whole
                text = re.sub(r"(?i:basic\s+)?" + re.escape(secret), "[redacted]", text)
        return _BASIC_RE.sub("[redacted]", text)

    def _network_error(self, exc):
        why = getattr(exc, "reason", None) or str(exc) or exc.__class__.__name__
        return JiraError(None, "network: " + _clip(self._scrub(why)))

    def _send(self, req):
        """(status, headers, raw bytes) for any HTTP answer; JiraError(None, ...) for network failures."""
        # Errors are raised after the except blocks so they carry no __context__ (the original exception
        # text can hold the token or the Authorization header).
        failure = None
        result = None
        try:
            resp = self._opener(req, timeout=self.timeout)
        except urllib.error.HTTPError as e:
            try:
                raw = e.read()
            except Exception:
                raw = b""
            try:
                e.close()
            except Exception:
                pass
            result = (e.code, e.headers, raw)
        except (OSError, http.client.HTTPException) as e:
            failure = self._network_error(e)
        else:
            try:
                status = getattr(resp, "status", None)
                if not isinstance(status, int):
                    status = resp.getcode()
                result = (status, getattr(resp, "headers", None), resp.read())
            except (OSError, http.client.HTTPException) as e:
                failure = self._network_error(e)
            finally:
                close = getattr(resp, "close", None)
                if callable(close):
                    try:
                        close()
                    except Exception:
                        pass
        if failure is not None:
            raise failure
        return result

    def _http_error(self, status, headers, raw):
        if status == 429:
            return RateLimited(_retry_after(headers))
        reason = None
        try:
            body = json.loads(raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else str(raw))
            if isinstance(body, dict):
                msgs = body.get("errorMessages")
                if isinstance(msgs, list):
                    reason = next((m for m in msgs if isinstance(m, str) and m.strip()), None)
                if reason is None and isinstance(body.get("errors"), dict):
                    reason = next((v for v in body["errors"].values() if isinstance(v, str) and v.strip()), None)
        except ValueError:
            pass
        return JiraError(status, _clip(self._scrub(reason)) if reason else f"HTTP {status}")

    def _request(self, method, path, body=None):
        headers = {"Authorization": "Basic " + self._cred, "Accept": "application/json",
                   "User-Agent": USER_AGENT}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        status, resp_headers, raw = self._send(req)
        if status < 200 or status >= 300:
            raise self._http_error(status, resp_headers, raw)
        if status == 204 or not raw:
            return None
        try:
            parsed = json.loads(raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else str(raw))
        except ValueError:
            parsed = None
        if not isinstance(parsed, dict):
            raise JiraError(status, "bad JSON")
        return parsed

    @staticmethod
    def _check_key(key):
        if not isinstance(key, str) or not _KEY_RE.fullmatch(key):
            raise ValueError("invalid Jira issue key")

    # -- calls ---------------------------------------------------------------------------------
    def myself(self):
        data = self._request("GET", "/rest/api/3/myself") or {}
        account_id = data.get("accountId")
        if not isinstance(account_id, str) or not account_id:
            raise JiraError(None, "unexpected answer from /myself")
        return {"accountId": account_id, "displayName": str(data.get("displayName") or "")}

    def search(self, jql, fields, max_total=50):
        """Issues matching jql, at most max_total. Uses POST /search/jql; on 404/410 falls back to
        POST /search (and keeps using it on this client)."""
        if max_total <= 0:
            return []
        fields = list(fields)
        if not self._use_search_fallback:
            try:
                return self._search_jql(jql, fields, max_total)
            except JiraError as e:
                if e.status not in (404, 410):
                    raise
        issues = self._search_legacy(jql, fields, max_total)
        self._use_search_fallback = True
        return issues

    def _search_jql(self, jql, fields, max_total):
        issues = []
        token = None
        while len(issues) < max_total:
            body = {"jql": jql, "fields": fields, "maxResults": min(PAGE_SIZE, max_total - len(issues))}
            if token:
                body["nextPageToken"] = token
            data = self._request("POST", "/rest/api/3/search/jql", body) or {}
            page = data.get("issues")
            page = page if isinstance(page, list) else []
            issues.extend(page)
            previous, token = token, data.get("nextPageToken")
            if not page or data.get("isLast") or not token or token == previous:
                break
        return issues[:max_total]

    def _search_legacy(self, jql, fields, max_total):
        issues = []
        start = 0
        while len(issues) < max_total:
            size = min(PAGE_SIZE, max_total - len(issues))
            body = {"jql": jql, "fields": fields, "maxResults": size, "startAt": start}
            data = self._request("POST", "/rest/api/3/search", body) or {}
            page = data.get("issues")
            page = page if isinstance(page, list) else []
            issues.extend(page)
            start += len(page)
            total = data.get("total")
            if not page or (isinstance(total, int) and start >= total) or (total is None and len(page) < size):
                break
        return issues[:max_total]

    def transitions(self, key):
        self._check_key(key)
        data = self._request("GET", f"/rest/api/3/issue/{key}/transitions") or {}
        out = []
        for t in data.get("transitions") or []:
            if not isinstance(t, dict):
                continue
            to = t.get("to") if isinstance(t.get("to"), dict) else {}
            out.append({"id": str(t.get("id", "")), "name": str(t.get("name", "")),
                        "to": {"id": str(to.get("id", "")), "name": str(to.get("name", ""))}})
        return out

    def transition_to(self, key, target):
        """Move the issue to the status called target (case-insensitive; the transition's destination name
        first, then the transition's own name). Returns the destination status name."""
        self._check_key(key)
        want = str(target).strip().casefold()
        found = None
        if want:
            moves = self.transitions(key)
            found = (next((t for t in moves if t["to"]["name"].casefold() == want), None)
                     or next((t for t in moves if t["name"].casefold() == want), None))
        if found is None:
            raise JiraError(None, _clip(f"no transition to '{target}' for {key}"))
        self._request("POST", f"/rest/api/3/issue/{key}/transitions", {"transition": {"id": found["id"]}})
        return found["to"]["name"] or found["name"]

    def comment(self, key, paragraphs):
        """Add a plain-text comment (one ADF paragraph per entry, each clipped to 2000 chars). Returns the
        new comment id, or None when Jira's answer has none."""
        self._check_key(key)
        doc = _adf_doc(paragraphs)
        if not doc["content"]:
            raise ValueError("comment has no text")
        data = self._request("POST", f"/rest/api/3/issue/{key}/comment", {"body": doc}) or {}
        cid = data.get("id")
        return str(cid) if cid not in (None, "") else None

    def create_issue(self, project_key, summary, paragraphs, labels, issue_type="Task"):
        """Create an issue; returns {"key", "url"}. summary is made one line and clipped to 255 chars; paragraphs become
        the ADF description (as in comment(); none -> no description); labels must hold no spaces (repeats dropped).
        Bad input is a ValueError before any request; an answer without a valid key is a JiraError."""
        if not isinstance(project_key, str) or not _PROJECT_RE.fullmatch(project_key):
            raise ValueError("invalid Jira project key")
        summary = " ".join(str(summary or "").split())[:SUMMARY_MAX]
        if not summary:
            raise ValueError("the ticket has no summary")
        issue_type = str(issue_type or "").strip()
        if not issue_type:
            raise ValueError("the ticket has no issue type")
        if not isinstance(labels, (list, tuple)):
            raise ValueError("labels must be a list")
        clean = []
        for label in labels:
            if not isinstance(label, str) or not label or len(label) > LABEL_MAX or re.search(r"\s", label):
                raise ValueError("a Jira label must be 1-255 characters with no spaces")
            if label not in clean:
                clean.append(label)
        fields = {"project": {"key": project_key}, "issuetype": {"name": issue_type}, "summary": summary}
        doc = _adf_doc(paragraphs)
        if doc["content"]:
            fields["description"] = doc
        fields["labels"] = clean
        data = self._request("POST", "/rest/api/3/issue", {"fields": fields}) or {}
        key = data.get("key")
        if not isinstance(key, str) or not _KEY_RE.fullmatch(key):
            raise JiraError(None, "Jira created no ticket key")
        return {"key": key, "url": self.browse_url(key)}

    def browse_url(self, key):
        return self.site + "/browse/" + urllib.parse.quote(str(key), safe="")
