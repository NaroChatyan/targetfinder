"""Tests for sync/sweep performance optimizations: HTTP keep-alive, staggered refresh, H1 scope caching, parallel sync, repowatch fast-paths."""
import datetime as dt, gzip, io, json, socketserver, threading, time, unittest
from http import server as http_server
from unittest import mock
from tests import helpers  # noqa: F401
from targetfinder import collectors, config, db, http, repowatch, sync
from targetfinder.collectors import bugcrowd, hackerone, intigriti


class _KeepAliveServer(socketserver.ThreadingMixIn, http_server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, handler):
        self.accepted = 0
        self.requests_seen = 0
        self.close_next = False
        self.fail_once = False
        super().__init__(("127.0.0.1", 0), handler)

    def get_request(self):
        sock, addr = super().get_request()
        self.accepted += 1
        return sock, addr


class _Handler(http_server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, ctype="application/json", extra=None, close=False):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        if close:
            self.send_header("Connection", "close")
            self.close_connection = True
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.server.requests_seen += 1
        if self.server.close_next:
            self.server.close_next = False
            self.close_connection = True
            return
        if self.path == "/ok":
            self._send(200, json.dumps({"n": self.server.requests_seen}))
        elif self.path == "/gzip":
            raw = gzip.compress(json.dumps({"gz": True}).encode("utf-8"))
            self._send(200, raw, extra={"Content-Encoding": "gzip"})
        elif self.path == "/redir":
            self._send(302, b"", extra={"Location": "/ok"})
        elif self.path == "/loop":
            self._send(302, b"", extra={"Location": "/loop"})
        elif self.path == "/xhost":
            self._send(302, b"", extra={"Location": f"http://localhost:{self.server.server_address[1]}/ok"})
        elif self.path == "/cf":
            self._send(403, b"blocked", extra={"cf-mitigated": "challenge"})
        elif self.path == "/flaky":
            if self.server.fail_once:
                self.server.fail_once = False
                self._send(503, b"busy", extra={"Retry-After": "0"})
            else:
                self._send(200, json.dumps({"recovered": True}))
        else:
            self._send(404, b"not found")


class HttpKeepAlive(unittest.TestCase):
    def setUp(self):
        self._delay = dict(config.HOST_DELAY)
        config.HOST_DELAY["127.0.0.1"] = 0.05
        http.reset_throttle()
        self.srv = _KeepAliveServer(_Handler)
        self.port = self.srv.server_address[1]
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.port}"

    def tearDown(self):
        http.reset_throttle()
        self.srv.shutdown()
        self.srv.server_close()
        config.HOST_DELAY.clear(); config.HOST_DELAY.update(self._delay)

    def test_reuses_connection_and_recovers_from_stale_socket(self):
        r1 = http.get_json(self.base + "/ok")
        r2 = http.get_json(self.base + "/ok")
        self.assertEqual((r1["n"], r2["n"]), (1, 2))
        self.assertEqual(self.srv.accepted, 1)   # single TCP connection reused

        # Force the server to abruptly close the pooled socket on the next request
        self.srv.close_next = True
        r3 = http.get_json(self.base + "/ok")
        self.assertGreaterEqual(r3["n"], 3)
        self.assertEqual(self.srv.accepted, 2)   # seamlessly reconnected once

    def test_gzip_redirect_challenge_and_retry_over_keepalive(self):
        self.assertEqual(http.get_json(self.base + "/gzip"), {"gz": True})
        self.assertIn("n", http.get_json(self.base + "/redir"))
        with self.assertRaises(http.HttpError) as cm:
            http.fetch(self.base + "/cf", retries=1)
        self.assertIn("bot challenge", str(cm.exception))
        self.srv.fail_once = True
        with mock.patch("time.sleep"):
            self.assertEqual(http.get_json(self.base + "/flaky", retries=2), {"recovered": True})

    def test_cross_host_redirect_does_not_rehit_origin_and_loop_raises(self):
        before = self.srv.requests_seen
        res = http.get_json(self.base + "/xhost", retries=1)
        self.assertIn("n", res)
        # Exactly 2 hits total: /xhost once on 127.0.0.1, then /ok once on localhost (NOT /xhost twice)
        self.assertEqual(self.srv.requests_seen - before, 2)
        with self.assertRaises(http.HttpError) as cm:
            http.fetch(self.base + "/loop", retries=1)
        self.assertEqual(cm.exception.status, 302)


class StaggeredRefresh(unittest.TestCase):
    def test_refresh_windows_are_deterministic_and_spread(self):
        ws = [collectors.refresh_window(f"yeswehack:prog-{i}") for i in range(40)]
        self.assertEqual(ws[0], collectors.refresh_window("yeswehack:prog-0"))
        self.assertTrue(all(0.75 * config.DETAIL_REFRESH_SECONDS <= w <= 1.50 * config.DETAIL_REFRESH_SECONDS for w in ws))
        self.assertGreater(max(ws) - min(ws), 0.4 * config.DETAIL_REFRESH_SECONDS)

    def test_marker_change_triggers_immediately(self):
        now = config.iso()
        existing = {"p:a": {"has_targets": True, "detail_marker": "v1", "detail_fetched_at": now}}
        self.assertFalse(collectors.need_detail(existing, "p:a", "v1"))
        self.assertTrue(collectors.need_detail(existing, "p:a", "v2"))
        self.assertTrue(collectors.need_detail({}, "p:a", "v1"))


class HackerOneCaching(unittest.TestCase):
    def _listing_payload(self, updated_at="2026-10-01T00:00:00Z", has_next=True, cursor="c1"):
        return {
            "data": {"teams": {"edges": [{"node": {
                "handle": "mega", "name": "Mega", "submission_state": "open", "offers_bounties": True,
                "structured_scopes": {
                    "pageInfo": {"hasNextPage": has_next, "endCursor": cursor},
                    "edges": [{"node": {"asset_type": "URL", "asset_identifier": "a.mega.test", "eligible_for_bounty": True, "eligible_for_submission": True, "max_severity": "high", "updated_at": updated_at}}],
                },
            }}]}}
        }

    def test_unchanged_large_program_skips_extra_pages_and_keeps_stored_scope(self):
        progs = hackerone.parse_listing(self._listing_payload())
        marker = progs[0]["detail_marker"]
        self.assertTrue(marker.startswith("s1:"))
        existing = {"hackerone:mega": {"has_targets": True, "detail_marker": marker, "detail_fetched_at": config.iso()}}
        calls = []
        hackerone.finish_scopes(progs, lambda m: None, more=lambda h, c, l: calls.append(h) or [{"identifier": "b.mega.test"}], existing=existing)
        self.assertEqual(calls, [])
        self.assertIsNone(progs[0]["targets"])   # stored scope kept untouched (not truncated to page 1)

    def test_changed_marker_or_expired_triggers_refetch(self):
        progs1 = hackerone.parse_listing(self._listing_payload(updated_at="2026-10-01T00:00:00Z"))
        progs2 = hackerone.parse_listing(self._listing_payload(updated_at="2026-10-02T00:00:00Z"))
        self.assertNotEqual(progs1[0]["detail_marker"], progs2[0]["detail_marker"])
        existing = {"hackerone:mega": {"has_targets": True, "detail_marker": progs1[0]["detail_marker"], "detail_fetched_at": config.iso()}}
        calls = []
        hackerone.finish_scopes(progs2, lambda m: None, more=lambda h, c, l: calls.append(h) or [{"identifier": "b.mega.test"}], existing=existing)
        self.assertEqual(calls, ["mega"])
        self.assertEqual([t["identifier"] for t in progs2[0]["targets"]], ["a.mega.test", "b.mega.test"])

        # Expired detail_fetched_at also refetches even with identical marker
        old_ts = config.iso(config.utcnow() - dt.timedelta(days=3))
        progs3 = hackerone.parse_listing(self._listing_payload(updated_at="2026-10-01T00:00:00Z"))
        existing_old = {"hackerone:mega": {"has_targets": True, "detail_marker": progs1[0]["detail_marker"], "detail_fetched_at": old_ts}}
        calls.clear()
        hackerone.finish_scopes(progs3, lambda m: None, more=lambda h, c, l: calls.append(h) or [{"identifier": "b.mega.test"}], existing=existing_old)
        self.assertEqual(calls, ["mega"])

    def test_small_program_always_keeps_live_page1_targets(self):
        progs = hackerone.parse_listing(self._listing_payload(has_next=False, cursor=None))
        existing = {"hackerone:mega": {"has_targets": True, "detail_marker": progs[0]["detail_marker"], "detail_fetched_at": config.iso()}}
        hackerone.finish_scopes(progs, lambda m: None, more=lambda h, c, l: self.fail("should not page"), existing=existing)
        self.assertEqual([t["identifier"] for t in progs[0]["targets"]], ["a.mega.test"])


class ParallelSyncAndBatchUpdates(unittest.TestCase):
    def setUp(self):
        helpers.temp_db()
        self.con = db.connect()
        self.addCleanup(self.con.close)

    def test_platforms_and_repo_poll_run_concurrently(self):
        # Seed a tracked repo so repo prefetch overlaps with platform collection
        helpers.apply(self.con, [helpers.program("p1:a", [helpers.target("https://github.com/acme/app", hint_type="source code")], platform="P1")], platform="P1")
        def make_collector(plat, pid, targets):
            def fn(existing, log):
                time.sleep(0.25)
                return {"platform": plat, "programs": [helpers.program(pid, targets, platform=plat)], "complete": True}
            return fn
        reg = {
            "P1": make_collector("P1", "p1:a", [helpers.target("https://github.com/acme/app", hint_type="source code"), helpers.target("p1.example")]),
            "P2": make_collector("P2", "p2:b", [helpers.target("p2.example")]),
            "P3": make_collector("P3", "p3:c", [helpers.target("p3.example")]),
        }
        def slow_ls_remote(url, timeout=None):
            time.sleep(0.25)
            return "main", "a" * 40
        t0 = time.monotonic()
        with mock.patch.object(sync, "load_all", lambda: reg), \
             mock.patch.object(repowatch, "ls_remote", slow_ls_remote), \
             mock.patch.object(repowatch, "classify_new_pushes", lambda con, log=print, limit=200: 0):
            st = sync.run(log=lambda m: None, repo_poll=True, con=self.con)
        elapsed = time.monotonic() - t0
        # 4 tasks * 0.25s sequentially would be >= 1.0s; in parallel should finish well under 0.75s
        self.assertLess(elapsed, 0.75, f"expected parallel sync, took {elapsed:.2f}s")
        self.assertEqual(st["P1"]["programs"], 1)
        self.assertEqual(st["P2"]["programs"], 1)
        self.assertEqual(st["P3"]["programs"], 1)
        self.assertEqual(st["repos"]["polled"], 1)

    def test_unchanged_targets_batch_last_seen_and_metadata_updates_still_apply(self):
        t1 = helpers.target("a.example"); t1["metadata"] = {"k": 1}; t1["source_url"] = "https://x/1"
        t2 = helpers.target("b.example"); t2["metadata"] = {"k": 2}; t2["source_url"] = "https://x/2"
        helpers.apply(self.con, [helpers.program("t:p", [t1, t2])])
        old_seen = {r["identifier"]: r["last_seen"] for r in self.con.execute("SELECT identifier, last_seen FROM targets")}
        t2_mod = helpers.target("b.example"); t2_mod["metadata"] = {"k": 99}; t2_mod["source_url"] = "https://x/2"
        sync.apply_targets(self.con, "t:p", [t1, t2_mod], "2099-01-01T00:00:00Z", "T")
        rows = {r["identifier"]: dict(r) for r in self.con.execute("SELECT identifier, last_seen, metadata FROM targets")}
        self.assertEqual(rows["a.example"]["last_seen"], "2099-01-01T00:00:00Z")
        self.assertNotEqual(old_seen["a.example"], rows["a.example"]["last_seen"])
        self.assertEqual(json.loads(rows["b.example"]["metadata"]), {"k": 99})


class RepoWatchFastPaths(unittest.TestCase):
    def test_github_graphql_batch_and_fallback(self):
        sha = "a" * 40
        repos = [
            {"id": 1, "provider": "github", "provider_host": "github.com", "full_name": "org/good", "url": "https://github.com/org/good"},
            {"id": 2, "provider": "github", "provider_host": "github.com", "full_name": "org/missing", "url": "https://github.com/org/missing"},
        ]
        body = json.dumps({"data": {"r0": {"defaultBranchRef": {"name": "main", "target": {"oid": sha}}}, "r1": None}}).encode("utf-8")
        class _Resp(io.BytesIO):
            def __enter__(self): return self
            def __exit__(self, *a): return False
        with mock.patch("urllib.request.urlopen", return_value=_Resp(body)):
            res = repowatch._github_batch_heads(repos, "tok", lambda m: None)
        self.assertEqual(res, {1: (("main", sha), None)})   # missing repo omitted for ls_remote fallback

    def test_gitlab_head_handles_nested_subgroups(self):
        sha = "b" * 40
        urls = []
        class _Resp(io.BytesIO):
            def __enter__(self): return self
            def __exit__(self, *a): return False
        def fake_open(req, timeout=None):
            urls.append(req.full_url)
            if "/repository/branches/" in req.full_url:
                return _Resp(json.dumps({"commit": {"id": sha}}).encode("utf-8"))
            return _Resp(json.dumps({"default_branch": "main"}).encode("utf-8"))
        with mock.patch("urllib.request.urlopen", side_effect=fake_open):
            res = repowatch._gitlab_head("gitlab.com", "gitlab-org/opstrace/opstrace")
        self.assertEqual(res, ("main", sha))
        self.assertIn("gitlab-org%2Fopstrace%2Fopstrace", urls[0])

    def test_classify_new_pushes_fetches_token_once(self):
        helpers.temp_db()
        con = db.connect(); self.addCleanup(con.close)
        helpers.apply(con, [helpers.program("t:p", [helpers.target("https://github.com/org/r1", hint_type="source code"),
                                                    helpers.target("https://github.com/org/r2", hint_type="source code")])])
        rids = [r[0] for r in con.execute("SELECT id FROM repos ORDER BY id")]
        for rid in rids:
            con.execute("INSERT INTO repo_changes(repo_id, event_type, source, ref_name, before_sha, after_sha, observed_at) VALUES(?,?,?,?,?,?,?)",
                        (rid, "push", "poll", "main", "1" * 40, "2" * 40, config.iso()))
        con.commit()
        tok_calls = []
        with mock.patch.object(repowatch, "_github_token", side_effect=lambda: tok_calls.append(1) or "ghp_test"), \
             mock.patch.object(repowatch, "changed_files", return_value=["src/app.py"]):
            done = repowatch.classify_new_pushes(con, lambda m: None)
        self.assertEqual(done, 2)
        self.assertEqual(len(tok_calls), 1)   # fetched once, not per push
        kinds = [r[0] for r in con.execute("SELECT push_kind FROM repo_changes")]
        self.assertEqual(kinds, ["code", "code"])


class BtdIndexedLookup(unittest.TestCase):
    def test_bugcrowd_and_intigriti_accept_indexed_dicts(self):
        bc = [{"url": "https://bugcrowd.com/engagements/acme", "targets": {"in_scope": [{"uri": "a.acme.test", "type": "website"}], "out_of_scope": []}}]
        self.assertEqual(bugcrowd.parse_btd(bugcrowd._index_btd(bc), "acme")[0]["identifier"], "a.acme.test")
        ig = [{"company_handle": "co", "handle": "h", "url": "https://app.intigriti.com/programs/co/h/detail",
               "targets": {"in_scope": [{"endpoint": "b.co.test", "type": "url"}], "out_of_scope": []}}]
        self.assertEqual(intigriti.parse_scope({("co", "h"): ig[0]}, ("co", "h"))[0]["identifier"], "b.co.test")


if __name__ == "__main__":
    unittest.main()
