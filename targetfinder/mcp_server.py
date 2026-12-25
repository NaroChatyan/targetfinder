"""Dependency-free MCP server (stdio, JSON-RPC 2.0, newline-delimited) over the local database. Tools are listed in docs/API.md."""
import sys, json, traceback, datetime as dt
from . import db, config, queries, activity, model
from .queries import CHANGE_TYPES, COMPETITION, SCORE_LABELS, TIERS

PROTOCOL = "2024-11-05"
GUIDE = {
    "overview": "TargetFinder tracks public bug-bounty programs, their scope, scope changes, source-repository pushes and activity in a local SQLite database. No network calls are made by these tools.",
    "start_here": ["find_programs (filters: platforms, tags, free_submission_only, competition, min_bounty, wildcard_only, kind, recent_scope_days)", "get_program (id, handle or unambiguous name)",
                   "program_brief (one-screen summary)", "list_targets (scope of one program with scores)", "recent_target_changes (added/readded/updated/removed; after_id cursor for polling)",
                   "recent_repo_pushes (source pushes with compare links)", "leads (top/hot/solid/possible)", "rankings (scope/rewards/updates/status/payouts/response/all)",
                   "find_program_by_target (reverse lookup)", "watchlist_new_targets (new in-scope targets for a list of programs)", "run_sweep (the standing report)"],
    "ids": "Program ids are <platform-slug>:<handle>, e.g. hackerone:gitlab, bugcrowd:engagements/example, sherlock:bounty-45.",
    "filters": {"platforms": "platform names (HackerOne, Bugcrowd, Intigriti, YesWeHack, HackenProof, Sherlock, Immunefi when enabled)", "tags": "scope/language tags: domain, wildcard, api, mobile, source code, smart contract, solidity, rust, ...",
                "free_submission_only": "drop programs with a paid submission fee or deposit", "competition": "low|medium|high|unknown (heuristic, docs/SCORING.md)", "type": "added|readded|updated|removed"},
    "cursors": "recent_target_changes and recent_repo_pushes accept after_id (oldest-first) and return page.next_after_id; persist it between polls.",
    "scores": "score.value/label (top/strong/promising/normal) and competition.level are heuristics derived from public counts; always confirm scope on the program page.",
}

def _tool(name, title, desc, props=None, required=None, read_only=True):
    return {"name": name, "title": title, "description": desc, "inputSchema": {"type": "object", "properties": props or {}, "required": required or [], "additionalProperties": False},
            "annotations": {"readOnlyHint": read_only, "destructiveHint": False, "idempotentHint": read_only, "openWorldHint": False}}

def _p(kind, desc, enum=None):
    return {"type": kind, "description": desc, **({"enum": list(enum)} if enum else {})}

S = lambda d, enum=None: _p("string", d, enum)
I = lambda d: _p("integer", d)
B = lambda d: _p("boolean", d)
A = lambda d: {"type": "array", "items": {"type": "string"}, "description": d}

# parameters several tools share
PROGRAM = S("Program id such as hackerone:gitlab, or a handle or name if only one program matches")
PLATFORMS = A("Only these platforms, e.g. HackerOne, Bugcrowd. Case-insensitive")
TAGS = A("Match any of these lowercase scope tags, e.g. api, mobile, wildcard. list_filters has them all")
FREE = B("Leave out programs that charge a fee or deposit per report. Default false")
SINCE = S("Only what was recorded at or after this UTC time, e.g. 2026-12-01T00:00:00Z")
PAGE = I("Page number, from 1")
AFTER = I("Return rows with a higher id than this, oldest first. Start at 0, then pass page.next_after_id. Overrides page")
OUT_OF_SCOPE = B("Also return out-of-scope targets. Default false")
INELIGIBLE = B("Also return targets that pay no bounty. Default false")
COMPACT = B("Short rows. Default true; false returns every field")
MIN_SCORE = I("Minimum target score, 0-100")

TOOLS = [
    _tool("guide", "How to use TargetFinder",
          "Explain which TargetFinder tool fits which question, plus the program id format, filter words and how polling works. Call it once if you don't know this server; skip it if you already know which tool you need. "
          "Returns fixed help text. For the filter values in the current data use list_filters, and for data freshness use status."),
    _tool("status", "Data freshness and collector health",
          "Show how fresh the local data is: row counts, the last sync, and each platform's last successful collection and latest error. Check it before trusting \"nothing new\" or when results look old. "
          "A platform is stale after 6 hours without a successful run; its older data is still served. This only reports: new data comes from running `targetfinder sync` outside MCP. For what changed, use recent_target_changes."),
    _tool("find_programs", "Find programs by criteria",
          "Find active bug bounty programs that match your own criteria, such as platform, reward, fee, competition or recent scope changes. Use leads for a ready-made ranking, find_program_by_target if you start from a domain or repo, and get_program if you know the program. "
          "All filters must match. Returns short program records and `total`; there is no paging, so raise limit or narrow the filters when total is larger. Paused programs are left out.",
          {"search": S("Text in the program name, handle, platform or any of its targets"), "platforms": PLATFORMS, "tags": TAGS, "free_submission_only": FREE, "competition": A("Any of low, medium, high, unknown. A heuristic from public counts"),
           "min_bounty": _p("number", "Lowest acceptable maximum bounty, in the program's own currency (not converted)"), "wildcard_only": B("Only programs with a wildcard target. Default false"),
           "kind": S("bounty pays, vdp does not, contest is time-limited", ["bounty", "vdp", "contest"]), "recent_scope_days": I("Only programs whose scope changed in the last N days"),
           "sort": S("Default updated. All are highest or newest first, except name", ["name", "updated", "added", "bounty", "targets"]), "limit": I("Most programs to return. Default 50"), "full": B("Add payouts and activity to each program. Default false; much longer")}),
    _tool("get_program", "Full program record",
          "Get everything stored about one program: rewards, fee, competition, scope counts, activity and payouts. Use it when you need every field; program_brief is shorter and adds sample targets, and list_targets returns the scope itself. "
          "Also finds paused and delisted programs, so check `status`. If the name is unknown or ambiguous you get an error with up to 5 candidate ids to retry with.",
          {"program_id": PROGRAM}, ["program_id"]),
    _tool("program_brief", "One-screen program summary",
          "Summarize one program to help decide whether to hunt on it: rewards, fee, competition, recent activity, payouts and up to 10 bounty-eligible targets. Start here for \"is this worth my time?\". Use get_program for every field and list_targets for the whole scope. "
          "`eligible_total` says how many eligible targets exist beyond the sample. An unknown or ambiguous name returns an error with candidate ids.",
          {"program_id": PROGRAM}, ["program_id"]),
    _tool("list_targets", "Scope of one program",
          "List the current scope of one program, with a score for each eligible target. Use search_targets to look across programs, and recent_target_changes for what was added or removed. "
          "Out-of-scope entries are included by default, so check `in_scope` or set eligibility to eligible before suggesting anything to test. In-scope rows come first, newest first. Page with offset while page.has_more is true.",
          {"program_id": PROGRAM, "eligibility": S("eligible = in scope and paid; ineligible = the rest. Default all", ["all", "eligible", "ineligible"]), "type": S("One exact target type, e.g. domain, api, source code. page.target_types lists those present"),
           "search": S("Text in the target identifier or name"), "min_score": MIN_SCORE, "label": S("Score band: top 85+, strong 70+, promising 50+, normal below", SCORE_LABELS), "competition": S("Competition level of the target", COMPETITION),
           "limit": I("Rows to return. Default 100, max 500"), "offset": I("Rows to skip. Default 0"), "compact": COMPACT}, ["program_id"]),
    _tool("search_targets", "Search targets everywhere",
          "Search current targets across all programs by text, platform or tag, e.g. every GraphQL API in scope. To learn who owns one specific asset use find_program_by_target; for a single program's scope use list_targets. "
          "Returns only in-scope, bounty-eligible targets unless you ask for more, newest first, each with its program. Without q it returns everything the other filters allow.",
          {"q": S("Text to look for, e.g. graphql or example.com"), "match_mode": S("contains (default); exact; suffix for a domain and its subdomains; wildcard to use * in q", ["contains", "exact", "suffix", "wildcard"]), "platforms": PLATFORMS, "tags": TAGS,
           "include_out_of_scope": OUT_OF_SCOPE, "include_ineligible": INELIGIBLE, "page": PAGE, "page_size": I("Rows per page. Default 50, max 500")}),
    _tool("find_program_by_target", "Who lists this asset?",
          "Find which programs list a given domain, URL, repository or contract. Use it when you start from an asset; use search_targets to browse by keyword. "
          "Tries an exact match, then subdomains, then any text match, and returns the first that hits (up to 50 rows) with `match_mode` saying which. Out-of-scope entries are included, so check `in_scope`. "
          "Parent wildcards are not checked: if api.example.com finds nothing, try example.com. No match is not proof that an asset is out of scope.",
          {"target": S("The asset, e.g. api.example.com or https://github.com/org/repo. A leading *. is ignored"), "platforms": PLATFORMS}, ["target"]),
    _tool("recent_target_changes", "Recent scope changes",
          "List targets that were added, re-added, updated or removed, across all programs or in one. Use it for \"what's new in scope?\". Use watchlist_new_targets to check several programs at once, recent_repo_pushes for code changes, and program_history for reward, fee and status changes. "
          "Newest first by page, or pass after_id to poll without missing or repeating rows. Removals, out-of-scope and unpaid targets are left out by default. min_score and competition apply after paging, so a page can come back short.",
          {"type": S("One kind of change. Default: added, readded and updated", CHANGE_TYPES), "platforms": PLATFORMS, "tags": TAGS, "search": S("Text in the target or program name"), "include_removed": B("Add removals when type is not set. Default false"),
           "include_ineligible": INELIGIBLE, "include_out_of_scope": OUT_OF_SCOPE, "min_score": MIN_SCORE, "competition": S("Competition level of the target", COMPETITION), "free_submission_only": FREE, "since": SINCE, "program_id": S("Exact program id, e.g. hackerone:gitlab. Names are not resolved here"),
           "page": PAGE, "page_size": I("Rows per page. Default 50, max 100"), "after_id": AFTER, "compact": COMPACT}),
    _tool("recent_repo_pushes", "Recent pushes to in-scope repos",
          "List pushes to the default branch of in-scope source repositories, each with a compare link and the programs that list the repo. Use it to find fresh code to review; use recent_target_changes for scope changes. "
          "Returns links and changed file names, not code. Pushes are noticed at sync time, so several commits can appear as one push. Newest first by page, or pass after_id to poll.",
          {"search": S("Text in the repo, branch, program or target name"), "platforms": PLATFORMS, "tags": TAGS, "free_submission_only": FREE, "kinds": A("Any of code, docs, deps, ci, tests, mixed, unknown. code and mixed are the ones worth reviewing"),
           "include_targets": B("Add the matching scope entries to each push. Default false"), "since": SINCE, "program_id": S("Exact program id, e.g. hackerone:gitlab. Names are not resolved here"), "page": PAGE, "page_size": I("Rows per page. Default 50, max 100"), "after_id": AFTER}),
    _tool("leads", "Programs worth hunting now",
          "Rank active programs worth hunting now by freshness, competition and reward, one tier at a time. Use it for \"where should I start?\". Use find_programs to filter by your own criteria and rankings to compare one measure, such as payouts. "
          "Start with top, then hot and solid; top can be empty. Best score first, with the reasons in `lead`. Scores are a heuristic from public data, not a chance of finding a bug.",
          {"tier": S("top: score 78+ and at most 30 days old; hot: 70+; solid: 40+; possible: 20+", TIERS), "platforms": PLATFORMS, "tags": TAGS, "search": S("Text in the program name, handle or platform"), "free_submission_only": FREE,
           "page": PAGE, "page_size": I("Programs per page. Default 25, max 100")}, ["tier"]),
    _tool("rankings", "Rank programs by one measure",
          "Rank programs by one measured activity, such as scope growth, reward changes, payouts or response time. Use it for \"who paid most this month?\" or \"who replies fastest?\"; use leads for an overall recommendation and program_payouts for one program. "
          "Only programs with data for that view appear, and few platforms publish payouts or response times. An unsupported period or sort returns an error listing the valid ones. Page with cursor.",
          {"view": S("scope, rewards, updates and status rank changes; payouts and response rank platform-published figures; all counts every event", activity.VIEWS),
           "period": S("response: 90d. payouts: 24h (default), 7d, 30d, 90d, all. Others: 7d (default), 30d, 90d"),
           "sort": S("Optional; " + "; ".join(f"{k}: {', '.join(v['sorts'])}" for k, v in activity.VIEWS.items())), "direction": S("Default desc. Ignored by status and by first_response, which is always fastest first", ["asc", "desc"]),
           "limit": I("Programs per page. Default 25, max 100"), "platforms": PLATFORMS, "tags": TAGS, "kinds": A("Any of bounty, vdp, contest"), "labels": A("Any of " + ", ".join(activity.LABELS)), "cursor": S("page.next_cursor from the previous call")}, ["view"]),
    _tool("program_payouts", "Payouts of one program",
          "Show what one program has paid and how fast it responds: totals, amounts per period from 24h to all time, report counts and the payout history. Use it to judge whether a program really pays; use rankings with view payouts to compare programs. "
          "The figures come from the platform, and many programs publish none. A missing value means unknown, not zero. Unknown or ambiguous names return an error with candidate ids.",
          {"program_id": PROGRAM}, ["program_id"]),
    _tool("program_history", "Event timeline",
          "Show the timeline of a program: rewards, fees, status, scope and repository pushes, newest first with before and after values. Leave out program_id for all programs. "
          "Scope events only carry counts, so use recent_target_changes to see which targets changed. Nothing before `tracking_since` is known. "
          "Page with cursor. To poll for new pushes, recent_repo_pushes is the better fit.",
          {"program_id": PROGRAM, "category": S("One kind of event. program covers new, delisted, returned and edited programs", ["program", "scope", "rewards", "fees", "status", "repositories"]), "since": SINCE, "limit": I("Events to return. Default 50, max 200"),
           "cursor": S("page.next_cursor from the previous call")}),
    _tool("watchlist_new_targets", "New targets for chosen programs",
          "Check a list of programs for new in-scope targets since a given time. Use it for a regular check on programs you follow; use recent_target_changes for one program or for all of them. "
          "Returns one entry per program with a count, `has_new` and its latest changes, up to 100 and including updates. Unpaid targets count too. It uses only the ids you pass, not the watchlist saved with `targetfinder watch`. An unknown name gives an error for that entry only.",
          {"program_ids": A("Program ids, e.g. hackerone:gitlab, or names that match one program"), "since": S("UTC time, e.g. 2026-12-01T00:00:00Z. Default 7 days ago")}, ["program_ids"]),
    _tool("export_targets", "Export targets in bulk",
          "Export current targets from several programs as flat rows, ready for a file or another tool. Use list_targets to read one program's scope with scores, and search_targets to find targets by text. "
          "Capped at 500 rows with no paging: when page.has_more is true, export fewer programs at a time. Returns rows and saves no file. Only in-scope, bounty-eligible targets are included unless you ask for more.",
          {"program_ids": A("Exact program ids. When set, platforms, tags and tiers are ignored"), "platforms": PLATFORMS, "tags": TAGS, "tiers": A("Only programs in these lead tiers: top, hot, solid, possible"),
           "include_out_of_scope": OUT_OF_SCOPE, "include_ineligible": INELIGIBLE, "limit": I("Rows to return. Default and max 500")}),
    _tool("list_filters", "Available filter values",
          "List the filter values other tools accept: platforms, tags, languages, target types, lead tiers, score labels and ranking views. Use it before filtering by tag or type, or when a filter unexpectedly returns nothing. "
          "Platforms, tags, languages and types come from the current data; the rest are fixed. For help choosing a tool use guide."),
    _tool("run_sweep", "Build the sweep report",
          "Build the full sweep report as markdown: new programs, fee changes, scope changes, code pushes, your watchlist and rankings. Use it for a complete catch-up; for a single question recent_target_changes or leads is quicker and far shorter. "
          "It reads stored data and fetches nothing new. By default nothing is saved. With write=true it adds the report to today's file, saves the raw JSON and makes this the starting point of the next sweep.",
          {"since": S("Start of the window, UTC, e.g. 2026-12-01T00:00:00Z. Default: the last saved sweep, or 28 hours ago"), "write": B("Save the report and move the default start of the next sweep. Default false")}, read_only=False),
]

def _compact_program(p):
    return {k: p.get(k) for k in ("id", "name", "platform", "url", "kind", "status", "rewards", "submission_fee", "report_count", "competition", "tags", "scope_counts", "scope_activity", "first_seen_at", "updated_at")}

def _compact_target(t):
    sc = t.get("score") or {}
    return {"identifier": t["identifier"], "type": t["type"], "in_scope": t["in_scope"], "bounty_eligible": t["bounty_eligible"], "wildcard": t["wildcard"], "tags": t["tags"], "languages": t["languages"],
            "added_at": t["added_at"], "last_change": t.get("last_change"), "score": ({"value": sc.get("value"), "label": sc.get("label"), "summary": sc.get("summary")} if sc else None), "competition": t.get("competition")}

def _compact_change(r):
    p = r["program"]
    return {"id": r["id"], "type": r["type"], "at": r["at"], "program": {k: p.get(k) for k in ("id", "name", "platform", "rewards", "submission_fee", "competition")}, "target": _compact_target(r["target"]), "diff": r.get("diff")}

def _resolve(con, pid):
    prow = queries.program_row(con, pid)
    if prow is not None:
        return prow, None
    c = queries.resolve_program(con, pid, 5)
    if len(c) == 1:
        return queries.program_row(con, c[0]["id"]), None
    return None, {"error": "unknown or ambiguous program", "candidates": c}

def call(con, name, a):
    Q = queries
    a = a or {}
    if name == "guide":
        return {"guide": GUIDE, "tools": [t["name"] for t in TOOLS]}
    if name == "status":
        return Q.status(con)
    if name == "find_programs":
        res = Q.list_programs(con, a.get("platforms"), a.get("tags"), a.get("search"), None, 1, 5000, a.get("kind"), None, "active", False, bool(a.get("free_submission_only")), a.get("competition"), full=bool(a.get("full")))
        out = []
        since = config.iso(config.utcnow() - dt.timedelta(days=a["recent_scope_days"])) if a.get("recent_scope_days") else None
        for p in res["items"]:
            if a.get("min_bounty") and (p["rewards"]["max"] or 0) < a["min_bounty"]: continue
            if a.get("wildcard_only") and not p["scope_counts"]["wildcards"]: continue
            if since and not (p["scope_activity"]["last_change_at"] or "") >= since: continue
            out.append(p if a.get("full") else _compact_program(p))
        key = {"name": lambda p: (p["name"] or "").lower(), "updated": lambda p: p.get("updated_at") or "", "added": lambda p: p.get("first_seen_at") or "", "bounty": lambda p: p["rewards"]["max"] or 0, "targets": lambda p: p["scope_counts"]["in_scope"]}[a.get("sort") or "updated"]
        out.sort(key=key, reverse=(a.get("sort") or "updated") != "name")
        lim = a.get("limit") or 50
        return {"items": out[:lim], "total": len(out)}
    if name == "get_program":
        prow, err = _resolve(con, a["program_id"])
        return err or Q.get_program(con, prow["id"])
    if name == "program_brief":
        prow, err = _resolve(con, a["program_id"])
        if err: return err
        p = Q.get_program(con, prow["id"])
        tg = Q.program_targets(con, p["id"], "eligible", page_size=10)
        act = p["activity"]
        return {**_compact_program(p), "payouts": p["payouts"], "activity": {k: act.get(k) for k in ("last_changed_at", "changes_30d", "scope_added_30d", "scope_removed_30d", "labels")},
                "sample_eligible_targets": [_compact_target(t) for t in tg["items"]], "eligible_total": tg["page"]["total"]}
    if name == "list_targets":
        prow, err = _resolve(con, a["program_id"])
        if err: return err
        limit = min(500, a.get("limit") or 100); offset = a.get("offset") or 0
        res = Q.program_targets(con, prow["id"], a.get("eligibility") or "all", a.get("type"), a.get("search"), a.get("min_score"), a.get("label"), a.get("competition"), 1, 100000)
        rows = res["items"][offset:offset + limit]
        if a.get("compact", True): rows = [_compact_target(t) for t in rows]
        return {"program": res["program"], "items": rows, "page": {"total": res["page"]["total"], "offset": offset, "limit": limit, "has_more": offset + limit < res["page"]["total"], "target_types": res["page"]["target_types"]}}
    if name == "search_targets":
        return Q.search_targets(con, a.get("q"), a.get("match_mode") or "contains", a.get("platforms"), a.get("tags"), bool(a.get("include_out_of_scope")), bool(a.get("include_ineligible")), a.get("page") or 1, min(500, a.get("page_size") or 50))
    if name == "find_program_by_target":
        t = a["target"].strip()
        for mode in ("exact", "suffix", "contains"):
            res = Q.search_targets(con, t.lstrip("*."), mode, a.get("platforms"), None, True, True, 1, 50)
            if res["items"]: return {"match_mode": mode, **res}
        return {"match_mode": None, "items": [], "page": {"total": 0}}
    if name == "recent_target_changes":
        res = Q.target_changes(con, a.get("type"), bool(a.get("include_removed")), bool(a.get("include_ineligible")), bool(a.get("include_out_of_scope")), a.get("search"), a.get("platforms"), a.get("tags"),
                               a.get("min_score"), None, a.get("competition"), a.get("page") or 1, min(100, a.get("page_size") or 50), a.get("after_id"), bool(a.get("free_submission_only")), a.get("since"), a.get("program_id"))
        if a.get("compact", True): res["items"] = [_compact_change(r) for r in res["items"]]
        res.pop("facets", None); return res
    if name == "recent_repo_pushes":
        res = Q.repo_changes(con, a.get("search"), a.get("platforms"), a.get("tags"), bool(a.get("free_submission_only")), bool(a.get("include_targets")), a.get("page") or 1, min(100, a.get("page_size") or 50), a.get("after_id"), a.get("since"), a.get("kinds"), a.get("program_id"))
        if not a.get("include_targets"):
            for r in res["items"]: r.pop("targets", None)
        return res
    if name == "leads":
        res = Q.leads(con, a["tier"], a.get("platforms"), a.get("tags"), a.get("search"), a.get("page") or 1, min(100, a.get("page_size") or 25), free_submission_only=bool(a.get("free_submission_only")))
        res["items"] = [{**_compact_program(p), "lead": p["lead"]} for p in res["items"]]; return res
    if name == "rankings":
        res, err = activity.rankings(con, a["view"], a.get("period"), a.get("sort"), a.get("direction") or "desc", min(100, a.get("limit") or 25), a.get("platforms"), a.get("tags"), a.get("kinds"), a.get("labels"), int(a.get("cursor") or 0))
        return {"error": err} if err else res
    if name == "program_payouts":
        prow, err = _resolve(con, a["program_id"])
        return err or activity.program_payouts(con, prow)
    if name == "program_history":
        pid = None
        if a.get("program_id"):
            prow, err = _resolve(con, a["program_id"])
            if err: return err
            pid = prow["id"]
        return activity.history_changes(con, pid, min(200, a.get("limit") or 50), int(a.get("cursor") or 0), a.get("since"), a.get("category"))
    if name == "watchlist_new_targets":
        since = a.get("since") or config.iso(config.utcnow() - dt.timedelta(days=7))
        out = {}
        for pid in a.get("program_ids") or []:
            prow, err = _resolve(con, pid)
            if err: out[pid] = err; continue
            res = Q.target_changes(con, None, False, True, True, None, None, None, None, None, None, 1, 100, None, False, since, prow["id"])
            new = [r for r in res["items"] if r["type"] in ("added", "readded") and r["target"]["in_scope"]]
            out[prow["id"]] = {"new_in_scope_targets": len(new), "has_new": bool(new), "since": since, "changes": [_compact_change(r) for r in res["items"]]}
        return out
    if name == "export_targets":
        return Q.export_targets(con, a.get("program_ids"), a.get("platforms"), a.get("tags"), a.get("tiers"), bool(a.get("include_out_of_scope")), bool(a.get("include_ineligible")), "json", a.get("limit") or 500)
    if name == "list_filters":
        return {"platforms": [r[0] for r in con.execute("SELECT DISTINCT platform FROM programs ORDER BY 1")], "target_types": [r[0] for r in con.execute("SELECT DISTINCT target_type FROM targets WHERE is_active=1 ORDER BY 1")],
                "tags": [r[0] for r in con.execute("SELECT DISTINCT value FROM targets, json_each(targets.scope_tags) WHERE is_active=1 ORDER BY 1")], "languages": [r[0] for r in con.execute("SELECT DISTINCT value FROM targets, json_each(targets.language_tags) WHERE is_active=1 ORDER BY 1")],
                "change_types": list(Q.CHANGE_TYPES), "kinds": ["bounty", "vdp", "contest"], "competition": list(Q.COMPETITION), "tiers": list(Q.TIERS), "score_labels": list(Q.SCORE_LABELS), "views": list(activity.VIEWS)}
    if name == "run_sweep":
        from . import sweep
        text, raw = sweep.run(a.get("since"), None, write=bool(a.get("write")))
        return {"markdown": text}
    return {"error": f"unknown tool {name}"}

def main():
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception:
            continue
        mid = msg.get("id"); method = msg.get("method")
        def reply(result=None, error=None):
            if mid is None: return
            resp = {"jsonrpc": "2.0", "id": mid}
            if error is not None: resp["error"] = error
            else: resp["result"] = result
            out.write(json.dumps(resp, ensure_ascii=False) + "\n"); out.flush()
        try:
            if method == "initialize":
                reply({"protocolVersion": msg.get("params", {}).get("protocolVersion") or PROTOCOL, "capabilities": {"tools": {"listChanged": False}}, "serverInfo": {"name": "targetfinder", "version": config.VERSION},
                       "instructions": "Start with guide. Use recent_target_changes / recent_repo_pushes with after_id cursors for polling. Scores are heuristics; confirm scope on the program page before testing."})
            elif method == "notifications/initialized":
                pass
            elif method == "ping":
                reply({})
            elif method == "tools/list":
                reply({"tools": TOOLS})
            elif method == "tools/call":
                p = msg.get("params", {}); name = p.get("name"); args = p.get("arguments") or {}
                con = db.connect()
                try:
                    res = call(con, name, args)
                finally:
                    con.close()
                is_err = isinstance(res, dict) and "error" in res and len(res) <= 3
                reply({"content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False)}], "structuredContent": res if isinstance(res, dict) else {"result": res}, "isError": bool(is_err)})
            elif method in ("resources/list", "prompts/list"):
                reply({"resources": []} if method == "resources/list" else {"prompts": []})
            else:
                reply(error={"code": -32601, "message": f"method not found: {method}"})
        except Exception as ex:
            reply(error={"code": -32000, "message": str(ex), "data": traceback.format_exc(limit=3)})

if __name__ == "__main__":
    main()
