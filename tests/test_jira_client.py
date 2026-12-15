import base64
import email.message
import io
import json
import os
import socket
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
import urllib.response
from pathlib import Path
from unittest.mock import patch

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
import jira_client  # noqa: E402
from jira_client import JiraClient, JiraError, RateLimited  # noqa: E402

SITE = "https://acme.atlassian.net"
EMAIL = "me@example.com"
TOKEN = "s3cr3t-API-value-9f2c"


class FakeResponse:
    def __init__(self, body=None, status=200, headers=None):
        if body is None:
            raw = b""
        elif isinstance(body, (dict, list)):
            raw = json.dumps(body).encode("utf-8")
        elif isinstance(body, str):
            raw = body.encode("utf-8")
        else:
            raw = body
        self.status = status
        self.headers = headers or {}
        self._raw = raw
        self.closed = False

    def getcode(self):
        return self.status

    def read(self):
        return self._raw

    def close(self):
        self.closed = True


def http_error(code, body=None, headers=None, url=SITE + "/rest/api/3/x"):
    hdrs = email.message.Message()
    for k, v in (headers or {}).items():
        hdrs[k] = v
    if isinstance(body, (dict, list)):
        raw = json.dumps(body).encode("utf-8")
    elif isinstance(body, str):
        raw = body.encode("utf-8")
    else:
        raw = body or b""
    return urllib.error.HTTPError(url, code, "msg", hdrs, io.BytesIO(raw))


class FakeOpener:
    """Records every request; each call returns/raises the next scripted item."""

    def __init__(self, *script):
        self.script = list(script)
        self.calls = []

    def __call__(self, req, timeout=None):
        body = json.loads(req.data.decode("utf-8")) if req.data else None
        self.calls.append({"method": req.get_method(), "url": req.full_url, "body": body, "timeout": timeout,
                           "headers": {k.lower(): v for k, v in req.header_items()}})
        if not self.script:
            raise AssertionError("fake opener: no scripted answer left for " + req.full_url)
        item = self.script.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


def make(*script, **kw):
    opener = FakeOpener(*script)
    kw.setdefault("token", TOKEN)
    return JiraClient(kw.pop("site", SITE), kw.pop("email", EMAIL), kw.pop("token"), opener=opener, **kw), opener


def error_strings(exc):
    """Every string an error exposes: str, repr, args, reason and the exception chain."""
    out = []

    def add(v):
        if isinstance(v, str):
            out.append(v)
        elif isinstance(v, (list, tuple, set)):
            for x in v:
                add(x)
        elif isinstance(v, dict):
            for k, x in v.items():
                add(k)
                add(x)

    out += [str(exc), repr(exc)]
    add(exc.args)
    add(getattr(exc, "reason", None))
    for chained in (exc.__cause__, exc.__context__):
        if chained is not None:
            out += [str(chained), repr(chained)]
            add(chained.args)
    return out


class ReadTokenTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        patcher = patch.dict(os.environ, {}, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("CCO_JIRA_TOKEN", None)

    def test_env_wins(self):
        (self.dir / "jira_token").write_text("from-file\n", encoding="utf-8")
        os.environ["CCO_JIRA_TOKEN"] = "  tok \n"
        self.assertEqual(jira_client.read_token(self.dir), ("tok", "env"))

    def test_file_only(self):
        (self.dir / "jira_token").write_text("tok\n", encoding="utf-8")
        self.assertEqual(jira_client.read_token(self.dir), ("tok", "file"))

    def test_neither(self):
        self.assertEqual(jira_client.read_token(self.dir), (None, None))

    def test_blank_env_falls_through_to_file(self):
        os.environ["CCO_JIRA_TOKEN"] = "   "
        (self.dir / "jira_token").write_text("tok", encoding="utf-8")
        self.assertEqual(jira_client.read_token(self.dir), ("tok", "file"))

    def test_txt_name_is_accepted(self):
        (self.dir / "jira_token.txt").write_text("tok-txt\r\n", encoding="utf-8")
        self.assertEqual(jira_client.read_token(self.dir), ("tok-txt", "file"))

    def test_plain_name_wins_over_txt(self):
        (self.dir / "jira_token").write_text("plain\n", encoding="utf-8")
        (self.dir / "jira_token.txt").write_text("notepad\n", encoding="utf-8")
        self.assertEqual(jira_client.read_token(self.dir), ("plain", "file"))

    def test_empty_plain_file_falls_to_txt(self):
        (self.dir / "jira_token").write_text("\n", encoding="utf-8")
        (self.dir / "jira_token.txt").write_text("notepad\n", encoding="utf-8")
        self.assertEqual(jira_client.read_token(self.dir), ("notepad", "file"))

    def test_utf8_bom_is_stripped(self):
        (self.dir / "jira_token.txt").write_bytes(b"\xef\xbb\xbftok\r\n")
        self.assertEqual(jira_client.read_token(self.dir), ("tok", "file"))

    def test_utf16_file_is_read(self):
        (self.dir / "jira_token").write_bytes("tok\r\n".encode("utf-16"))
        self.assertEqual(jira_client.read_token(self.dir), ("tok", "file"))

    def test_only_first_line_counts_and_trailing_blank_lines_are_ignored(self):
        (self.dir / "jira_token").write_text("  tok  \n\n\n  \n", encoding="utf-8")
        self.assertEqual(jira_client.read_token(self.dir), ("tok", "file"))
        (self.dir / "jira_token").write_text("first\nsecond\n", encoding="utf-8")
        self.assertEqual(jira_client.read_token(self.dir), ("first", "file"))

    def test_empty_file_is_missing(self):
        (self.dir / "jira_token").write_text("", encoding="utf-8")
        self.assertEqual(jira_client.read_token(self.dir), (None, None))

    def test_unreadable_file_is_missing(self):
        (self.dir / "jira_token").mkdir()  # a folder where the file should be: open() fails
        self.assertEqual(jira_client.read_token(self.dir), (None, None))

    def test_missing_folder_is_missing(self):
        self.assertEqual(jira_client.read_token(self.dir / "nope"), (None, None))
        self.assertEqual(jira_client.read_token(None), (None, None))


class NormalizeTest(unittest.TestCase):
    def test_site(self):
        self.assertEqual(jira_client.normalize_site("https://acme.atlassian.net/"), SITE)
        self.assertEqual(jira_client.normalize_site(SITE), SITE)
        self.assertEqual(jira_client.normalize_site("HTTPS://Acme.Atlassian.NET"), SITE)
        self.assertEqual(jira_client.normalize_site("https://my-team-2.atlassian.net"), "https://my-team-2.atlassian.net")

    def test_site_rejects(self):
        for bad in ("http://acme.atlassian.net", "https://evil.com", "https://acme.atlassian.net/jira",
                    "https://acme.atlassian.net//", "https://acme.atlassian.net/?a=1", "https://acme.atlassian.net?a=1",
                    "https://acme.atlassian.net#x", "https://user@acme.atlassian.net", "https://user:pw@acme.atlassian.net",
                    "https://acme.atlassian.net:8443", "https://acme.atlassian.net.evil.com", "https://evil.com/acme.atlassian.net",
                    "https://acme atlassian.net", "https://acme.atlassian.net ", " https://acme.atlassian.net",
                    "https://acme.atlassian.net\n", "https://atlassian.net", "https://a.b.atlassian.net",
                    "https://-acme.atlassian.net", "https://acme-.atlassian.net", "https://xn.atlassian.net.", "",
                    None, 5, ["https://acme.atlassian.net"]):
            self.assertIsNone(jira_client.normalize_site(bad), repr(bad))

    def test_api_base(self):
        good = "https://api.atlassian.com/ex/jira/0a1b2c3d-1111-2222-3333-444455556666"
        self.assertEqual(jira_client.normalize_api_base(good), good)
        self.assertEqual(jira_client.normalize_api_base(good + "/"), good)

    def test_api_base_rejects(self):
        base = "https://api.atlassian.com/ex/jira/"
        for bad in ("http://api.atlassian.com/ex/jira/0a1b2c3d-1111", base, base + "short", base + "x" * 65,
                    base + "0a1b2c3d-1111/rest", base + "0a1b2c3d-1111?x=1", base + "0a1b2c3d 1111",
                    "https://evil.com/ex/jira/0a1b2c3d-1111", "https://api.atlassian.com/ex/confluence/0a1b2c3d-1111",
                    "https://api.atlassian.com.evil.com/ex/jira/0a1b2c3d-1111", "", None):
            self.assertIsNone(jira_client.normalize_api_base(bad), repr(bad))


class ConstructorTest(unittest.TestCase):
    def test_rejects_bad_site_or_api_base_or_missing_credentials(self):
        with self.assertRaises(ValueError):
            JiraClient("https://evil.com", EMAIL, TOKEN)
        with self.assertRaises(ValueError):
            JiraClient("http://acme.atlassian.net", EMAIL, TOKEN)
        with self.assertRaises(ValueError):
            JiraClient(SITE, EMAIL, TOKEN, api_base="https://evil.com/ex/jira/0a1b2c3d-1111")
        with self.assertRaises(ValueError):
            JiraClient(SITE, "", TOKEN)
        with self.assertRaises(ValueError):
            JiraClient(SITE, EMAIL, "")

    def test_errors_from_constructor_never_hold_the_token(self):
        try:
            JiraClient("https://evil.com/" + TOKEN, EMAIL, TOKEN)
        except ValueError as e:
            self.assertNotIn(TOKEN, str(e))
            self.assertNotIn(TOKEN, repr(e))

    def test_repr_has_no_token_or_credentials(self):
        client, _ = make()
        cred = base64.b64encode(f"{EMAIL}:{TOKEN}".encode()).decode()
        for text in (repr(client), str(client)):
            self.assertNotIn(TOKEN, text)
            self.assertNotIn(cred, text)

    def test_default_opener_refuses_redirects(self):
        handler = jira_client._NoRedirect()
        req = urllib.request.Request(SITE + "/rest/api/3/myself")
        self.assertIsNone(handler.redirect_request(req, None, 302, "Found", {}, "https://evil.com/x"))
        client = JiraClient(SITE, EMAIL, TOKEN)
        self.assertTrue(callable(client._opener))

    def test_default_timeout_is_passed_to_opener(self):
        client, opener = make(FakeResponse({"accountId": "a1", "displayName": "Me"}))
        client.myself()
        self.assertEqual(opener.calls[0]["timeout"], 20)
        client, opener = make(FakeResponse({"accountId": "a1"}), timeout=5)
        client.myself()
        self.assertEqual(opener.calls[0]["timeout"], 5)


class RequestTest(unittest.TestCase):
    def test_myself_sends_basic_auth_and_gets_the_right_url(self):
        client, opener = make(FakeResponse({"accountId": "abc123", "displayName": "Me Myself", "extra": 1}),
                              token="tok")
        self.assertEqual(client.myself(), {"accountId": "abc123", "displayName": "Me Myself"})
        call = opener.calls[0]
        self.assertEqual(call["method"], "GET")
        self.assertEqual(call["url"], "https://acme.atlassian.net/rest/api/3/myself")
        self.assertEqual(call["headers"]["authorization"],
                         "Basic " + base64.b64encode(b"me@example.com:tok").decode())
        self.assertEqual(call["headers"]["accept"], "application/json")
        self.assertEqual(call["headers"]["user-agent"], "claude-orchestrator")
        self.assertNotIn("content-type", call["headers"])
        self.assertIsNone(call["body"])

    def test_body_requests_carry_a_json_content_type(self):
        client, opener = make(FakeResponse({"id": "10001"}, status=201))
        client.comment("LANE-1", ["hi"])
        headers = opener.calls[0]["headers"]
        self.assertEqual(headers["content-type"], "application/json")
        self.assertEqual(opener.calls[0]["method"], "POST")

    def test_api_base_is_used_for_calls_but_browse_url_stays_on_the_site(self):
        api = "https://api.atlassian.com/ex/jira/0a1b2c3d-1111-2222-3333-444455556666"
        client, opener = make(FakeResponse({"accountId": "a1"}), api_base=api + "/")
        client.myself()
        self.assertEqual(opener.calls[0]["url"], api + "/rest/api/3/myself")
        self.assertEqual(client.browse_url("LANE-1"), "https://acme.atlassian.net/browse/LANE-1")

    def test_myself_without_account_id_is_an_error(self):
        client, _ = make(FakeResponse({"displayName": "Me"}))
        with self.assertRaises(JiraError):
            client.myself()

    def test_empty_2xx_and_204_give_none(self):
        client, _ = make(FakeResponse(None, status=204), FakeResponse(b"", status=200))
        self.assertIsNone(client._request("POST", "/x", {}))
        self.assertIsNone(client._request("GET", "/x"))

    def test_response_is_closed(self):
        resp = FakeResponse({"accountId": "a1"})
        client, _ = make(resp)
        client.myself()
        self.assertTrue(resp.closed)


class SearchTest(unittest.TestCase):
    def test_pages_follow_next_page_token(self):
        client, opener = make(FakeResponse({"issues": [1, 2], "nextPageToken": "t", "isLast": False}),
                              FakeResponse({"issues": [3], "isLast": True}))
        fields = jira_client.issue_fields()
        self.assertEqual(client.search('project = LANE AND labels = "agent"', fields), [1, 2, 3])
        first, second = opener.calls
        self.assertEqual(first["method"], "POST")
        self.assertEqual(first["url"], SITE + "/rest/api/3/search/jql")
        self.assertEqual(first["body"], {"jql": 'project = LANE AND labels = "agent"', "fields": fields,
                                         "maxResults": 50})
        self.assertNotIn("nextPageToken", first["body"])
        self.assertEqual(second["url"], SITE + "/rest/api/3/search/jql")
        self.assertEqual(second["body"]["nextPageToken"], "t")
        self.assertEqual(second["body"]["jql"], first["body"]["jql"])

    def test_stops_without_a_token_or_on_last(self):
        client, opener = make(FakeResponse({"issues": [1], "isLast": False}))
        self.assertEqual(client.search("x", ["summary"]), [1])
        self.assertEqual(len(opener.calls), 1)

    def test_max_total_caps_results_and_page_size(self):
        client, opener = make(FakeResponse({"issues": [1, 2], "nextPageToken": "t", "isLast": False}))
        self.assertEqual(client.search("x", ["summary"], max_total=2), [1, 2])
        self.assertEqual(len(opener.calls), 1)
        self.assertEqual(opener.calls[0]["body"]["maxResults"], 2)
        client, opener = make(FakeResponse({"issues": [1, 2, 3], "isLast": True}))
        self.assertEqual(client.search("x", ["summary"], max_total=2), [1, 2])
        client, opener = make()
        self.assertEqual(client.search("x", ["summary"], max_total=0), [])
        self.assertEqual(opener.calls, [])

    def test_repeated_next_page_token_stops_the_loop(self):
        client, opener = make(FakeResponse({"issues": [1], "nextPageToken": "t", "isLast": False}),
                              FakeResponse({"issues": [2], "nextPageToken": "t", "isLast": False}),
                              FakeResponse({"issues": [3], "nextPageToken": "t", "isLast": False}))
        self.assertEqual(client.search("x", ["summary"]), [1, 2])
        self.assertEqual(len(opener.calls), 2)
        self.assertEqual(opener.calls[1]["body"]["nextPageToken"], "t")
        self.assertEqual(len(opener.script), 1)

    def test_empty_page_does_not_loop_forever(self):
        client, opener = make(FakeResponse({"issues": [], "nextPageToken": "t", "isLast": False}))
        self.assertEqual(client.search("x", ["summary"]), [])
        self.assertEqual(len(opener.calls), 1)

    def test_404_falls_back_to_legacy_search_and_is_remembered(self):
        client, opener = make(
            http_error(404, {"errorMessages": ["not found"]}),
            FakeResponse({"issues": [1, 2], "total": 3, "startAt": 0}),
            FakeResponse({"issues": [3], "total": 3, "startAt": 2}),
            FakeResponse({"issues": [9], "total": 1}),
        )
        self.assertEqual(client.search("x", ["summary"]), [1, 2, 3])
        urls = [c["url"] for c in opener.calls]
        self.assertEqual(urls, [SITE + "/rest/api/3/search/jql", SITE + "/rest/api/3/search",
                                SITE + "/rest/api/3/search"])
        self.assertEqual(opener.calls[1]["body"], {"jql": "x", "fields": ["summary"], "maxResults": 50, "startAt": 0})
        self.assertEqual(opener.calls[2]["body"]["startAt"], 2)
        # second search on the same client goes straight to the fallback
        self.assertEqual(client.search("y", ["summary"]), [9])
        self.assertEqual(opener.calls[3]["url"], SITE + "/rest/api/3/search")
        self.assertEqual(opener.calls[3]["body"]["startAt"], 0)

    def test_fallback_without_total_stops_on_a_short_page(self):
        client, opener = make(http_error(404), FakeResponse({"issues": [1, 2, 3]}), FakeResponse({"issues": [9]}))
        self.assertEqual(client.search("x", ["summary"], max_total=10), [1, 2, 3])
        self.assertEqual([c["url"] for c in opener.calls],
                         [SITE + "/rest/api/3/search/jql", SITE + "/rest/api/3/search"])
        self.assertEqual(opener.calls[1]["body"]["maxResults"], 10)
        self.assertEqual(len(opener.script), 1)

    def test_fallback_without_total_continues_after_a_full_page(self):
        first = list(range(50))
        client, opener = make(http_error(404), FakeResponse({"issues": first}), FakeResponse({"issues": [50, 51]}))
        self.assertEqual(client.search("x", ["summary"], max_total=60), first + [50, 51])
        self.assertEqual(opener.calls[2]["body"]["startAt"], 50)
        self.assertEqual(opener.calls[2]["body"]["maxResults"], 10)
        self.assertEqual(len(opener.calls), 3)

    def test_fallback_stops_on_an_empty_page(self):
        client, opener = make(http_error(404), FakeResponse({"issues": [1], "total": 99}),
                              FakeResponse({"issues": [], "total": 99}))
        self.assertEqual(client.search("x", ["summary"], max_total=2), [1])
        self.assertEqual(len(opener.calls), 3)

    def test_410_also_falls_back(self):
        client, opener = make(http_error(410), FakeResponse({"issues": [1], "total": 1}))
        self.assertEqual(client.search("x", ["summary"]), [1])
        self.assertEqual(opener.calls[1]["url"], SITE + "/rest/api/3/search")

    def test_fallback_respects_max_total(self):
        client, opener = make(http_error(404), FakeResponse({"issues": [1, 2, 3], "total": 9}))
        self.assertEqual(client.search("x", ["summary"], max_total=3), [1, 2, 3])
        self.assertEqual(opener.calls[1]["body"]["maxResults"], 3)

    def test_other_errors_do_not_fall_back(self):
        client, opener = make(http_error(500), http_error(400, {"errorMessages": ["bad jql"]}))
        with self.assertRaises(JiraError) as ctx:
            client.search("x", ["summary"])
        self.assertEqual(ctx.exception.status, 500)
        self.assertEqual(len(opener.calls), 1)
        with self.assertRaises(JiraError) as ctx:
            client.search("x", ["summary"])
        self.assertEqual((ctx.exception.status, ctx.exception.reason), (400, "bad jql"))
        self.assertEqual(opener.calls[1]["url"], SITE + "/rest/api/3/search/jql")

    def test_fallback_is_not_remembered_when_it_fails_too(self):
        client, opener = make(http_error(404), http_error(404), FakeResponse({"issues": [1], "isLast": True}))
        with self.assertRaises(JiraError):
            client.search("x", ["summary"])
        self.assertEqual(client.search("x", ["summary"]), [1])
        self.assertEqual(opener.calls[2]["url"], SITE + "/rest/api/3/search/jql")

    def test_rate_limit_is_not_swallowed_by_fallback(self):
        client, opener = make(http_error(429, headers={"Retry-After": "5"}))
        with self.assertRaises(RateLimited):
            client.search("x", ["summary"])
        self.assertEqual(len(opener.calls), 1)


class ErrorTest(unittest.TestCase):
    def test_rate_limited_reads_retry_after(self):
        client, _ = make(http_error(429, headers={"Retry-After": "17"}))
        with self.assertRaises(RateLimited) as ctx:
            client.myself()
        self.assertEqual(ctx.exception.retry_after, 17)
        self.assertEqual(ctx.exception.status, 429)
        self.assertIsInstance(ctx.exception, JiraError)

    def test_rate_limited_default_when_header_missing_or_bad(self):
        for headers in ({}, {"Retry-After": "soon"}, {"Retry-After": ""}, {"Retry-After": "1.5"},
                        {"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"}):
            client, _ = make(http_error(429, headers=headers))
            with self.assertRaises(RateLimited) as ctx:
                client.myself()
            self.assertEqual(ctx.exception.retry_after, 60, headers)

    def test_retry_after_is_clamped_to_0_through_3600(self):
        for value, expect in (("0", 0), ("3600", 3600), ("3601", 3600), ("99999999999", 3600), ("-5", 0),
                              ("-99999999999", 0), (" 42 ", 42)):
            client, _ = make(http_error(429, headers={"Retry-After": value}))
            with self.assertRaises(RateLimited) as ctx:
                client.myself()
            self.assertEqual(ctx.exception.retry_after, expect, value)

    def test_rate_limited_from_plain_dict_headers_and_non_raising_answer(self):
        client, _ = make(FakeResponse({"errorMessages": ["slow down"]}, status=429, headers={"retry-after": "9"}))
        with self.assertRaises(RateLimited) as ctx:
            client.myself()
        self.assertEqual(ctx.exception.retry_after, 9)

    def test_rate_limited_constructor_defaults(self):
        self.assertEqual(RateLimited().retry_after, 60)
        e = RateLimited(120)
        self.assertEqual((e.retry_after, e.status), (120, 429))

    def test_401_uses_the_first_error_message(self):
        client, _ = make(http_error(401, {"errorMessages": ["Client must be authenticated"]}))
        with self.assertRaises(JiraError) as ctx:
            client.myself()
        e = ctx.exception
        self.assertEqual((e.status, e.reason), (401, "Client must be authenticated"))
        self.assertEqual(str(e), "Client must be authenticated")
        self.assertNotIsInstance(e, RateLimited)

    def test_reason_falls_back_to_http_code(self):
        for body in (None, "<html>oops</html>", {"errorMessages": []}, {"errorMessages": [""], "errors": {}},
                     {"foo": 1}, [1, 2], {"errorMessages": "not a list"}):
            client, _ = make(http_error(500, body))
            with self.assertRaises(JiraError) as ctx:
                client.myself()
            self.assertEqual((ctx.exception.status, ctx.exception.reason), (500, "HTTP 500"), body)

    def test_reason_falls_back_to_the_first_field_error(self):
        client, _ = make(http_error(400, {"errorMessages": [], "errors": {"comment": "Comment body is empty"}}))
        with self.assertRaises(JiraError) as ctx:
            client.myself()
        self.assertEqual(ctx.exception.reason, "Comment body is empty")

    def test_reason_is_clipped_to_200(self):
        client, _ = make(http_error(400, {"errorMessages": ["x" * 500]}))
        with self.assertRaises(JiraError) as ctx:
            client.myself()
        self.assertEqual(ctx.exception.reason, "x" * 200)

    def test_network_errors(self):
        for exc, expect in ((urllib.error.URLError("name not known"), "network: name not known"),
                            (socket.timeout("timed out"), "network: timed out"),
                            (ConnectionResetError("reset by peer"), "network: reset by peer")):
            client, _ = make(exc)
            with self.assertRaises(JiraError) as ctx:
                client.myself()
            self.assertEqual((ctx.exception.status, ctx.exception.reason), (None, expect))
        client, _ = make(urllib.error.URLError("y" * 500))
        with self.assertRaises(JiraError) as ctx:
            client.myself()
        self.assertEqual(ctx.exception.reason, "network: " + "y" * 200)

    def test_invalid_json_is_bad_json(self):
        for body in ("not json", "[1,2]", b"\xff\xfe"):
            client, _ = make(FakeResponse(body, status=200))
            with self.assertRaises(JiraError) as ctx:
                client.myself()
            self.assertEqual((ctx.exception.status, ctx.exception.reason), (200, "bad JSON"), body)

    def test_redirect_answers_are_errors(self):
        client, _ = make(http_error(302, headers={"Location": "https://evil.com/"}))
        with self.assertRaises(JiraError) as ctx:
            client.myself()
        self.assertEqual((ctx.exception.status, ctx.exception.reason), (302, "HTTP 302"))

    def test_default_opener_does_not_follow_a_redirect(self):
        """Real build_opener chain with a stub in place of the socket: one request, then JiraError(302)."""
        seen = []

        class StubHTTPS(urllib.request.HTTPSHandler):
            def https_open(self, req):
                seen.append((req.full_url, req.get_header("Authorization")))
                headers = email.message.Message()
                headers["Location"] = "https://evil.com/steal"
                resp = urllib.response.addinfourl(io.BytesIO(b""), headers, req.full_url, code=302)
                resp.msg = "Found"
                return resp

        real_build_opener = urllib.request.build_opener
        with patch("jira_client.urllib.request.build_opener",
                   side_effect=lambda *handlers: real_build_opener(*handlers, StubHTTPS())):
            client = JiraClient(SITE, EMAIL, TOKEN)
        with self.assertRaises(JiraError) as ctx:
            client.myself()
        self.assertEqual((ctx.exception.status, ctx.exception.reason), (302, "HTTP 302"))
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0][0], SITE + "/rest/api/3/myself")
        self.assertTrue(seen[0][1].startswith("Basic "))

    def test_no_raised_error_exposes_the_token_or_basic(self):
        cred = base64.b64encode(f"{EMAIL}:{TOKEN}".encode()).decode()
        header = "Basic " + cred
        scenarios = [
            http_error(401, {"errorMessages": ["Client must be authenticated"]}),
            http_error(401, {"errorMessages": [f"bad credentials {header}"]}),
            http_error(403, {"errorMessages": [f"token {TOKEN} is not allowed"]}),
            http_error(400, {"errorMessages": [], "errors": {"x": f"echo {TOKEN}"}}),
            http_error(500, f"Authorization: {header}"),
            http_error(404, {"errorMessages": [f"Issue Does Not Exist. basic   {cred}"]}),
            http_error(429, headers={"Retry-After": "3"}),
            http_error(429),
            urllib.error.URLError(f"proxy said {header}"),
            urllib.error.URLError(f"connect failed for {TOKEN}"),
            socket.timeout(f"timed out, key {TOKEN}"),
            ConnectionResetError(f"{header}"),
            FakeResponse("not json " + TOKEN, status=200),
            FakeResponse("[1]", status=200),
            FakeResponse({"errorMessages": [header]}, status=302),
            FakeResponse({"errorMessages": [f"nope {TOKEN}"]}, status=418),
        ]
        raised = 0
        for scenario in scenarios:
            client, _ = make(scenario)
            with self.assertRaises(JiraError) as ctx:
                client.myself()
            raised += 1
            for text in error_strings(ctx.exception):
                self.assertNotIn(TOKEN, text)
                self.assertNotIn(cred, text)
                self.assertNotIn("basic", text.lower().replace("[redacted]", ""))
            self.assertIsNone(ctx.exception.__context__)
            self.assertIsNone(ctx.exception.__cause__)
        self.assertEqual(raised, len(scenarios))

    def test_ordinary_basic_words_survive_but_credentials_do_not(self):
        client, _ = make(http_error(401, {"errorMessages": ["Basic authentication is disabled for this site"]}))
        with self.assertRaises(JiraError) as ctx:
            client.myself()
        self.assertEqual(ctx.exception.reason, "Basic authentication is disabled for this site")
        # a credential the client doesn't know (another account's header) is still redacted
        other = "Basic " + base64.b64encode(b"someone@example.com:other-secret-1").decode()
        client, _ = make(http_error(401, {"errorMessages": [f"rejected {other} here"]}))
        with self.assertRaises(JiraError) as ctx:
            client.myself()
        self.assertEqual(ctx.exception.reason, "rejected [redacted] here")
        # the client's own header goes whole, "Basic" included, whatever the case or spacing
        own = base64.b64encode(f"{EMAIL}:{TOKEN}".encode()).decode()
        client, _ = make(http_error(401, {"errorMessages": [f"saw bAsIc   {own}, and {TOKEN}"]}))
        with self.assertRaises(JiraError) as ctx:
            client.myself()
        self.assertEqual(ctx.exception.reason, "saw [redacted], and [redacted]")

    def test_every_other_raised_error_is_clean_too(self):
        # search, transition and comment errors, ValueErrors and the no-transition message.
        bodies = [http_error(401, {"errorMessages": [f"Basic {TOKEN} rejected"]})] * 3
        client, _ = make(*bodies, FakeResponse({"transitions": []}))
        raised = []
        for call in (lambda: client.search("x", ["summary"]), lambda: client.transitions("LANE-1"),
                     lambda: client.comment("LANE-1", ["hi"]), lambda: client.transition_to("LANE-1", "Done"),
                     lambda: client.comment("lane-1", ["hi"])):
            try:
                call()
            except (JiraError, ValueError) as e:
                raised.append(e)
        self.assertEqual(len(raised), 5)
        for e in raised:
            for text in error_strings(e):
                self.assertNotIn(TOKEN, text)
                self.assertNotIn("Basic", text)
        # the whole chain of an error raised for a failing network call has no secret either
        client, _ = make(urllib.error.URLError(f"x {TOKEN}"))
        with self.assertRaises(JiraError) as ctx:
            client.myself()
        self.assertNotIn(TOKEN, "".join(error_strings(ctx.exception)))


class TransitionTest(unittest.TestCase):
    TRANSITIONS = {"transitions": [
        {"id": "11", "name": "Start", "to": {"id": "3", "name": "In Progress"}},
        {"id": "21", "name": "Send to review", "to": {"id": "4", "name": "In Review"}},
        {"id": "31", "name": "Done", "to": {"id": "5", "name": "Finished"}},
    ]}

    def test_transitions_lists_id_name_and_destination(self):
        client, opener = make(FakeResponse(self.TRANSITIONS))
        got = client.transitions("LANE-1")
        self.assertEqual(opener.calls[0]["method"], "GET")
        self.assertEqual(opener.calls[0]["url"], SITE + "/rest/api/3/issue/LANE-1/transitions")
        self.assertEqual(got[1], {"id": "21", "name": "Send to review", "to": {"id": "4", "name": "In Review"}})
        self.assertEqual([t["id"] for t in got], ["11", "21", "31"])

    def test_transition_to_matches_destination_case_insensitively(self):
        client, opener = make(FakeResponse(self.TRANSITIONS), FakeResponse(None, status=204))
        self.assertEqual(client.transition_to("LANE-1", "in review"), "In Review")
        get, post = opener.calls
        self.assertEqual(post["method"], "POST")
        self.assertEqual(post["url"], SITE + "/rest/api/3/issue/LANE-1/transitions")
        self.assertEqual(post["body"], {"transition": {"id": "21"}})

    def test_transition_to_falls_back_to_the_transition_name(self):
        client, opener = make(FakeResponse(self.TRANSITIONS), FakeResponse(None, status=204))
        self.assertEqual(client.transition_to("LANE-1", "DONE"), "Finished")
        self.assertEqual(opener.calls[1]["body"], {"transition": {"id": "31"}})

    def test_destination_name_beats_transition_name(self):
        data = {"transitions": [
            {"id": "1", "name": "Review", "to": {"name": "Other"}},
            {"id": "2", "name": "Go", "to": {"name": "Review"}},
        ]}
        client, opener = make(FakeResponse(data), FakeResponse(None, status=204))
        self.assertEqual(client.transition_to("LANE-1", "review"), "Review")
        self.assertEqual(opener.calls[1]["body"], {"transition": {"id": "2"}})

    def test_no_match_raises_and_does_not_post(self):
        client, opener = make(FakeResponse(self.TRANSITIONS))
        with self.assertRaises(JiraError) as ctx:
            client.transition_to("LANE-1", "Blocked")
        self.assertEqual((ctx.exception.status, ctx.exception.reason), (None, "no transition to 'Blocked' for LANE-1"))
        self.assertEqual(len(opener.calls), 1)

    def test_empty_target_never_matches(self):
        client, opener = make(FakeResponse({"transitions": [{"id": "1", "name": "", "to": {"name": ""}}]}))
        with self.assertRaises(JiraError):
            client.transition_to("LANE-1", "  ")

    def test_bad_key_is_a_value_error_before_any_request(self):
        client, opener = make()
        for bad in ("lane-1", "LANE-", "LANE", "LANE-1234567890", "1LANE-1", "LANE 1", "LANE-1\n", "LANE-1/x",
                    "", None, "A" * 21 + "-1"):
            with self.assertRaises(ValueError, msg=repr(bad)):
                client.transition_to(bad, "Done")
            with self.assertRaises(ValueError, msg=repr(bad)):
                client.comment(bad, ["x"])
            with self.assertRaises(ValueError, msg=repr(bad)):
                client.transitions(bad)
        self.assertEqual(opener.calls, [])

    def test_good_keys(self):
        goods = ("LANE-1", "A-1", "AB_C1-123456789", "A" + "B" * 19 + "-9")
        client, opener = make(*[FakeResponse({"transitions": []})] * len(goods))
        for good in goods:
            self.assertEqual(client.transitions(good), [])
        self.assertEqual(len(opener.calls), len(goods))


class CommentTest(unittest.TestCase):
    def test_builds_the_exact_adf_and_returns_the_id(self):
        client, opener = make(FakeResponse({"id": "10001"}, status=201))
        self.assertEqual(client.comment("LANE-1", ["First sentence.", "", "Second sentence."]), "10001")
        call = opener.calls[0]
        self.assertEqual(call["method"], "POST")
        self.assertEqual(call["url"], SITE + "/rest/api/3/issue/LANE-1/comment")
        self.assertEqual(call["body"], {"body": {"type": "doc", "version": 1, "content": [
            {"type": "paragraph", "content": [{"type": "text", "text": "First sentence."}]},
            {"type": "paragraph", "content": [{"type": "text", "text": "Second sentence."}]},
        ]}})

    def test_paragraphs_are_clipped_to_2000_chars(self):
        client, opener = make(FakeResponse({"id": 7}, status=201))
        self.assertEqual(client.comment("LANE-1", ["a" * 2500]), "7")
        text = opener.calls[0]["body"]["body"]["content"][0]["content"][0]["text"]
        self.assertEqual(text, "a" * 2000)

    def test_missing_id_gives_none(self):
        client, _ = make(FakeResponse({"self": "x"}, status=201))
        self.assertIsNone(client.comment("LANE-1", ["hi"]))

    def test_no_text_is_a_value_error(self):
        client, opener = make()
        for empty in ([], [""], [None, ""]):
            with self.assertRaises(ValueError):
                client.comment("LANE-1", empty)
        self.assertEqual(opener.calls, [])

    def test_unicode_survives(self):
        client, opener = make(FakeResponse({"id": "1"}, status=201))
        client.comment("LANE-1", ["café — done"])
        self.assertEqual(opener.calls[0]["body"]["body"]["content"][0]["content"][0]["text"], "café — done")


class CreateIssueTest(unittest.TestCase):
    def test_posts_the_fields_and_returns_key_and_url(self):
        client, opener = make(FakeResponse({"id": "10042", "key": "DEV-12", "self": SITE + "/rest/api/3/issue/10042"},
                                           status=201))
        out = client.create_issue("DEV", "Add a valuation date to deals (rule 9)",
                                  ["First paragraph.", "", "Problem:\nNo date."], ["agent", "bot-team", "agent"])
        self.assertEqual(out, {"key": "DEV-12", "url": SITE + "/browse/DEV-12"})
        (call,) = opener.calls
        self.assertEqual((call["method"], call["url"]), ("POST", SITE + "/rest/api/3/issue"))
        self.assertEqual(call["headers"]["content-type"], "application/json")
        self.assertEqual(call["body"], {"fields": {
            "project": {"key": "DEV"}, "issuetype": {"name": "Task"},
            "summary": "Add a valuation date to deals (rule 9)",
            "description": {"type": "doc", "version": 1, "content": [
                {"type": "paragraph", "content": [{"type": "text", "text": "First paragraph."}]},
                {"type": "paragraph", "content": [{"type": "text", "text": "Problem:\nNo date."}]}]},
            "labels": ["agent", "bot-team"]}})

    def test_issue_type_summary_is_one_line_and_clipped(self):
        client, opener = make(FakeResponse({"key": "DEV-1"}, status=201))
        client.create_issue("DEV", "  Fix\nthe   thing " + "x" * 300, ["p"], [], issue_type="Bug")
        fields = opener.calls[0]["body"]["fields"]
        self.assertEqual(fields["issuetype"], {"name": "Bug"})
        self.assertEqual(len(fields["summary"]), 255)
        self.assertTrue(fields["summary"].startswith("Fix the thing xxx"))
        self.assertNotIn("\n", fields["summary"])
        self.assertEqual(fields["labels"], [])

    def test_the_description_uses_the_same_adf_as_comments(self):
        client, opener = make(FakeResponse({"key": "DEV-1"}, status=201), FakeResponse({"id": "1"}, status=201))
        client.create_issue("DEV", "A summary here", ["a" * 2500, "b"], ["x"])
        client.comment("DEV-1", ["a" * 2500, "b"])
        self.assertEqual(opener.calls[0]["body"]["fields"]["description"], opener.calls[1]["body"]["body"])
        self.assertEqual(jira_client._adf_doc(["a" * 2500, "", None, "b"]), opener.calls[1]["body"]["body"])

    def test_api_base_is_used_but_the_url_stays_on_the_site(self):
        base = "https://api.atlassian.com/ex/jira/11111111-2222-3333-4444-555555555555"
        client, opener = make(FakeResponse({"key": "DEV-3"}, status=201), api_base=base)
        self.assertEqual(client.create_issue("DEV", "A summary here", ["p"], ["agent"])["url"], SITE + "/browse/DEV-3")
        self.assertEqual(opener.calls[0]["url"], base + "/rest/api/3/issue")

    def test_a_missing_or_bad_key_in_the_answer_is_a_jira_error(self):
        for answer in ({"id": "1"}, {"key": "dev-1"}, {"key": "DEV-1; rm"}, {"key": 5}, {"key": ""}, None):
            client, _ = make(FakeResponse(answer, status=201))
            with self.assertRaises(JiraError, msg=answer) as ctx:
                client.create_issue("DEV", "A summary here", ["p"], ["agent"])
            self.assertEqual((ctx.exception.status, ctx.exception.reason), (None, "Jira created no ticket key"))

    def test_http_errors_are_jira_errors_without_the_token(self):
        client, _ = make(http_error(400, {"errorMessages": [], "errors": {"issuetype": "issuetype is invalid"}}))
        with self.assertRaises(JiraError) as ctx:
            client.create_issue("DEV", "A summary here", ["p"], ["agent"])
        self.assertEqual((ctx.exception.status, ctx.exception.reason), (400, "issuetype is invalid"))
        client, _ = make(http_error(400, {"errorMessages": [f"bad token {TOKEN}"]}))
        with self.assertRaises(JiraError) as ctx:
            client.create_issue("DEV", "A summary here", ["p"], ["agent"])
        for s in error_strings(ctx.exception):
            self.assertNotIn(TOKEN, s)
        client, _ = make(http_error(429, headers={"Retry-After": "30"}))
        with self.assertRaises(RateLimited) as ctx:
            client.create_issue("DEV", "A summary here", ["p"], ["agent"])
        self.assertEqual(ctx.exception.retry_after, 30)

    def test_bad_input_is_a_value_error_before_any_request(self):
        client, opener = make()
        bad = [("dev", "A summary here", ["p"], ["agent"]), ("", "A summary here", ["p"], ["agent"]),
               ("DEV AND x", "A summary here", ["p"], ["agent"]), ("DEV", "   \n ", ["p"], ["agent"]),
               ("DEV", "A summary here", ["p"], ["two words"]), ("DEV", "A summary here", ["p"], [""]),
               ("DEV", "A summary here", ["p"], [5]), ("DEV", "A summary here", ["p"], ["tab\there"]),
               ("DEV", "A summary here", ["p"], "agent")]
        for args in bad:
            with self.assertRaises(ValueError, msg=args):
                client.create_issue(*args)
        with self.assertRaises(ValueError):
            client.create_issue("DEV", "A summary here", ["p"], ["agent"], issue_type=" ")
        self.assertEqual(opener.calls, [])

    def test_no_paragraphs_sends_no_description(self):
        client, opener = make(FakeResponse({"key": "DEV-1"}, status=201))
        client.create_issue("DEV", "A summary here", [], ["agent"])
        self.assertNotIn("description", opener.calls[0]["body"]["fields"])


class BrowseAndFieldsTest(unittest.TestCase):
    def test_browse_url(self):
        client, _ = make()
        self.assertEqual(client.browse_url("LANE-1"), "https://acme.atlassian.net/browse/LANE-1")

    def test_issue_fields(self):
        self.assertEqual(jira_client.issue_fields(),
                         ["summary", "description", "status", "labels", "reporter", "created", "updated"])
        jira_client.issue_fields().append("x")  # callers get a copy
        self.assertEqual(len(jira_client.issue_fields()), 7)


def para(*texts):
    return {"type": "paragraph", "content": [{"type": "text", "text": t} for t in texts]}


class AdfTextTest(unittest.TestCase):
    def test_paragraphs_bullet_list_and_hard_break(self):
        doc = {"type": "doc", "version": 1, "content": [
            {"type": "paragraph", "content": [{"type": "text", "text": "First line"}, {"type": "hardBreak"},
                                              {"type": "text", "text": "after break"}]},
            {"type": "paragraph", "content": [{"type": "text", "text": "Second "},
                                              {"type": "text", "text": "paragraph", "marks": [{"type": "strong"}]}]},
            {"type": "bulletList", "content": [
                {"type": "listItem", "content": [para("one")]},
                {"type": "listItem", "content": [para("two")]},
            ]},
        ]}
        self.assertEqual(jira_client.adf_text(doc), "First line\nafter break\nSecond paragraph\none\ntwo")

    def test_none_and_str_inputs(self):
        self.assertEqual(jira_client.adf_text(None), "")
        self.assertEqual(jira_client.adf_text("plain text"), "plain text")
        self.assertEqual(jira_client.adf_text(5), "")
        self.assertEqual(jira_client.adf_text({}), "")
        self.assertEqual(jira_client.adf_text({"type": "doc", "content": []}), "")

    def test_headings_code_blocks_and_ordered_lists(self):
        doc = {"type": "doc", "content": [
            {"type": "heading", "attrs": {"level": 2}, "content": [{"type": "text", "text": "Title"}]},
            {"type": "codeBlock", "content": [{"type": "text", "text": "x = 1"}]},
            {"type": "orderedList", "content": [{"type": "listItem", "content": [para("a")]},
                                                {"type": "listItem", "content": [para("b")]}]},
        ]}
        self.assertEqual(jira_client.adf_text(doc), "Title\nx = 1\na\nb")

    def test_nested_lists(self):
        doc = {"type": "doc", "content": [{"type": "bulletList", "content": [
            {"type": "listItem", "content": [para("outer"), {"type": "bulletList", "content": [
                {"type": "listItem", "content": [para("inner")]}]}]},
            {"type": "listItem", "content": [para("next")]},
        ]}]}
        self.assertEqual(jira_client.adf_text(doc), "outer\ninner\nnext")

    def test_unknown_nodes_recurse_into_their_content(self):
        doc = {"type": "doc", "content": [{"type": "madeUpWrapper", "content": [para("inside")]},
                                          {"type": "expand", "content": [{"type": "madeUpInline", "content": [
                                              {"type": "text", "text": "deep"}]}]}]}
        self.assertEqual(jira_client.adf_text(doc), "inside\ndeep")

    def test_leaf_nodes_use_their_attrs(self):
        doc = {"type": "doc", "content": [{"type": "paragraph", "content": [
            {"type": "text", "text": "ping "}, {"type": "mention", "attrs": {"id": "x", "text": "@someone"}},
            {"type": "text", "text": " see "}, {"type": "inlineCard", "attrs": {"url": "https://example.com/a"}}]}]}
        self.assertEqual(jira_client.adf_text(doc), "ping @someone see https://example.com/a")

    def test_three_or_more_newlines_collapse_to_two(self):
        doc = {"type": "doc", "content": [{"type": "paragraph", "content": [
            {"type": "text", "text": "a"}, {"type": "hardBreak"}, {"type": "hardBreak"}, {"type": "hardBreak"},
            {"type": "hardBreak"}, {"type": "text", "text": "b"}]}]}
        self.assertEqual(jira_client.adf_text(doc), "a\n\nb")

    def test_empty_paragraphs_add_no_blank_lines(self):
        doc = {"type": "doc", "content": [para("a"), {"type": "paragraph"}, {"type": "paragraph", "content": []},
                                          para("b")]}
        self.assertEqual(jira_client.adf_text(doc), "a\nb")

    def test_a_list_of_nodes_and_garbage_children(self):
        self.assertEqual(jira_client.adf_text([para("a"), para("b")]), "a\nb")
        doc = {"type": "doc", "content": [None, 5, "x", {"type": "text", "text": None}, {"content": "no"}, para("ok")]}
        self.assertEqual(jira_client.adf_text(doc), "ok")

    def test_deep_nesting_does_not_crash(self):
        node = para("bottom")
        for _ in range(5000):
            node = {"type": "blockquote", "content": [node]}
        self.assertIsInstance(jira_client.adf_text({"type": "doc", "content": [node]}), str)


if __name__ == "__main__":
    unittest.main()
