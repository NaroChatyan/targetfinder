"""Collectors must not lose data or hide failures."""
import contextlib, io, json, os, tempfile, unittest, urllib.error
from email.message import Message
from unittest import mock
from tests import helpers

from targetfinder import collectors, config, db, http, queries, snapshot, sync
from targetfinder.collectors import hackenproof, hackerone, sherlock

quiet = lambda m: None
TIMEOUT = {"data": None, "errors": [{"message": "Timeout on StructuredScope.max_severity"}]}


def scopes_payload(ident, cursor=None):
    node = {"asset_type": "URL", "asset_identifier": ident, "eligible_for_submission": True, "eligible_for_bounty": True, "max_severity": "high"}
    return {"data": {"team": {"structured_scopes": {"pageInfo": {"hasNextPage": cursor is not None, "endCursor": cursor}, "edges": [{"node": node}]}}}}


class HackerOneGraphQL(unittest.TestCase):
    """A partial page must never be stored as the full scope."""
    def _more(self, answers):
        with mock.patch.object(http, "post_json", side_effect=answers) as post:
            return hackerone._more_scopes("big", "c0", quiet), post

    def test_scope_page_with_errors_is_not_accepted(self):
        partial = {**scopes_payload("a.test"), "errors": [{"message": "boom"}]}
        with self.assertRaises(RuntimeError):
            self._more([partial])

    def test_scope_page_timeout_is_retried_smaller(self):
        out, post = self._more([TIMEOUT, scopes_payload("a.test")])
        self.assertEqual([t["identifier"] for t in out], ["a.test"])
        first, second = (c.args[1]["variables"]["first"] for c in post.call_args_list)
        self.assertLess(second, first)

    def test_scope_paging_that_never_ends_is_an_error(self):
        with mock.patch.object(hackerone, "MAX_SCOPE_PAGES", 2), self.assertRaises(RuntimeError):
            self._more([scopes_payload("a.test", "c1"), scopes_payload("b.test", "c2")])

    def test_directory_page_shrinks_on_timeout_only(self):
        good = {"data": {"teams": {"edges": []}}}
        with mock.patch.object(http, "post_json", side_effect=[TIMEOUT, good]) as post:
            self.assertEqual(hackerone._page(None), good)
            self.assertEqual(post.call_count, 2)
        with mock.patch.object(http, "post_json", side_effect=[{"errors": [{"message": "denied"}]}]) as post:
            with self.assertRaises(RuntimeError): hackerone._page(None)
            self.assertEqual(post.call_count, 1)


class HackenProofBrokenPage(unittest.TestCase):
    """A broken page must fail the run, not delist programs."""
    def test_page_without_payload_raises(self):
        with self.assertRaises(RuntimeError):
            hackenproof.listing_page("<html><title>Just a moment...</title></html>")

    def test_collect_fails_when_a_later_page_is_broken(self):
        first = {"data": {"programs-api-bounty": {"programs": [{"slug": "a", "state": "published"}], "next_page": 2}}}
        with mock.patch.object(http, "get_text", side_effect=["one", "two"]), mock.patch.object(hackenproof, "nuxt_data", side_effect=lambda h: first if h == "one" else None):
            with self.assertRaises(RuntimeError): hackenproof.collect({}, quiet)


class BotChallenge(unittest.TestCase):
    def test_error_names_the_challenge(self):
        h = Message(); h["cf-mitigated"] = "challenge"
        err = urllib.error.HTTPError("https://x.test/", 403, "Forbidden", h, io.BytesIO(b""))
        with mock.patch("urllib.request.urlopen", side_effect=err), self.assertRaises(http.HttpError) as cm:
            http.fetch("https://x.test/")
        self.assertIn("bot challenge", str(cm.exception)); self.assertEqual(cm.exception.status, 403)


class DbCase(unittest.TestCase):
    def setUp(self):
        helpers.temp_db()
        self.con = db.connect(); self.addCleanup(self.con.close)

    def count(self, sql, *args):
        return self.con.execute(sql, args).fetchone()[0]


class SyncOutcome(DbCase):
    def run_sync(self, registry, **kw):
        with mock.patch.object(sync, "load_all", lambda: registry):
            return sync.run(log=quiet, repo_poll=False, con=self.con, **kw)

    def last_status(self):
        return self.con.execute("SELECT status FROM sync_runs ORDER BY id DESC LIMIT 1").fetchone()[0]

    @staticmethod
    def good(existing, log):
        return {"programs": [helpers.program("testplat:a", [helpers.target("a.test")])], "complete": True}

    @staticmethod
    def empty(existing, log):
        return {"programs": [], "complete": True}

    def test_zero_programs_is_a_failure(self):
        st = self.run_sync({"TestPlat": self.empty})
        self.assertIn("error", st["TestPlat"])
        self.assertEqual(self.count("SELECT ok FROM collector_runs ORDER BY id DESC LIMIT 1"), 0)

    def test_run_status_reflects_failures(self):
        for registry, want in (({"A": self.good}, "ok"), ({"A": self.good, "B": self.empty}, "partial"), ({"B": self.empty}, "failed")):
            self.run_sync(registry); self.assertEqual(self.last_status(), want)

    def test_platform_names_ignore_case_and_reject_unknown(self):
        self.assertIn("TestPlat", self.run_sync({"TestPlat": self.good}, platforms=["testplat"]))
        with self.assertRaises(ValueError): self.run_sync({"TestPlat": self.good}, platforms=["nope"])

    def test_cli_exit_codes(self):
        from targetfinder import cli
        def code(argv, registry):
            with mock.patch.object(sync, "load_all", lambda: registry), contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                return cli.main(argv)
        self.assertEqual(code(["sync", "--no-repos", "--platforms", "nope"], {"A": self.good}), cli.EXIT_USAGE)
        self.assertEqual(code(["sync", "--no-repos", "--json"], {"B": self.empty}), cli.EXIT_FAILURE)


class SherlockRenumbering(DbCase):
    """Old 56 is new 45; old 11 and new 11 are different programs."""
    def setUp(self):
        super().setUp()
        helpers.apply(self.con, [self.old("56", "Usual Labs", "old.test"), self.old("11", "Napier", "napier.test")], platform="Sherlock")
        self.con.execute("INSERT INTO watchlist(program_id, added_at) VALUES('sherlock:56', ?)", (config.iso(),)); self.con.commit()
        self.con.execute("DELETE FROM program_events"); self.con.commit()

    @staticmethod
    def old(handle, name, ident):
        return helpers.program(f"sherlock:{handle}", [helpers.target(ident)], platform="Sherlock", name=name)

    def test_history_follows_the_program(self):
        existing = sync.load_existing(self.con, "Sherlock")
        new = [helpers.program("sherlock:bounty-45", [helpers.target("new.test")], platform="Sherlock", name="Usual Labs"),
               helpers.program("sherlock:bounty-11", [helpers.target("aero.test")], platform="Sherlock", name="Aero")]
        renames = sherlock.renumbered(existing, new)
        self.assertEqual(renames, {"sherlock:56": "sherlock:bounty-45"})
        sync.apply_platform(self.con, "Sherlock", {"programs": new, "complete": True, "renames": renames}, quiet)
        self.assertEqual(self.count("SELECT COUNT(*) FROM programs WHERE id='sherlock:56'"), 0)
        self.assertEqual(self.count("SELECT handle FROM programs WHERE id='sherlock:bounty-45'"), "bounty-45")
        self.assertEqual(self.count("SELECT program_id FROM watchlist"), "sherlock:bounty-45")
        self.assertEqual(self.count("SELECT program_id FROM targets WHERE identifier='old.test'"), "sherlock:bounty-45")
        self.assertEqual(self.count("SELECT name FROM programs WHERE id='sherlock:11'"), "Napier")   # not overwritten by Aero
        events = {(r["program_id"], r["change_type"]) for r in self.con.execute("SELECT * FROM program_events")}
        self.assertEqual(events, {("sherlock:11", "left_listing"), ("sherlock:bounty-11", "first_seen")})
        self.assertEqual(self.count("SELECT COUNT(*) FROM target_changes WHERE program_id='sherlock:bounty-45'"), 0)

    def test_second_run_renames_nothing(self):
        new = [helpers.program("sherlock:bounty-45", None, platform="Sherlock", name="Usual Labs")]
        for want in ({"sherlock:56": "sherlock:bounty-45"}, {}):
            renames = sherlock.renumbered(sync.load_existing(self.con, "Sherlock"), new)
            self.assertEqual(renames, want)
            sync.apply_platform(self.con, "Sherlock", {"programs": new, "complete": True, "renames": renames}, quiet)

    def test_ambiguous_titles_are_left_alone(self):
        new = [helpers.program(f"sherlock:bounty-{n}", None, platform="Sherlock", name="Usual Labs") for n in (45, 46)]
        self.assertEqual(sherlock.renumbered(sync.load_existing(self.con, "Sherlock"), new), {})


class SnapshotHealth(DbCase):
    def test_last_success_survives_a_later_failure(self):
        for at, ok, err in (("2026-12-01T00:00:00Z", 1, None), ("2026-12-02T00:00:00Z", 0, "boom")):
            self.con.execute("INSERT INTO collector_runs(platform, started_at, finished_at, ok, programs, error) VALUES('TestPlat',?,?,?,0,?)", (at, at, ok, err))
        out = tempfile.mkdtemp(prefix="tf-snap-")
        snapshot.export_snapshot(self.con, out)
        helpers.temp_db(); fresh = db.connect(); self.addCleanup(fresh.close)
        snapshot.import_snapshot(fresh, out)
        h = queries.collector_health(fresh)["TestPlat"]
        self.assertEqual((h["last_ok_at"], h["last_error"]), ("2026-12-01T00:00:00Z", "boom"))


class HistoryPaging(DbCase):
    """Events and pushes share one timeline; paging must not repeat or skip rows."""
    def setUp(self):
        super().setUp()
        helpers.apply(self.con, [helpers.program("testplat:a", [helpers.target("https://github.com/acme/app", hint_type="source code")])])
        self.con.execute("DELETE FROM program_events")
        rid = self.count("SELECT id FROM repos")
        for i in range(7):
            at = f"2026-12-{i // 2 + 1:02d}T00:00:00Z"   # some rows share a timestamp
            self.con.execute("INSERT INTO program_events(program_id, observed_at, change_type, category) VALUES('testplat:a',?,'paused','status')", (at,))
            self.con.execute("INSERT INTO repo_changes(repo_id, before_sha, after_sha, observed_at) VALUES(?,?,?,?)", (rid, "a" * 40, f"{i:040d}", at))
        self.con.commit()

    def pages(self, **kw):
        from targetfinder import activity
        rows, offset = [], 0
        for _ in range(20):
            res = activity.history_changes(self.con, limit=3, offset=offset, **kw)
            rows += res["items"]
            if not res["page"]["next_cursor"]: return rows, res["page"]["total"]
            offset = int(res["page"]["next_cursor"])
        self.fail("paging never ends")

    def test_every_row_once_in_order(self):
        for category, want in ((None, 14), ("status", 7), ("repositories", 7)):
            with self.subTest(category):
                rows, total = self.pages(category=category)
                self.assertEqual((len(rows), len({r["id"] for r in rows}), total), (want, want, want))
                self.assertEqual([r["at"] for r in rows], sorted((r["at"] for r in rows), reverse=True))


class ApiBody(unittest.TestCase):
    def test_non_object_body_is_a_bad_request(self):
        helpers.temp_db()
        srv, base = helpers.start_api(); self.addCleanup(srv.server_close); self.addCleanup(srv.shutdown)
        self.assertEqual(helpers.http(base, "/api/targets/export", [])[0], 400)


if __name__ == "__main__":
    unittest.main()
