"""Polite HTTP client: one request in flight per host, a minimum delay between requests to the same host, keep-alive, retries, gzip. stdlib only."""
import atexit, json, time, urllib.request, urllib.error, urllib.parse, http.client, ssl, threading, gzip, io, email.utils, datetime as dt
from . import config

_last = {}            # host -> monotonic time the last request to it started (or finished on error)
_host_locks = {}      # host -> lock held for the whole wait + request
_conns = {}           # (scheme, host, port) -> http.client.HTTPConnection (used only while holding _host_lock(host))
_lock = threading.Lock()
_ORIG_URLOPEN = urllib.request.urlopen
_SSL_CTX = ssl.create_default_context()
_STALE_CONN_ERRORS = (http.client.RemoteDisconnected, http.client.BadStatusLine, http.client.CannotSendRequest, http.client.ResponseNotReady, ConnectionResetError, BrokenPipeError)
_REDIRECTS = (301, 302, 303, 307, 308)

class HttpError(Exception):
    def __init__(self, status, body, url, headers=None):
        note = " (bot challenge: the site refuses automated clients)" if headers is not None and headers.get("cf-mitigated") == "challenge" else ""
        super().__init__(f"HTTP {status}{note} for {url}")
        self.status, self.body, self.url = status, body, url

def reset_throttle():
    with _lock:
        _last.clear(); _host_locks.clear()
        for c in _conns.values():
            try: c.close()
            except Exception: pass
        _conns.clear()

def _host_lock(host):
    with _lock:
        lk = _host_locks.get(host)
        if lk is None:
            lk = _host_locks[host] = threading.Lock()
        return lk

def _wait(host):
    delay = config.HOST_DELAY.get(host, config.HOST_DELAY["default"])
    wait = _last.get(host, 0) + delay - time.monotonic()
    if wait > 0:
        time.sleep(wait)

def _close_conn(key):
    with _lock:
        c = _conns.pop(key, None)
    if c is not None:
        try: c.close()
        except Exception: pass

def _get_conn(scheme, host, port, timeout):
    key = (scheme, host, port)
    with _lock:
        c = _conns.get(key)
    if c is not None:
        try:
            if c.sock is not None:
                c.sock.settimeout(timeout)
            c.timeout = timeout
            return c, True
        except OSError:
            _close_conn(key)
    c = http.client.HTTPSConnection(host, port, timeout=timeout, context=_SSL_CTX) if scheme == "https" else http.client.HTTPConnection(host, port, timeout=timeout)
    with _lock:
        _conns[key] = c
    return c, False

def _gunzip(raw, headers):
    if (headers.get("Content-Encoding") or "").lower() == "gzip" and raw:
        return gzip.GzipFile(fileobj=io.BytesIO(raw)).read()
    return raw

def _fetch_keepalive(url, method, headers, body, timeout):
    """Issue a request over a per-host persistent HTTP/HTTPS connection.
    Returns (status, raw, headers_msg, redirect_url_or_None). When redirect_url is set, the server redirected to a
    different host and the caller should follow that redirected URL with urlopen (without re-requesting the original URL)."""
    cur_url = url; cur_method = method; cur_headers = dict(headers); cur_body = body
    orig_host = urllib.parse.urlparse(url).hostname
    for _ in range(6):
        p = urllib.parse.urlparse(cur_url)
        if p.scheme not in ("http", "https") or not p.hostname or p.hostname != orig_host:
            return None, None, None, cur_url
        port = p.port or (443 if p.scheme == "https" else 80)
        path = (p.path or "/") + (f"?{p.query}" if p.query else "")
        key = (p.scheme, p.hostname, port)
        req_headers = {"Connection": "keep-alive", **cur_headers}
        for tried_fresh in (False, True):
            conn, reused = _get_conn(p.scheme, p.hostname, port, timeout)
            try:
                conn.request(cur_method, path, body=cur_body, headers=req_headers)
                r = conn.getresponse()
                raw = r.read()
                status, hdrs = r.status, r.headers
                if r.will_close or (hdrs.get("Connection") or "").lower() == "close":
                    _close_conn(key)
                break
            except _STALE_CONN_ERRORS:
                _close_conn(key)
                if reused and not tried_fresh:
                    continue
                raise
            except Exception:
                _close_conn(key)
                raise
        if status in _REDIRECTS and hdrs.get("Location"):
            nxt = urllib.parse.urljoin(cur_url, hdrs.get("Location"))
            if status in (301, 302, 303) and cur_method != "GET":
                cur_method = "GET"; cur_body = None
                cur_headers = {k: v for k, v in cur_headers.items() if k.lower() not in ("content-type", "content-length")}
            if urllib.parse.urlparse(nxt).hostname != orig_host:
                return None, cur_method, (cur_headers, cur_body), nxt
            cur_url = nxt
            continue
        return status, raw, hdrs, None
    raise HttpError(status, raw, cur_url, hdrs)

def _use_keepalive(url):
    if urllib.request.urlopen is not _ORIG_URLOPEN:
        return False
    p = urllib.parse.urlparse(url)
    if p.scheme not in ("http", "https") or not p.hostname:
        return False
    return not urllib.request.getproxies()

def fetch(url, data=None, headers=None, method=None, timeout=None, retries=3, accept="application/json, text/html;q=0.9, */*;q=0.8"):
    host = urllib.parse.urlparse(url).hostname or "default"
    h = {"User-Agent": config.USER_AGENT, "Accept": accept, "Accept-Encoding": "gzip"}
    if headers:
        h.update(headers)
    body = data
    if isinstance(data, (dict, list)):
        body = json.dumps(data).encode()
        h.setdefault("Content-Type", "application/json")
    eff_method = method or ("POST" if body else "GET")
    eff_timeout = timeout or config.HTTP_TIMEOUT
    last = None
    for attempt in range(retries):
        with _host_lock(host):           # serialize per host: at most one request in flight, starts spaced by >= HOST_DELAY
            _wait(host)
            started = time.monotonic()
            ok = False
            try:
                ka = _fetch_keepalive(url, eff_method, h, body, eff_timeout) if _use_keepalive(url) else None
                if ka is not None and ka[3] is None:
                    status, raw, hdrs, _ = ka
                    if status >= 400:
                        if status in (429, 500, 502, 503, 504) and attempt < retries - 1:
                            last = HttpError(status, raw, url, hdrs)
                            backoff = min(60, 2 ** attempt * 3 + (retry_after_seconds(hdrs.get("Retry-After")) or 0))
                        else:
                            raise HttpError(status, raw, url, hdrs)
                    else:
                        decoded = _gunzip(raw, hdrs)
                        ok = True
                        return status, decoded, dict(hdrs)
                else:
                    if ka is not None and ka[3] is not None:
                        _, r_method, r_state, r_url = ka
                        r_headers, r_body = r_state if r_state is not None else (h, body)
                        req = urllib.request.Request(r_url, headers=r_headers, data=r_body, method=r_method or eff_method)
                    else:
                        req = urllib.request.Request(url, headers=h, data=body, method=eff_method)
                    with urllib.request.urlopen(req, timeout=eff_timeout) as r:
                        raw = _gunzip(r.read(), r.headers)
                        ok = True
                        return r.status, raw, dict(r.headers)
            except urllib.error.HTTPError as e:
                raw = e.read()
                if e.code in (429, 500, 502, 503, 504) and attempt < retries - 1:
                    last = HttpError(e.code, raw, url, e.headers)
                    backoff = min(60, 2 ** attempt * 3 + (retry_after_seconds(e.headers.get("Retry-After")) or 0))
                else:
                    raise HttpError(e.code, raw, url, e.headers)
            except HttpError:
                raise
            except Exception as ex:
                last = ex
                backoff = 2 ** attempt
            finally:
                _last[host] = started if ok else time.monotonic()
        time.sleep(backoff)
    raise last or RuntimeError("fetch failed")

def retry_after_seconds(value):
    """Retry-After is either delay-seconds or an HTTP-date (RFC 9110). Returns seconds >= 0, or None when unparseable."""
    if value is None:
        return None
    s = str(value).strip()
    try:
        return max(0.0, float(s))
    except ValueError:
        pass
    try:
        d = email.utils.parsedate_to_datetime(s)
        if d.tzinfo is None: d = d.replace(tzinfo=dt.timezone.utc)
        return max(0.0, (d - dt.datetime.now(dt.timezone.utc)).total_seconds())
    except (TypeError, ValueError, IndexError, OverflowError):
        return None

def get_json(url, **kw):
    st, raw, hdrs = fetch(url, **kw)
    return json.loads(raw.decode("utf-8", "replace"))

def get_text(url, **kw):
    st, raw, hdrs = fetch(url, **kw)
    return raw.decode("utf-8", "replace")

def post_json(url, payload, **kw):
    st, raw, hdrs = fetch(url, data=payload, **kw)
    return json.loads(raw.decode("utf-8", "replace"))

atexit.register(reset_throttle)
