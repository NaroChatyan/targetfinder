"""Sherlock bug bounties, read from the RSC payload of app.sherlock.xyz.

Sherlock renumbered its programs when it moved here in December 2026, and some old numbers now belong to other programs.
The `bounty-` prefix keeps the two apart; renumbered() carries stored programs over by title."""
import collections, re
from .. import http, config
from . import register, need_detail, program_id
from .rsc import blob, extract_array, extract_object

LIST = "https://app.sherlock.xyz/bug-bounties"
DETAIL = "https://app.sherlock.xyz/bug-bounties/{number}"
HANDLE = "bounty-{number}"
DEFAULT_DEPOSIT = 250.0   # USDC deposit per report when the listing carries no per-severity amount
EXPLORERS = {"ETHEREUM": "https://etherscan.io/address/", "BASE": "https://basescan.org/address/", "ARBITRUM": "https://arbiscan.io/address/",
             "OPTIMISM": "https://optimistic.etherscan.io/address/", "BNB": "https://bscscan.com/address/", "LINEA": "https://lineascan.build/address/",
             "SCROLL": "https://scrollscan.com/address/", "AVALANCHE": "https://snowtrace.io/address/", "SONIC": "https://sonicscan.org/address/",
             "BERACHAIN": "https://berascan.com/address/", "SOLANA": "https://solscan.io/account/"}

def _dollars(cents):
    return cents / 100 if cents is not None else None

# ---- parsers (pure) -----------------------------------------------------------------------------
def parse_listing(html):
    items = extract_array(blob(html), "programs")
    if not items:
        raise RuntimeError("sherlock: bounty list not found in RSC payload")
    out = []
    for e in items:
        number = e["number"]; handle = HANDLE.format(number=number); link = DETAIL.format(number=number)
        mx = _dollars(e.get("max_payout_cents"))
        deposits = [s["deposit_amount_cents"] for s in e.get("severities") or [] if s.get("deposit_amount_cents") is not None]
        status = "active" if e.get("ready", True) else "paused"
        updated = config.parse_ts(e.get("last_updated"))
        out.append({
            "id": program_id("Sherlock", handle), "platform": "Sherlock", "handle": handle, "name": e.get("title") or handle, "link": link,
            "profile_picture": e.get("logo_url"), "program_kind": "bounty", "program_status": status, "is_active": status == "active",
            "reward_status": "paid" if mx else "unknown", "bounty_min": None, "bounty_max": mx, "reward_currency": "USDC",
            "launch_at": e.get("live_since"), "launch_at_precision": "time" if e.get("live_since") else None, "ends_at": None,
            "targets_updated_at": config.iso(updated) if updated else None,
            "report_count": None, "report_count_source": None, "report_count_label": None,
            "fee": {"amount": _dollars(max(deposits)) if deposits else DEFAULT_DEPOSIT, "unit": "USDC", "kind": "deposit", "source": "sherlock_bug_bounties_api"},
            "detail_marker": f"{e.get('last_updated')}|{mx}|{status}", "targets": None, "payout_facts": [], "policy_url": link, "safe_harbor": None,
            "raw": {"last_updated": e.get("last_updated"), "categories": [c.get("name") for c in e.get("categories") or []], "currency": e.get("display_currency")},
            "_number": number,
        })
    return out

def _contract_identifier(network, address):
    """Explorer URL, or `network:address` when we don't know the explorer."""
    base = EXPLORERS.get(network)
    return base + address if base else f"{(network or 'unknown').lower()}:{address}"

def parse_scope(html, number):
    """Targets from a detail page: contracts, repositories and URLs."""
    scope = extract_object(blob(html), "scope")
    if scope is None:
        raise RuntimeError("scope not found in RSC payload")
    found = []
    for c in scope.get("contracts") or []:
        if c.get("address"):
            found.append((_contract_identifier(c.get("network"), c["address"]), "smart contract", c.get("display_name"), {"network": c.get("network")}))
    for r in scope.get("repos") or []:
        if r.get("repo_name"):
            found.append((f"https://github.com/{r['repo_name']}", "smart contract", None,
                          {"branch": r.get("branch_name"), "commit": r.get("commit_hash"), "files_in_scope": len(r.get("files") or [])}))
    for u in scope.get("urls") or []:
        if u.get("url"):
            found.append((u["url"].strip(), "url", u.get("name"), {}))
    return [{"identifier": ident, "hint_type": hint, "display_name": name or ident, "description": "", "in_scope": True, "eligible_for_bounty": True,
             "severity_label": None, "severity_score": None, "source_url": DETAIL.format(number=number), "source_added_at": None, "metadata": meta}
            for ident, hint, name, meta in found]

def renumbered(existing, programs):
    """{old id: new id} for programs stored under the old numbers, matched by title. Ambiguous titles are skipped."""
    def by_title(pairs):
        ids = collections.defaultdict(list)
        for pid, name in pairs: ids[" ".join((name or "").split()).casefold()].append(pid)
        return {title: v[0] for title, v in ids.items() if title and len(v) == 1}
    old = by_title((pid, e.get("name")) for pid, e in existing.items() if re.fullmatch(r"sherlock:\d+", pid))
    new = by_title((p["id"], p["name"]) for p in programs)
    return {old[title]: new[title] for title in old if title in new and new[title] not in existing}

# ---- fetcher ----------------------------------------------------------------------------------------
@register("Sherlock")
def collect(existing, log):
    programs = parse_listing(http.get_text(LIST))
    log(f"sherlock bounties: {len(programs)}")
    for p in programs:
        number = p.pop("_number")
        if need_detail(existing, p["id"], p["detail_marker"]):
            try:
                p["targets"] = parse_scope(http.get_text(DETAIL.format(number=number)), number) or None
            except Exception as ex:
                log(f"sherlock detail {p['handle']}: {ex}")
    return {"platform": "Sherlock", "programs": programs, "complete": True, "renames": renumbered(existing, programs)}
