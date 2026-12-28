"""Poll default-branch HEADs of in-scope source repositories and record pushes."""
import subprocess, json, re, os, time, threading, urllib.parse, urllib.request, urllib.error
from concurrent.futures import ThreadPoolExecutor
from . import db, config

PERMANENT_FAILURE_MARKERS = ("repository not found", "invalid username or token", "could not read username", "authentication failed", "malformed input", "does not appear to be a git repository")
PERMANENT_FAILURE_LIMIT = 3     # consecutive not-found / auth rejections before the repo is retired
TRANSIENT_FAILURE_LIMIT = 30    # timeouts, DNS blips, 5xx
_GH_REPO_RE = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")
_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_GH_BATCH_SIZE = 50

def timeout_for(url):
    """Per-host ls-remote timeout: big GitLab monorepos answer HEAD slowly."""
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    return config.REPO_LS_REMOTE_TIMEOUT_BY_HOST.get(host, config.REPO_LS_REMOTE_TIMEOUT)

def is_permanent_failure(message):
    m = (message or "").lower()
    return any(k in m for k in PERMANENT_FAILURE_MARKERS)

def ls_remote(url, timeout=None):
    """Return (ref_name, sha) for HEAD or raise."""
    env = {"GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "/bin/echo", "PATH": "/usr/bin:/bin:/usr/local/bin", "HOME": "/tmp"}
    out = subprocess.run(["git", "-c", "protocol.version=2", "ls-remote", "--symref", url, "HEAD"], capture_output=True, text=True, timeout=timeout or timeout_for(url), env=env)
    if out.returncode != 0:
        raise RuntimeError((out.stderr or "ls-remote failed").strip()[:200])
    ref = None; sha = None
    for line in out.stdout.splitlines():
        if line.startswith("ref:"):
            m = re.match(r"ref:\s+(\S+)\s+HEAD", line)
            if m: ref = m.group(1).replace("refs/heads/", "")
        else:
            parts = line.split()
            if len(parts) == 2 and parts[1] == "HEAD":
                sha = parts[0]
    if not sha:
        raise RuntimeError("no HEAD in ls-remote output")
    return ref or "HEAD", sha

_ORIG_LS_REMOTE = ls_remote

def _github_batch_heads(repos, token, log=print):
    """Fetch (default_branch, head_sha) for GitHub repos in batches of 50 via GraphQL.
    Any repo that is missing/null/errored is omitted so the caller falls back to `ls_remote`."""
    resolved = {}
    if not token or not repos:
        return resolved
    eligible = [r for r in repos if r.get("provider") == "github" and (r.get("provider_host") or "").lower() == "github.com" and _GH_REPO_RE.match(r.get("full_name") or "")]
    if not eligible:
        return resolved
    headers = {"User-Agent": config.USER_AGENT, "Authorization": f"Bearer {token}", "Content-Type": "application/json", "Accept": "application/json"}
    for i in range(0, len(eligible), _GH_BATCH_SIZE):
        chunk = eligible[i:i + _GH_BATCH_SIZE]
        lines = ["query {"]
        for idx, r in enumerate(chunk):
            owner, name = r["full_name"].split("/", 1)
            lines.append(f"  r{idx}: repository(owner: {json.dumps(owner)}, name: {json.dumps(name)}) {{ defaultBranchRef {{ name target {{ oid }} }} }}")
        lines.append("}")
        payload = json.dumps({"query": "\n".join(lines)}).encode("utf-8")
        try:
            req = urllib.request.Request("https://api.github.com/graphql", data=payload, headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=30) as resp:
                body = json.loads(resp.read().decode("utf-8", "replace"))
        except Exception as ex:
            log(f"repo poll github graphql batch stopped ({ex}); falling back to git ls-remote")
            break
        data = body.get("data")
        if not isinstance(data, dict):
            break
        for idx, r in enumerate(chunk):
            node = data.get(f"r{idx}")
            ref = (node or {}).get("defaultBranchRef") or {}
            ref_name = ref.get("name")
            oid = (ref.get("target") or {}).get("oid")
            if ref_name and oid and _SHA_RE.match(oid):
                resolved[r["id"]] = ((ref_name, oid), None)
    return resolved

def _gitlab_head(host, full_name, timeout=15):
    """Fetch (default_branch, head_sha) via GitLab REST API so huge monorepos don't time out in git ls-remote.
    Returns (ref, sha) on success or None to fall back to `ls_remote`."""
    if not host or not full_name:
        return None
    headers = {"User-Agent": config.USER_AGENT, "Accept": "application/json"}
    pid = urllib.parse.quote(full_name, safe="")
    try:
        req = urllib.request.Request(f"https://{host}/api/v4/projects/{pid}", headers=headers)
        with urllib.request.urlopen(req, timeout=timeout) as r:
            proj = json.loads(r.read().decode("utf-8", "replace"))
        branch = proj.get("default_branch")
        if not branch:
            return None
        bq = urllib.parse.quote(branch, safe="")
        req2 = urllib.request.Request(f"https://{host}/api/v4/projects/{pid}/repository/branches/{bq}", headers=headers)
        with urllib.request.urlopen(req2, timeout=timeout) as r2:
            br = json.loads(r2.read().decode("utf-8", "replace"))
        sha = (br.get("commit") or {}).get("id")
        if sha and _SHA_RE.match(sha):
            return branch, sha
    except Exception:
        return None
    return None

def active_repos(con):
    return [db.row_to_dict(r) for r in con.execute("""SELECT r.* FROM repos r WHERE r.active=1 AND r.url NOT LIKE '%*%' AND r.url NOT LIKE '%,%' AND EXISTS (
        SELECT 1 FROM targets t JOIN programs p ON p.id=t.program_id WHERE t.repo_url=r.url AND t.is_active=1 AND t.in_scope=1 AND p.listed=1 AND p.is_active=1)""")]

def fetch_heads(repos, log=print, workers=None):
    """Resolve HEAD (ref, sha) for a list of repo dicts without touching SQLite. Returns {repo_id: ((ref, sha) | None, err | None)}."""
    results = {}
    if not repos:
        return results
    use_fast = ls_remote is _ORIG_LS_REMOTE
    if use_fast:
        tok = _github_token()
        if tok:
            results.update(_github_batch_heads(repos, tok, log))
    remaining = [r for r in repos if r["id"] not in results]
    if not remaining:
        return results
    def work(r):
        if use_fast and r.get("provider") == "gitlab" and r.get("full_name"):
            gl = _gitlab_head(r.get("provider_host"), r.get("full_name"))
            if gl is not None:
                return r["id"], gl, None
        try:
            return r["id"], ls_remote(r["url"]), None
        except Exception as ex:
            return r["id"], None, str(ex)[:200]
    with ThreadPoolExecutor(max_workers=workers or config.REPO_POLL_WORKERS) as ex:
        for rid, res, err in ex.map(work, remaining):
            results[rid] = (res, err)
    return results

def poll(con, log=print, limit=None, workers=None, prefetched=None):
    repos = active_repos(con)
    if limit:
        repos = repos[:limit]
    log(f"repo poll: {len(repos)} repositories")
    now = config.iso()
    results = dict(prefetched) if prefetched else {}
    missing = [r for r in repos if r["id"] not in results]
    if missing:
        results.update(fetch_heads(missing, log, workers=workers))
    stats = {"polled": len(repos), "changed": 0, "errors": 0, "initialized": 0}
    for r in repos:
        res, err = results.get(r["id"], (None, "no result"))
        if err:
            stats["errors"] += 1
            fc = (r["fail_count"] or 0) + 1
            fail_limit = PERMANENT_FAILURE_LIMIT if is_permanent_failure(err) else TRANSIENT_FAILURE_LIMIT
            if fc >= fail_limit: stats["retired"] = stats.get("retired", 0) + 1
            con.execute("UPDATE repos SET last_polled_at=?, last_error=?, fail_count=?, active=? WHERE id=?", (now, err, fc, 0 if fc >= fail_limit else 1, r["id"]))
            continue
        ref, sha = res
        if r["head_sha"] is None:
            stats["initialized"] += 1
            con.execute("UPDATE repos SET ref_name=?, head_sha=?, last_polled_at=?, last_error=NULL, fail_count=0 WHERE id=?", (ref, sha, now, r["id"]))
        elif sha != r["head_sha"]:
            stats["changed"] += 1
            comparison = {"status": "not_requested", "reason": "complete", "method": "head_only", "ancestry": "unknown", "commit_count": None, "matcher_version": 2}
            con.execute("INSERT INTO repo_changes(repo_id, event_type, source, ref_name, before_sha, after_sha, observed_at, commit_count, comparison) VALUES(?,?,?,?,?,?,?,?,?)",
                        (r["id"], "push", "poll", ref, r["head_sha"], sha, now, None, db.j(comparison)))
            con.execute("UPDATE repos SET ref_name=?, head_sha=?, last_polled_at=?, last_changed_at=?, last_error=NULL, fail_count=0 WHERE id=?", (ref, sha, now, now, r["id"]))
        else:
            con.execute("UPDATE repos SET ref_name=?, last_polled_at=?, last_error=NULL, fail_count=0 WHERE id=?", (ref, now, r["id"]))
    con.commit()
    try:
        stats["classified"] = classify_new_pushes(con, log)
    except Exception as ex:
        log(f"push classification failed: {ex}")
    log(f"repo poll done: {stats}")
    return stats

DOCS = (".md", ".mdx", ".rst", ".txt", ".adoc"); DOC_DIRS = ("docs/", "doc/", "content/", "website/", "examples/", "example/")
DEPS = ("package-lock.json", "pnpm-lock.yaml", "yarn.lock", "bun.lockb", "bun.lock", "go.sum", "go.mod", "Cargo.lock", "poetry.lock", "uv.lock", "Pipfile.lock", "Gemfile.lock", "composer.lock", "requirements.txt", "package.json", "Cargo.toml", "pyproject.toml", "renovate.json", ".renovaterc", "dependabot.yml")
CI = (".github/", ".gitlab-ci", ".circleci/", ".travis", "Jenkinsfile", ".buildkite/", "azure-pipelines", ".pre-commit")
TESTS = ("test/", "tests/", "__tests__/", "spec/", "_test.go", ".test.", ".spec.", "testdata/", "fixtures/", "e2e/")

def classify_paths(paths):
    """Bucket a push by its changed paths: code | docs | deps | ci | tests | mixed | unknown."""
    if paths is None:
        return "unknown"
    if not paths:
        return "unknown"
    kinds = set()
    for p in paths:
        low = p.lower(); base = low.rsplit("/", 1)[-1]
        if any(low.startswith(d) or ("/" + d) in low for d in CI) or base in ("jenkinsfile",):
            kinds.add("ci")
        elif base in {d.lower() for d in DEPS} or base.endswith((".lock",)):
            kinds.add("deps")
        elif low.endswith(DOCS) or any(low.startswith(d) or ("/" + d) in low for d in DOC_DIRS) or base in ("changelog", "license", "readme"):
            kinds.add("docs")
        elif any(t in low for t in TESTS):
            kinds.add("tests")
        else:
            kinds.add("code")
    if kinds == {"code"} or ("code" in kinds and len(kinds) > 1 and "code" in kinds):
        return "code" if kinds == {"code"} else "mixed"
    return next(iter(kinds)) if len(kinds) == 1 else "mixed"

_gh_budget = {"window": 0, "used": 0}
_gh_budget_lock = threading.Lock()
_UNSET = object()

def _github_token():
    tok = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if tok:
        return tok
    try:
        out = subprocess.run(["gh", "auth", "token"], capture_output=True, text=True, timeout=10)
        return out.stdout.strip() or None
    except Exception:
        return None

def changed_files(provider, host, full_name, before, after, token=_UNSET):
    """Return the list of changed paths for a push, or None when it cannot be determined."""
    try:
        if provider == "github":
            if token is _UNSET:
                token = _github_token()
            if not token:
                with _gh_budget_lock:
                    hour = int(time.time() // 3600)
                    if _gh_budget["window"] != hour: _gh_budget.update(window=hour, used=0)
                    if _gh_budget["used"] >= 50: return None
                    _gh_budget["used"] += 1
            url = f"https://api.github.com/repos/{full_name}/compare/{before}...{after}?per_page=250"
            h = {"User-Agent": config.USER_AGENT, "Accept": "application/vnd.github+json"}
            if token: h["Authorization"] = f"Bearer {token}"
            with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=40) as r:
                d = json.loads(r.read())
            return [f["filename"] for f in d.get("files") or []]
        if provider == "gitlab":
            pid = urllib.parse.quote(full_name, safe="")
            url = f"https://{host}/api/v4/projects/{pid}/repository/compare?from={before}&to={after}"
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": config.USER_AGENT}), timeout=40) as r:
                d = json.loads(r.read())
            return [x.get("new_path") or x.get("old_path") for x in d.get("diffs") or []]
    except Exception:
        return None
    return None

def classify_new_pushes(con, log=print, limit=200):
    """Classify pushes recorded by poll() that have no push_kind yet."""
    rows = [dict(r) for r in con.execute("""SELECT rc.id, rc.before_sha, rc.after_sha, r.provider, r.provider_host, r.full_name FROM repo_changes rc JOIN repos r ON r.id=rc.repo_id
                          WHERE rc.push_kind IS NULL AND rc.source='poll' ORDER BY rc.id DESC LIMIT ?""", (limit,)).fetchall()]
    if not rows:
        return 0
    token = _github_token() if any(rc["provider"] == "github" for rc in rows) else None
    def fetch_one(rc):
        files = changed_files(rc["provider"], rc["provider_host"], rc["full_name"], rc["before_sha"], rc["after_sha"], token=token)
        return rc["id"], files, classify_paths(files)
    if len(rows) > 1:
        with ThreadPoolExecutor(max_workers=min(4, len(rows))) as ex:
            results = list(ex.map(fetch_one, rows))
    else:
        results = [fetch_one(rows[0])]
    for rcid, files, kind in results:
        con.execute("UPDATE repo_changes SET files=?, push_kind=? WHERE id=?", (db.j(files[:300]) if files is not None else None, kind, rcid))
    con.commit()
    log(f"classified {len(results)} pushes")
    return len(results)

def compare_url(repo_url, provider, before, after):
    if provider == "gitlab":
        return f"{repo_url}/-/compare/{before}...{after}"
    if provider == "bitbucket":
        return f"{repo_url}/branches/compare/{after}..{before}"
    return f"{repo_url}/compare/{before}...{after}"
