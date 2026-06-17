#!/usr/bin/env python3
"""
UK Parliament Bill Tracker — local helper.

A Flint-branded *tracker* (companion to the Parliament Monitor search tool) that
watches a fixed list of bills and surfaces three kinds of development for each:

  1. New amendments          — tabled amendments, who sponsored them, Government
                               vs non-Government, and their decision.
  2. Ministerial commitments — things ministers said at the dispatch box during
                               the bill's debates (commitment language flagged),
                               PLUS the recorded divisions (votes) on the bill.
  3. Watch-term mentions    — any contribution in the bill's debates (or an
                               amendment) that uses a configured watch term.

Data: UK Parliament open APIs — Bills, Hansard, Members, Commons/Lords Votes.
No third-party packages (Python 3 standard library only). No API keys.

"New since you last looked" works by SNAPSHOTTING what the server has seen: the
Bills API has no "tabled date" for amendments, so the only honest way to flag a
*new* amendment is to remember the set we've seen before and diff against it.
The server stamps the time it first observed each item (persisted to
bill-tracker-state.json); the browser flags anything observed after your last
visit to that bill.

Run:   python3 bill-tracker.py     → opens http://127.0.0.1:8738
"""

import json
import re
import html
import os
import hashlib
import sys
import tempfile
import socket
import threading
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, quote, urlsplit
from urllib.request import Request, urlopen
from urllib.error import URLError, HTTPError

# Env-aware: locally we bind localhost and open a browser; on a host (Render etc.)
# $PORT is set, so we bind 0.0.0.0:$PORT and stay headless.
HOSTED = "PORT" in os.environ
PORT = int(os.environ.get("PORT", "8738"))
HOST = "0.0.0.0" if HOSTED else "127.0.0.1"
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) BillTracker/1.0"
HTTP_TIMEOUT = 28
HOST_CONCURRENCY = 12      # parallel requests per upstream host
CACHE_TTL = 600            # seconds to cache an upstream URL response (helps re-loads / bill switching)
HERE = os.path.dirname(os.path.abspath(__file__))
STATE_PATH = os.path.join(HERE, "bill-tracker-state.json")
# Cache of immutable upstream data — kept in the system TEMP dir, NOT the project
# folder, so it never bloats your repo / upload. It regenerates itself on demand.
CACHE_DIR = os.path.join(tempfile.gettempdir(), "uk-bill-tracker-cache")

BILLS = "https://bills-api.parliament.uk/api/v1"
HANSARD = "https://hansard-api.parliament.uk"
MEMBERS = "https://members-api.parliament.uk/api"

# Tuning
AMEND_PAGE = 250           # page size for paginating a stage's amendments (no overall cap)
DETAIL_CAP = 300           # max amendments to fetch explanatory-statement detail for per load
MINISTER_MIN_CHARS = 350   # a substantive ministerial response (vs a one-line interjection)
MINISTER_TOP = 40          # ministerial statements per bill (commitments float to the top)
MENTIONS_TOP = 60          # watch-term mentions per bill
DIVISION_TAKE = 40

# Watch terms: surfaced in a "Mentions" feed ONLY when matched inside (a) an amendment
# to one of the tracked bills, or (b) a ministerial statement in one of the bills'
# debates. They are NEVER used as API search terms — only matched against content
# already fetched for the seven bills — so nothing unrelated to the bills is pulled in.
# Matched whole-word; add/remove freely.
WATCH_TERMS = [
    # Accenture & its brands/subsidiaries/products (distinctive proper nouns)
    "Accenture", "Accenture plc", "Accenture UK Limited", "Accenture UK & Ireland",
    "Accenture UKI", "ACN", "Avanade", "6point6", "Accenture Federal Services",
    "Accenture Technology", "Accenture Operations", "Accenture Song", "Industry X",
    "Accenture Security", "AI Refinery", "myNav", "SynOps",
    # Named tech vendors
    "Microsoft", "Azure", "AWS", "Google Cloud", "SAP", "Oracle", "Salesforce",
    "ServiceNow", "Workday", "Palantir", "Snowflake", "Databricks",
    # Named procurement frameworks / vehicles + distinctive procurement terms
    "G-Cloud", "Digital Outcomes and Specialists", "DOS", "Technology Services framework",
    "Find a Tender", "Contracts Finder", "SIAM", "BPO", "IR35",
    # NHS-digital — named programmes/systems/bodies
    "10-Year Health Plan", "Digital Health Record", "Single Patient Record",
    "Neighbourhood Health Centres", "Neighbourhood Health Framework",
    "Integrated Care Boards", "ICB", "NHS App", "Federated Data Platform", "FDP",
    "EPR", "EHR", "NHSmail", "Digital Capability for Health",
    "National Programme for IT", "NPfIT",
    # NIS / cyber — named regs + distinctive acronyms
    "NIS Regulations", "NIS2", "CNI", "MSP", "SOC", "MDR", "IAM", "OT security",
    "zero trust",
    # Digital identity — named schemes/products
    "digital identity", "voluntary digital ID", "GOV.UK Wallet", "GOV.UK One Login",
    "DVS", "DVS Trust Framework",
    # UK-EU — named agreements/mechanisms
    "UK-EU reset", "dynamic alignment", "SPS agreement", "veterinary agreement",
    "UK ETS", "EU ETS", "ETS linkage", "CBAM", "Windsor Framework",
    "legislative consent", "Sewel Convention",
    # Courts — named reviews/systems + distinctive legal terms
    "Leveson review", "Crown Court backlog", "mode of trial", "either-way offences",
    "judge-only trials", "Common Platform", "Cloud Video Platform", "CVP",
    # Policing — named tech/roles + distinctive terms
    "neighbourhood policing", "facial recognition", "live facial recognition", "LFR",
    "biometrics regulator", "DDaT", "body-worn video",
]


def _compile_watch(terms):
    """Two whole-word matchers: short ALL-CAPS acronyms (≤5 chars) are matched
    case-SENSITIVELY so 'SOC'/'ACN'/'DOS' don't hit 'associated'/'acne'/'doses';
    everything else is case-insensitive. Longest alternative first so a specific term
    ('Accenture UK Limited') is reported in preference to a generic one ('Accenture')."""
    short_caps = [t for t in terms if t.isupper() and len(t) <= 5]
    normal = [t for t in terms if t not in short_caps]
    ci = (re.compile(r"\b(?:" + "|".join(re.escape(t) for t in sorted(normal, key=len, reverse=True)) + r")\b", re.I)
          if normal else None)
    cs = (re.compile(r"\b(?:" + "|".join(re.escape(t) for t in sorted(short_caps, key=len, reverse=True)) + r")\b")
          if short_caps else None)
    return ci, cs


_WATCH_CI, _WATCH_CS = _compile_watch(WATCH_TERMS)

# ---------------------------------------------------------------------------
# The watch list.  `billId` is null for bills not yet introduced (or whose
# official title we don't know yet) — those show as "Awaiting introduction" with
# candidate live bills matching `match`, and you can bind one with a click (the
# choice is remembered in your browser; no file editing needed).
# ---------------------------------------------------------------------------
WATCHLIST = [
    {"key": "nhs",     "label": "NHS Modernisation Bill",
     "billId": 4124, "match": ["NHS", "health service", "hospital", "health and care"]},
    {"key": "cyber",   "label": "Cyber Security and Resilience Bill",
     "billId": 4035, "match": ["cyber security", "resilience", "network and information"]},
    {"key": "digital", "label": "Digital Access to Services Bill",
     "billId": None, "match": ["digital access", "digital services", "digital inclusion",
                               "online services", "digital identity", "smart data"]},
    {"key": "growth",  "label": "Regulating for Growth Bill",
     "billId": None, "match": ["regulating for growth", "growth duty", "regulators",
                               "regulatory reform", "better regulation", "product regulation"]},
    {"key": "europe",  "label": "European Partnership Bill",
     "billId": None, "match": ["european partnership", "european union", "EU relations",
                               "UK-EU", "sanitary and phytosanitary", "youth mobility"]},
    {"key": "courts",  "label": "Courts Modernisation Bill",
     "billId": None, "match": ["courts", "tribunals", "court reform", "online procedure",
                               "victims and courts", "criminal justice"]},
    {"key": "police",  "label": "Police Reform Bill",
     "billId": None, "match": ["police reform", "policing", "police", "law enforcement"]},
]
WATCH = {b["key"]: b for b in WATCHLIST}

# ---------------------------------------------------------------------------
# Upstream fetch: in-memory cache + per-host throttle (reused from the monitor)
# ---------------------------------------------------------------------------
_cache, _cache_lock = {}, threading.Lock()
_host_sems, _host_sems_lock = {}, threading.Lock()
_url_locks, _url_locks_guard = {}, threading.Lock()


def _now():
    return datetime.now()


def _host_sem(url):
    host = urlsplit(url).netloc
    with _host_sems_lock:
        sem = _host_sems.get(host)
        if sem is None:
            sem = threading.Semaphore(HOST_CONCURRENCY)
            _host_sems[host] = sem
        return sem


def _url_lock(url):
    with _url_locks_guard:
        lk = _url_locks.get(url)
        if lk is None:
            lk = threading.Lock()
            _url_locks[url] = lk
        return lk


def _fresh(hit):
    return hit and (_now() - hit[0]).total_seconds() < CACHE_TTL


_DAY = 86400


def _disk_ttl(url):
    """How long a response is worth persisting to disk across restarts (None = don't).
    Only IMMUTABLE / slow-changing things — so daily reloads don't re-fetch them:
    amendment detail (explanatory statement), debate transcripts, member biographies.
    The list/search endpoints (new amendments, new debates) are NEVER disk-cached, so
    genuinely new content is always picked up."""
    if re.search(r"/Amendments/\d+(?:\?|$)", url):     # one amendment's DETAIL
        return 30 * _DAY
    if "/debates/debate/" in url:                      # a debate transcript
        return 30 * _DAY
    if url.endswith("/Biography"):                     # a member's posts (reshuffles → 1 day)
        return _DAY
    return None


def _disk_path(url):
    return os.path.join(CACHE_DIR, hashlib.sha1(url.encode("utf-8")).hexdigest() + ".json")


def _disk_get(url, ttl):
    try:
        p = _disk_path(url)
        if (_now().timestamp() - os.stat(p).st_mtime) > ttl:
            return None
        with open(p, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _disk_put(url, data):
    try:
        os.makedirs(CACHE_DIR, exist_ok=True)
        p = _disk_path(url)
        with open(p + ".tmp", "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(p + ".tmp", p)
    except (OSError, ValueError, TypeError):
        pass


def get_json(url):
    """Cached, per-host-throttled, single-flighted JSON GET. Raises on failure.
    Immutable responses are also persisted to disk so they survive restarts."""
    with _cache_lock:
        hit = _cache.get(url)
        if _fresh(hit):
            return hit[1]
    with _url_lock(url):
        with _cache_lock:
            hit = _cache.get(url)
            if _fresh(hit):
                return hit[1]
        ttl = _disk_ttl(url)
        if ttl:
            disk = _disk_get(url, ttl)
            if disk is not None:
                with _cache_lock:
                    _cache[url] = (_now(), disk)
                return disk
        req = Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
        with _host_sem(url):
            with urlopen(req, timeout=HTTP_TIMEOUT) as resp:
                data = json.loads(resp.read().decode("utf-8", "replace"))
        if ttl:
            _disk_put(url, data)
        with _cache_lock:
            _cache[url] = (_now(), data)
        return data


def get_json_safe(url, default=None):
    try:
        return get_json(url)
    except (HTTPError, URLError, ValueError, socket.timeout, TimeoutError):
        return default


# ---------------------------------------------------------------------------
# Text + party helpers (reused from the monitor)
# ---------------------------------------------------------------------------
_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_DT_RE = re.compile(r"(\d{4})-(\d{2})-(\d{2})(?:[T ](\d{2}):(\d{2}):(\d{2}))?")
_PAREN_RE = re.compile(r"\(([^()]*)\)")


def clean(text, limit=400):
    if not text:
        return ""
    if isinstance(text, (list, tuple)):
        text = " ".join(str(t) for t in text if t)
    text = _TAG_RE.sub(" ", str(text))
    text = html.unescape(text)
    text = _WS_RE.sub(" ", text).strip()
    if len(text) > limit:
        text = text[:limit].rsplit(" ", 1)[0].rstrip(",.;:") + "…"
    return text


def parse_dt(s):
    if not s:
        return None
    m = _DT_RE.match(str(s).strip())
    if not m:
        return None
    y, mo, d, hh, mm, ss = m.groups()
    return datetime(int(y), int(mo), int(d), int(hh or 0), int(mm or 0), int(ss or 0))


def dig(obj, path):
    cur = obj
    for part in path.split("."):
        cur = cur.get(part) if isinstance(cur, dict) else None
        if cur is None:
            return None
    return cur


_PARTY_ALIASES = {
    "lab": ("lab", "labour", "co-op", "co-operative", "lab/co-op", "labour (co-op)",
            "labour and co-operative", "labour co-op", "labour/co-operative"),
    "con": ("con", "conservative", "conservative and unionist", "conservative party"),
    "ld": ("ld", "lib dem", "lib dems", "libdem", "liberal democrat", "liberal democrats"),
    "snp": ("snp", "scottish national party"),
    "green": ("green", "grn", "green party", "green party of england and wales",
              "scottish greens", "scottish green party"),
    "reform": ("reform", "reform uk", "ruk", "ref", "brexit party"),
    "dup": ("dup", "democratic unionist party", "democratic unionist"),
    "sf": ("sf", "sinn fein", "sinn féin"),
    "pc": ("pc", "plaid cymru", "plaid"),
    "sdlp": ("sdlp", "social democratic and labour party"),
    "alliance": ("alliance", "apni", "alliance party", "alliance party of northern ireland"),
    "uup": ("uup", "ulster unionist party", "ulster unionist"),
    "crossbench": ("xb", "cb", "crossbench", "cross bench", "cross-bench", "crossbencher", "non-affiliated"),
    "bishop": ("bp", "bishop", "bishops", "lord bishop", "lords spiritual"),
    "independent": ("ind", "independent", "non affiliated"),
    "speaker": ("speaker", "the speaker", "deputy speaker", "spk"),
}
_PARTY_LOOKUP = {a: k for k, al in _PARTY_ALIASES.items() for a in al}


def party_key(s):
    if not s:
        return None
    t = str(s).strip().lower()
    for c in [t] + [p.strip() for p in re.split(r"[/()]", t) if p.strip()]:
        if c in _PARTY_LOOKUP:
            return _PARTY_LOOKUP[c]
    for alias, key in _PARTY_LOOKUP.items():
        if len(alias) > 3 and alias in t:
            return key
    return None


def party_from_attributed(attr):
    for g in reversed(_PAREN_RE.findall(attr or "")):
        k = party_key(g)
        if k:
            return k
    return None


def strip_parens(s):
    return _WS_RE.sub(" ", _PAREN_RE.sub("", s or "")).strip()


# ---------------------------------------------------------------------------
# Minister classification (Members API government posts) — cached
# ---------------------------------------------------------------------------
_min_cache, _min_lock = {}, threading.Lock()


def minister_role(member_id):
    """Return the current government office of a member (str) or None if they are
    not a sitting minister. A former minister keeps past posts with a non-null
    endDate, so we test endDate is None. Cached per member."""
    if not member_id:
        return None
    with _min_lock:
        if member_id in _min_cache:
            return _min_cache[member_id]
    role = None
    d = get_json_safe(f"{MEMBERS}/Members/{member_id}/Biography")
    posts = dig(d, "value.governmentPosts") or [] if d else []
    current = [p for p in posts if p.get("endDate") is None]
    if current:
        non_whip = [p for p in current if "whip" not in (p.get("name") or "").lower()
                    and "lords commissioner" not in (p.get("name") or "").lower()]
        chosen = (non_whip or current)[0]
        role = chosen.get("name") or "Government minister"
    with _min_lock:
        _min_cache[member_id] = role
    return role


def member_party_key(member_id):
    """Authoritative party for a member (used when the attribution omits it, e.g.
    a minister speaking with no party tag)."""
    if not member_id:
        return None
    d = get_json_safe(f"{MEMBERS}/Members/{member_id}")
    return party_key(dig(d, "value.latestParty.abbreviation")
                     or dig(d, "value.latestParty.name")) if d else None


# ---------------------------------------------------------------------------
# Persisted "what the server has already seen" — for NEW detection
# ---------------------------------------------------------------------------
_state, _state_lock = {}, threading.Lock()


def _load_state():
    global _state
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as f:
            _state = json.load(f)
    except (OSError, ValueError):
        _state = {}


def _save_state():
    # Snapshot the dict to a string WHILE holding the lock (other request threads
    # mutate _state via observe() concurrently — serialising a live dict can raise
    # "dictionary changed size during iteration"). Write the blob outside the lock.
    try:
        with _state_lock:
            blob = json.dumps(_state)
        tmp = STATE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(blob)
        os.replace(tmp, STATE_PATH)
    except (OSError, ValueError, TypeError):
        pass


def observe(bill_id, uid, decision=None):
    """Record that we've seen item `uid` for this bill. Returns
    (observed_iso, first_seen_bool, decision_changed_bool, decision_changed_at_iso).
    `decision_changed_at` is when the decision last changed (or was first recorded),
    so a 24-hour window can surface an amendment that was *decided* in the window even
    though it was tabled earlier."""
    key = str(bill_id)
    now = _now().isoformat()
    with _state_lock:
        b = _state.setdefault(key, {"items": {}, "decisions": {}})
        items, decisions = b["items"], b["decisions"]
        first = uid not in items
        if first:
            items[uid] = now
        observed = items[uid]
        changed = False
        decided_at = None
        if decision is not None:
            rec = decisions.get(uid)
            if rec is None:
                decisions[uid] = {"d": decision, "t": now}
                decided_at = now
            elif isinstance(rec, dict):
                if rec.get("d") != decision:
                    rec["d"], rec["t"], changed = decision, now, True
                decided_at = rec.get("t")
            else:  # migrate legacy string format
                changed = (rec != decision)
                decisions[uid] = {"d": decision, "t": now}
                decided_at = now
    return observed, first, changed, decided_at


# ---------------------------------------------------------------------------
# Bill resolution
# ---------------------------------------------------------------------------
def bill_header(bill_id):
    d = get_json_safe(f"{BILLS}/Bills/{bill_id}")
    if not d:
        return None
    return {
        "billId": bill_id,
        "title": d.get("shortTitle"),
        "longTitle": d.get("longTitle"),
        "house": d.get("currentHouse"),
        "stage": dig(d, "currentStage.description"),
        "isAct": bool(d.get("isAct")),
        "lastUpdate": d.get("lastUpdate"),
        "originatingHouse": d.get("originatingHouse"),
        "url": f"https://bills.parliament.uk/bills/{bill_id}",
        "nextEvent": next_event(bill_id),
        "amendmentsAsAt": latest_amendment_paper(bill_id),
    }


def latest_amendment_paper(bill_id):
    """The most recent dated 'Amendment Paper' for the bill. The Bills API tags no
    date on individual amendments — these cumulative papers are the only official
    dates — so this tells you how current the amendment list is. Returns
    {date, title, url} or None."""
    d = get_json_safe(f"{BILLS}/Bills/{bill_id}/Publications") or {}
    papers = []
    for p in (d.get("publications") or d.get("items") or []):
        if "amendment paper" in str(dig(p, "publicationType.name") or "").lower():
            dt = (p.get("displayDate") or "")[:10]
            if dt:
                links = p.get("links") or []
                papers.append({"date": dt, "title": p.get("title"),
                               "url": links[0].get("url") if links else None})
    if not papers:
        return None
    papers.sort(key=lambda x: x["date"], reverse=True)
    return papers[0]


def next_event(bill_id):
    """The bill's next scheduled event: the earliest FUTURE stage sitting (the Bills
    API lists future committee/report sitting dates under each stage). None if nothing
    is scheduled yet."""
    today = _now().strftime("%Y-%m-%d")
    stages = (get_json_safe(f"{BILLS}/Bills/{bill_id}/Stages?Take=60") or {}).get("items") or []
    upcoming = []
    for s in stages:
        for sit in (s.get("stageSittings") or []):
            dt = (sit.get("date") or "")[:10]
            if dt and dt >= today:
                upcoming.append((dt, s.get("description"), s.get("house")))
    if not upcoming:
        return None
    upcoming.sort()
    dt, desc, house = upcoming[0]
    return {"date": dt, "description": desc, "house": house}


def candidates(match_terms):
    """Live bills (not yet Acts) whose title matches any watch keyword — shown so
    you can bind an as-yet-unintroduced bill once it appears."""
    seen, out = set(), []
    for term in match_terms:
        d = get_json_safe(f"{BILLS}/Bills?SearchTerm={quote(term)}"
                          "&SortOrder=DateUpdatedDescending&Take=12")
        for b in (d.get("items") or []) if d else []:
            bid = b.get("billId")
            if bid in seen:
                continue
            seen.add(bid)
            out.append({
                "billId": bid,
                "title": b.get("shortTitle"),
                "house": b.get("currentHouse"),
                "stage": dig(b, "currentStage.description"),
                "isAct": bool(b.get("isAct")),
                "lastUpdate": b.get("lastUpdate"),
                "matched": term,
            })
    out.sort(key=lambda c: parse_dt(c["lastUpdate"]) or datetime.min, reverse=True)
    return out[:14]


# ---------------------------------------------------------------------------
# Feed 1 — Amendments
# ---------------------------------------------------------------------------
def _gov_tag(amendment):
    """Government amendments are drafted by the Office of the Parliamentary Counsel
    and carry a dNum starting 'opc'; backbench/opposition amendments are drafted by
    House clerks ('hoc'/'hol')."""
    dn = (amendment.get("dNum") or "").lower()
    if dn.startswith("opc"):
        return "Government"
    if dn.startswith(("hoc", "hol")):
        return "Non-government"
    return None


def _amendment_rows(bill_id):
    """EVERY amendment across all stages (list endpoint, fully paginated — no silent
    cap). Returns [(stage, amendment)]. Cached at the HTTP layer, so the amendments
    feed and the vote-subject index share the same fetches."""
    stages = (get_json_safe(f"{BILLS}/Bills/{bill_id}/Stages?Take=60") or {}).get("items") or []

    def count(st):
        d = get_json_safe(f"{BILLS}/Bills/{bill_id}/Stages/{st.get('id')}/Amendments?Take=1")
        return st, ((d or {}).get("totalResults") or 0)

    with ThreadPoolExecutor(max_workers=12) as pool:
        targets = [(st, n) for st, n in pool.map(count, stages) if n > 0]

    def pull(args):
        st, n = args
        got, skip = [], 0
        while skip < n and skip < 4000:            # 4000 = runaway backstop, far above any real bill
            d = get_json_safe(f"{BILLS}/Bills/{bill_id}/Stages/{st.get('id')}"
                              f"/Amendments?Take={AMEND_PAGE}&Skip={skip}")
            items = (d or {}).get("items") or []
            if not items:
                break
            got.extend((st, a) for a in items)
            skip += len(items)
            if len(items) < AMEND_PAGE:
                break
        return got

    rows = []
    with ThreadPoolExecutor(max_workers=10) as pool:
        for chunk in pool.map(pull, targets):
            rows.extend(chunk)
    return rows


def _amendment_index(bill_id):
    """marshalled-list ref (e.g. 'NC13', '38') → amendment, for explaining what a
    division was on."""
    idx = {}
    for st, a in _amendment_rows(bill_id):
        key = (a.get("marshalledListText") or "").upper().replace(" ", "")
        if key and key not in idx:
            idx[key] = {"amendmentId": a.get("amendmentId"), "stageId": st.get("id"),
                        "summary": clean(a.get("summaryText"), 360),
                        "type": a.get("amendmentType")}
    return idx


def fetch_amendments(bill_id, cutoff=None):
    """FAST: built entirely from the amendments LIST endpoint (no per-amendment detail
    calls). The Member's explanatory statement is fetched on demand per card via
    /api/amendment (and disk-cached), so the feed loads in ~one request per stage."""
    rows = _amendment_rows(bill_id)
    cards, mentions = [], []
    for st, a in rows:
        amd_id = a.get("amendmentId")
        decision = a.get("decision")
        # observe every amendment (keeps the NEW-detection snapshot complete)
        observed, first, changed, decided_at = observe(bill_id, f"amd:{amd_id}", decision)
        # keep only those that appeared OR were decided within the window (None = all time)
        if cutoff and not ((observed and observed >= cutoff) or (decided_at and decided_at >= cutoff)):
            continue
        sponsors = [{"name": s.get("name"), "party": party_key(s.get("party")),
                     "lead": bool(s.get("isLead")), "from": s.get("memberFrom")}
                    for s in (a.get("sponsors") or [])]
        lead = next((s for s in sponsors if s["lead"]), (sponsors[0] if sponsors else None))
        num = a.get("marshalledListText") or ""
        kind = a.get("amendmentType") or ""
        is_new_clause = num.upper().startswith(("NC", "NS")) or "AddClause" in kind
        text = clean(a.get("summaryText"), 600)
        card = {
            "feed": "amendment",
            "uid": f"amd:{amd_id}",
            "title": (("New Clause " if is_new_clause else "Amendment ") + num) if num else "Amendment",
            "text": text,
            "billId": bill_id,
            "stageId": st.get("id"),
            "amendmentId": amd_id,
            "stage": st.get("description"),
            "house": st.get("house"),
            "govTag": _gov_tag(a),
            "decision": None if decision == "NoDecision" else decision,
            "decisionExplanation": a.get("decisionExplanation"),
            "lead": lead,
            "sponsors": sponsors,
            "sponsorCount": len(sponsors),
            "url": f"https://bills.parliament.uk/bills/{bill_id}/stages/{st.get('id')}/amendments",
            "observed": observed,
            "isNewServer": first,
            "decisionChanged": changed,
        }
        cards.append(card)
        # watch-term mentions from the amendment text (fast — no detail fetch)
        hits = _watch_hits(text)
        if hits:
            mentions.append({
                "feed": "mention", "uid": f"men:{card['uid']}", "source": "amendment",
                "terms": [t for t, _ in hits], "title": card["title"], "stage": card["stage"],
                "house": card["house"], "passage": _passage(text, hits[0][1]),
                "date": observed, "observed": observed, "url": card["url"],
            })
    cards.sort(key=lambda c: (c["observed"] or "", c["uid"]), reverse=True)
    return cards, mentions[:MENTIONS_TOP]


def amendment_detail(bill_id, stage_id, amendment_id):
    """One amendment's Member's explanatory statement (fetched on demand, disk-cached)."""
    d = get_json_safe(f"{BILLS}/Bills/{bill_id}/Stages/{stage_id}/Amendments/{amendment_id}") or {}
    return {"prefix": d.get("explanatoryTextPrefix") or "Member's explanatory statement",
            "explanatory": clean(d.get("explanatoryText"), 1600)}


# ---------------------------------------------------------------------------
# Feed — Hansard speeches → ministerial statements + watch-term mentions
#
# Approach (verified): a generic title like "Health Bill" matches ~100k incidental
# contributions, so we DON'T keyword-sample speeches. Instead we (1) find the bill's
# actual debate sittings via /search/debates.json, then (2) pull each sitting in
# full via /debates/debate/{ext}.json and read every contribution. The debate-detail
# AttributedTo carries the speaker's office ("The Minister for Secondary Care
# (Karin Smyth)"), and we confirm minister status against the Members API.
# ---------------------------------------------------------------------------
_COMMIT_PATTERNS = [
    # explicit commitment / assurance / undertaking / guarantee
    r"\bI (can |would |am happy to |am willing to )?commit\b",
    r"\bI am committed\b", r"\bwe are committed\b", r"\bwe commit\b",
    r"\bthe Government (is|are) committed\b", r"\bthe Government commits?\b",
    r"\bI undertake\b", r"\bmy undertaking\b", r"\bthe Government undertakes?\b",
    r"\bI can confirm\b", r"\bI can assure\b", r"\bI can reassure\b", r"\bI can guarantee\b",
    r"\bI am happy to (confirm|commit|give|reassure|assure|provide|agree)\b",
    r"\bI (can |will |would )?(give|offer|provide) [^.]{0,45}?(commitment|assurance|undertaking|guarantee)",
    r"\bI give (the House|the Committee|the noble|him|her|them|you|hon)[^.]{0,30}?(commitment|assurance|undertaking)",
    # promised future action — "will" paired with a doing-verb (avoids bare "I will")
    r"\b(I|we) will (look|consider|reflect|review|examine|explore|consult|write|meet|engage|work|return|come back|take (this|that|it) ?away|take on board|set out|publish|report back|update|provide|ensure|bring forward|table|introduce|address|legislate|act)\b",
    r"\bthe Government will (bring forward|publish|consult|review|consider|introduce|table|set out|ensure|provide|legislate|act|look|work|engage)\b",
    r"\bthe Government intends?\b", r"\bthe Government plans?\b", r"\bwe intend to\b",
    r"\bI am minded to\b", r"\bI would be (happy|willing|glad) to\b",
    r"\bwe will look (at|again|into)\b",
    # timing markers ministers use when promising to return to a point
    r"\bon Report\b", r"\bat a later stage\b", r"\bbefore (Report|Committee|Third Reading)\b",
    r"\bahead of (Report|Committee|Third Reading)\b", r"\bby Report\b", r"\bin due course\b",
    r"\bin the coming (days|weeks|months)\b", r"\bat a later date\b",
]
_COMMIT_RE = re.compile("(?:" + "|".join(_COMMIT_PATTERNS) + ")", re.I)
# Context for a committee division: the question put + the clause/amendment it was on.
_QPUT = re.compile(r"Question put,?\s*That [^.]*\.", re.I)
_DIV_REF = re.compile(r"(New [Cc]lause \d+|Amendment \d+|NC ?\d+|Clause \d+)")
_EVIDENCE_Q = re.compile(r"^Q\d*[\s ]")   # committee oral-evidence question marker

# Ministerial / law-officer office titles, used as a fallback when a contribution
# has no MemberId (e.g. a peer minister) — matched against the speaker attribution.
_ROLE_RE = re.compile(
    r"\b(Secretary of State|Minister of State|Minister for|Parliamentary Under-Secretary"
    r"|Parliamentary Secretary|Solicitor General|Attorney General|Advocate General"
    r"|Lord Chancellor|Chancellor of the Exchequer|Financial Secretary|Economic Secretary"
    r"|Exchequer Secretary|Paymaster General|Chief Secretary|Lord Privy Seal"
    r"|Leader of the House|Deputy Prime Minister|Prime Minister|the Minister)\b", re.I)

_PROCEDURAL = {"the chair", "the chairman", "the deputy speaker", "the speaker",
               "the temporary chair", "the first deputy chairman", "the second deputy chairman",
               "several hon. members", "hon. members", "the deputy chairman", "madam deputy speaker",
               "mr deputy speaker"}


def _norm_title(t):
    """Normalise a bill/debate title for comparison: drop [HL]/[Lords], drop any
    parentheticals (sittings, scope clauses), drop anything after a colon."""
    t = (t or "").lower()
    t = re.sub(r"\[[^\]]*\]", " ", t)
    t = re.sub(r"\([^)]*\)", " ", t)
    t = t.split(":")[0]
    t = re.sub(r"[^a-z0-9 ]", " ", t)
    return _WS_RE.sub(" ", t).strip()


def _bill_matches(title, core):
    """Does a debate/division title belong to the bill whose normalised title is
    `core`? Strict enough that 'Health Bill' won't swallow 'Mental Health Bill' — and
    won't match a strictly SHORTER title like a bare 'Health' either (we require the
    title to be the bill or a longer variant of it, never a truncation)."""
    n = _norm_title(title)
    if not n or not core:
        return False
    return n == core or n.startswith(core + " ")


def _role_from_attr(attr):
    if not attr:
        return None
    m = _ROLE_RE.search(attr)
    return strip_parens(attr) if (m and "(" in attr) else (m.group(0) if m else None)


_WORD_SPAN = re.compile(r"\S+")


def _passage(text, at, words=40):
    """A ~`words`-word snippet centred on character position `at`, so there's real
    context on BOTH sides of the matched term/phrase."""
    if not text:
        return ""
    spans = [(m.start(), m.group(0)) for m in _WORD_SPAN.finditer(text)]
    if not spans:
        return ""
    idx = 0
    for k, (s, _w) in enumerate(spans):
        if s <= at:
            idx = k
        else:
            break
    half = words // 2
    lo = max(0, idx - half)
    hi = min(len(spans), lo + words)
    snippet = " ".join(w for _s, w in spans[lo:hi])
    return ("… " if lo > 0 else "") + snippet + (" …" if hi < len(spans) else "")


def _opening(text, words=40):
    """The first ~`words` words of `text` (used where there's no specific term to
    centre on, e.g. a ministerial response)."""
    toks = (text or "").split()
    return " ".join(toks[:words]) + (" …" if len(toks) > words else "")


def _watch_hits(text):
    """Whole-word watch-term matches in `text` → [(term, position)], deduped by term,
    in order of first appearance (capped). None if no matches."""
    if not text:
        return None
    hits, seen = [], set()
    for rx in (_WATCH_CI, _WATCH_CS):
        if not rx:
            continue
        for m in rx.finditer(text):
            t = m.group(0)
            k = t.lower()
            if k not in seen:
                seen.add(k)
                hits.append((t, m.start()))
    if not hits:
        return None
    hits.sort(key=lambda x: x[1])
    return hits[:10]


def _discover_debates(bill_title, since_str):
    """The bill's actual debate sittings (low-noise: matches debate TITLES)."""
    term = _WS_RE.sub(" ", _PAREN_RE.sub(" ", bill_title)).strip()  # drop scope parens for search
    u = (f"{HANSARD}/search/debates.json?queryParameters.searchTerm={quote(term)}"
         f"&queryParameters.take=40&queryParameters.orderBy=SittingDateDesc")
    if since_str:
        u += f"&queryParameters.startDate={since_str}"
    core = _norm_title(bill_title)
    found = {}
    for r in ((get_json_safe(u) or {}).get("Results") or []):
        ext = r.get("DebateSectionExtId")
        if ext and ext not in found and _bill_matches(r.get("Title"), core):
            found[ext] = {"ext": ext, "title": r.get("Title"),
                          "house": r.get("House"), "date": r.get("SittingDate")}
    return list(found.values())[:25]


def _pull_debates(bill_title, since_str):
    """Discover the bill's sittings and pull each one's full item list (cached, so
    the speeches and committee-division passes share the same fetches)."""
    debates = _discover_debates(bill_title, since_str)

    def pull(dbt):
        d = get_json_safe(f"{HANSARD}/debates/debate/{dbt['ext']}.json")
        return dbt, ((d or {}).get("Items") or [])

    with ThreadPoolExecutor(max_workers=12) as pool:
        return list(pool.map(pull, debates))


def fetch_speeches(bill_id, bill_title, since_str):
    pairs = _pull_debates(bill_title, since_str)
    raw = [(dbt, i) for dbt, items in pairs for i in items
           if i.get("Value") and i.get("AttributedTo") and i.get("ItemType") == "Contribution"]

    # classify each unique speaker (Members API, cached) in parallel
    ids = {i.get("MemberId") for _d, i in raw if i.get("MemberId")}
    with ThreadPoolExecutor(max_workers=12) as pool:
        list(pool.map(minister_role, ids))

    commitments, mentions, seen = [], [], set()
    for dbt, i in raw:
        attr = i.get("AttributedTo") or ""
        name = strip_parens(attr)
        mid = i.get("MemberId")
        text = clean(i.get("Value"), 100000)
        if not text:
            continue
        ext = i.get("ExternalId") or i.get("ItemId")
        sd = (dbt["date"] or "")[:10]
        link = f"https://hansard.parliament.uk/{dbt['house']}/{sd}/debates/{dbt['ext']}/debate"
        if ext:
            link += f"#contribution-{ext}"
        pk = party_from_attributed(attr) or (member_party_key(mid) if mid else None)
        role = (minister_role(mid) if mid else None) or _role_from_attr(attr)

        if name.lower() in _PROCEDURAL:        # the Chair / Deputy Speaker = procedural
            continue
        is_evidence_q = bool(_EVIDENCE_Q.match(text))   # a committee oral-evidence question

        # WATCH-TERM mentions — ANY contribution in this bill's debates (minister,
        # backbencher, opposition or witness) that uses a watch term.
        hits = _watch_hits(text)
        if hits:
            muid = f"men:{ext}"
            if muid not in seen:
                seen.add(muid)
                observe(bill_id, muid)
                mentions.append({
                    "feed": "mention", "uid": muid,
                    "source": "ministerial" if role else "debate",
                    "terms": [t for t, _ in hits], "member": name, "party": pk,
                    "role": role, "house": dbt["house"],
                    "passage": _passage(text, hits[0][1]),
                    "debate": dbt["title"], "date": dbt["date"], "url": link,
                })

        # Ministerial statements feed (commitments / responses / evidence questions)
        if role:
            if is_evidence_q:
                kind, m = "evidence", None
            else:
                m = _COMMIT_RE.search(text)
                if m:
                    kind = "commitment"
                elif len(text) >= MINISTER_MIN_CHARS:
                    kind = "response"
                else:
                    continue
            uid = f"con:{ext}"
            if uid in seen:
                continue
            seen.add(uid)
            observed, first, *_ = observe(bill_id, uid)
            commitments.append({
                "feed": "commitment", "uid": uid, "kind": kind,
                "member": name, "party": pk, "role": role, "house": dbt["house"],
                "hasCommitment": bool(m),
                "phrase": m.group(0) if m else None,
                "passage": _passage(text, m.start()) if m else _opening(text, 40),
                "debate": dbt["title"], "date": dbt["date"], "url": link,
                "observed": observed, "isNewServer": first, "length": len(text),
            })

    # ministerial: commitments first, then responses, then evidence questions; newest first
    rank = {"commitment": 3, "response": 2, "evidence": 1}
    commitments.sort(key=lambda x: (rank.get(x.get("kind"), 0), x["date"] or "", x["length"]), reverse=True)
    mentions.sort(key=lambda x: x["date"] or "", reverse=True)
    return commitments[:MINISTER_TOP], mentions[:MENTIONS_TOP]


# ---------------------------------------------------------------------------
# Feed 2b — Divisions (recorded votes) on the bill
# ---------------------------------------------------------------------------
_NUM_RE = re.compile(r"(New Clause|New Schedule|Amendment|NC|NS)\s*(\d+)", re.I)


def _vote_subject(bill_id, idx, *labels):
    """What a division was substantively ON: parse the New Clause / Amendment number
    from the division title/question, look it up in the bill's amendments, and return
    that amendment's Member's explanatory statement (or its marshalled text)."""
    for lab in labels:
        if not lab:
            continue
        m = _NUM_RE.search(lab)
        if not m:
            continue
        kind, n = m.group(1).lower(), m.group(2)
        key = ("NC" + n if kind in ("new clause", "nc")
               else "NS" + n if kind in ("new schedule", "ns") else n)
        hit = idx.get(key)
        if not hit:
            continue
        det = get_json_safe(f"{BILLS}/Bills/{bill_id}/Stages/{hit['stageId']}"
                            f"/Amendments/{hit['amendmentId']}") or {}
        expl = clean(det.get("explanatoryText"), 600)
        return {"ref": key, "text": expl or hit["summary"]}
    return None


def _committee_divisions(bill_id, bill_title, since_str, idx):
    """Public Bill / Grand Committee divisions are NOT in the Votes API — they live
    in the committee Hansard as ItemType=='Division' items, e.g. Value
    '3|0|6|9|The Committee divided:|Question accordingly negatived.' (ayes/noes sit
    just before the 'divided' marker, the outcome just after). We also walk back to
    the 'Question put, That…' and the New clause/Amendment it was on for a label."""
    out = []
    for dbt, items in _pull_debates(bill_title, since_str):
        # ONLY Commons Public Bill Committee sittings ("(Nth sitting)") — those are the
        # divisions the Votes API omits. Floor divisions (2nd reading / Report / CWH)
        # are already returned by the Votes API above, so skip them here to avoid dupes.
        if "sitting" not in (dbt.get("title") or "").lower():
            continue
        items = sorted(items, key=lambda i: i.get("OrderInSection") or 0)
        for pos, i in enumerate(items):
            if i.get("ItemType") != "Division":
                continue
            fields = (i.get("Value") or "").split("|")
            anchor = next((k for k, f in enumerate(fields) if "divided" in f.lower()), None)
            if anchor is None or anchor < 2:
                continue
            try:
                ayes = int(re.sub(r"\D", "", fields[anchor - 2]))
                noes = int(re.sub(r"\D", "", fields[anchor - 1]))
            except (ValueError, IndexError):
                continue
            outcome = clean(fields[anchor + 1]) if len(fields) > anchor + 1 else ""
            question, ref = "", ""
            for j in range(pos - 1, max(-1, pos - 16), -1):
                if items[j].get("ItemType") != "Contribution":
                    continue
                v = clean(items[j].get("Value"), 400)
                if not question:
                    mq = _QPUT.search(v)
                    if mq:
                        question = mq.group(0)
                if not ref:
                    mr = _DIV_REF.search(v)
                    if mr:
                        ref = mr.group(0)
                if question and ref:
                    break
            title = (ref + " — " if ref else "") + (question or "Committee division")
            ext = i.get("ExternalId") or i.get("ItemId")
            sd = (dbt["date"] or "")[:10]
            link = f"https://hansard.parliament.uk/{dbt['house']}/{sd}/debates/{dbt['ext']}/debate"
            if ext:
                link += f"#contribution-{ext}"
            agreed = "agreed" in outcome.lower()
            result = ("Agreed" if agreed else
                      ("Negatived" if "negativ" in outcome.lower() else
                       (outcome or ("Passed" if ayes > noes else "Rejected"))))
            observed, first, *_ = observe(bill_id, f"divx:{ext}")
            out.append({
                "feed": "division", "uid": f"divx:{ext}", "house": dbt["house"],
                "title": clean(title, 170), "date": dbt["date"],
                "ayes": ayes, "noes": noes, "result": result, "committee": True,
                "subject": _vote_subject(bill_id, idx, ref, question),
                "url": link, "observed": observed, "isNewServer": first,
            })
    return out


def fetch_divisions(bill_id, bill_title, since_str):
    core = _norm_title(bill_title)
    idx = _amendment_index(bill_id)        # to explain what each vote was on
    out = []

    c = (f"https://commonsvotes-api.parliament.uk/data/divisions.json/search"
         f"?queryParameters.searchTerm={quote(bill_title)}&queryParameters.take={DIVISION_TAKE}&queryParameters.skip=0")
    if since_str:
        c += f"&queryParameters.startDate={since_str}"
    for d in (get_json_safe(c) or []):
        title = d.get("Title") or ""
        if not _bill_matches(title, core):
            continue
        did = d.get("DivisionId")
        observed, first, *_ = observe(bill_id, f"divc:{did}")
        out.append({
            "feed": "division", "uid": f"divc:{did}", "house": "Commons",
            "title": title, "date": d.get("Date"),
            "ayes": d.get("AyeCount"), "noes": d.get("NoCount"),
            "result": "Passed" if (d.get("AyeCount") or 0) > (d.get("NoCount") or 0) else "Rejected",
            "subject": _vote_subject(bill_id, idx, title),
            "url": f"https://votes.parliament.uk/Votes/Commons/Division/{did}" if did else "",
            "observed": observed, "isNewServer": first,
        })

    l = (f"https://lordsvotes-api.parliament.uk/data/Divisions/search"
         f"?SearchTerm={quote(bill_title)}&take={DIVISION_TAKE}&skip=0")
    if since_str:
        l += f"&StartDate={since_str}"
    for d in (get_json_safe(l) or []):
        title = d.get("title") or ""
        if not _bill_matches(title, core):
            continue
        did = d.get("divisionId")
        ayes, noes = d.get("memberContentCount"), d.get("memberNotContentCount")
        observed, first, *_ = observe(bill_id, f"divl:{did}")
        out.append({
            "feed": "division", "uid": f"divl:{did}", "house": "Lords",
            "title": clean(title, 200) + (" — " + clean(d.get("amendmentMotionNotes"), 140)
                                          if d.get("amendmentMotionNotes") else ""),
            "date": d.get("date"),
            "ayes": ayes, "noes": noes,
            "result": ("Government win" if d.get("isGovernmentWin")
                       else ("Content" if (ayes or 0) > (noes or 0) else "Not content")),
            "subject": _vote_subject(bill_id, idx, title, d.get("amendmentMotionNotes")),
            "url": f"https://votes.parliament.uk/Votes/Lords/Division/{did}" if did else "",
            "observed": observed, "isNewServer": first,
        })

    # committee-stage divisions (from the Hansard transcript — not in the Votes API)
    try:
        out.extend(_committee_divisions(bill_id, bill_title, since_str, idx))
    except Exception:
        pass

    out.sort(key=lambda x: x["date"] or "", reverse=True)
    return out


# ---------------------------------------------------------------------------
# Track one bill — assemble all feeds
# ---------------------------------------------------------------------------
def track_bill(bill_id, since_days, which=None):
    """Assemble the requested feeds for a bill. `which` is a set drawn from
    {amendments, speeches, divisions}; the frontend asks for them separately so
    each renders as soon as it's ready (amendments + votes are quick, the full
    debate scan for speeches is slower)."""
    which = which or {"amendments", "speeches", "divisions"}
    since_str = cutoff = None
    if since_days and since_days > 0:
        since_str = (_now() - timedelta(days=since_days)).strftime("%Y-%m-%d")
        # amendments have no date, so filter them by when the SERVER first saw / last
        # saw a decision change them (an ISO timestamp comparable to `observed`).
        cutoff = (_now() - timedelta(days=since_days)).isoformat()

    header = bill_header(bill_id)
    if not header:
        return {"error": "bill not found", "billId": bill_id}
    title = header["title"] or ""

    feeds, errors = {}, {}
    with ThreadPoolExecutor(max_workers=3) as pool:
        fut = {}
        if "amendments" in which:
            fut["amendments"] = pool.submit(fetch_amendments, bill_id, cutoff)
        if "speeches" in which:
            fut["speeches"] = pool.submit(fetch_speeches, bill_id, title, since_str)
        if "divisions" in which:
            fut["divisions"] = pool.submit(fetch_divisions, bill_id, title, since_str)
        for name, f in fut.items():
            try:
                if name == "speeches":
                    feeds["commitments"], sp_men = f.result()
                    feeds.setdefault("mentions", []).extend(sp_men)
                elif name == "amendments":
                    cards, amd_men = f.result()
                    feeds["amendments"] = cards
                    feeds.setdefault("mentions", []).extend(amd_men)
                else:
                    feeds[name] = f.result()
            except Exception as e:
                if name == "speeches":
                    feeds.setdefault("commitments", [])
                else:
                    feeds.setdefault(name, [])
                errors[name] = f"{type(e).__name__}: {e}"

    _save_state()
    return {
        "billId": bill_id,
        "header": header,
        "feeds": feeds,
        "counts": {k: len(v) for k, v in feeds.items()},
        "errors": errors,
        "fetched_at": _now().isoformat(),
    }


# ---------------------------------------------------------------------------
# HTTP server
# ---------------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def _send(self, code, body, ctype):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code, obj):
        self._send(code, json.dumps(obj).encode("utf-8"), "application/json; charset=utf-8")

    def do_GET(self):
        parsed = urlparse(self.path)
        qs = parse_qs(parsed.query)
        path = parsed.path

        if path in ("/", "/index.html"):
            try:
                with open(os.path.join(HERE, "index.html"), "rb") as f:
                    self._send(200, f.read(), "text/html; charset=utf-8")
            except OSError:
                self._send(500, b"index.html not found next to the script.", "text/plain")
            return

        if path == "/api/health":
            self._json(200, {"ok": True})
            return

        if path == "/api/watchlist":
            self._json(200, {"bills": [
                {"key": b["key"], "label": b["label"], "billId": b["billId"]} for b in WATCHLIST
            ], "watchTerms": WATCH_TERMS})
            return

        if path == "/api/candidates":
            key = qs.get("key", [""])[0]
            cfg = WATCH.get(key)
            if not cfg:
                self._json(404, {"error": "unknown bill key"})
                return
            self._json(200, {"key": key, "candidates": candidates(cfg["match"])})
            return

        if path == "/api/explanatory":
            # Second-phase, non-blocking: the Member's explanatory statement for every
            # amendment currently shown. The browser fetches this AFTER the amendments
            # render, then patches the notes in inline. Details are disk-cached, so this
            # is instant on later loads.
            key = qs.get("key", [""])[0]
            cfg = WATCH.get(key)
            try:
                bid = int(qs.get("billId", [""])[0])
            except (ValueError, TypeError):
                bid = cfg["billId"] if cfg else None
            if not bid:
                self._json(200, {"explanatory": {}})
                return
            try:
                since = int(qs.get("since", ["1"])[0])
            except ValueError:
                since = 1
            cutoff = (_now() - timedelta(days=since)).isoformat() if since > 0 else None
            try:
                cards, _m = fetch_amendments(bid, cutoff)
                targets = [(c["stageId"], c["amendmentId"]) for c in cards
                           if c.get("stageId") and c.get("amendmentId")]
                out = {}
                with ThreadPoolExecutor(max_workers=16) as pool:
                    for aid, det in pool.map(lambda t: (t[1], amendment_detail(bid, t[0], t[1])), targets):
                        if det.get("explanatory"):
                            out[str(aid)] = det
                self._json(200, {"explanatory": out})
            except Exception as e:
                self._json(500, {"error": f"{type(e).__name__}: {e}"})
            return

        if path == "/api/track":
            key = qs.get("key", [""])[0]
            cfg = WATCH.get(key)
            # explicit billId (a binding chosen in the browser) overrides config
            try:
                bid = int(qs.get("billId", [""])[0])
            except (ValueError, TypeError):
                bid = cfg["billId"] if cfg else None
            if not bid:
                self._json(200, {"key": key, "resolved": False,
                                 "label": cfg["label"] if cfg else key,
                                 "candidates": candidates(cfg["match"]) if cfg else []})
                return
            try:
                since = int(qs.get("since", ["30"])[0])
            except ValueError:
                since = 30
            # only the three real feed groups; an absent/empty param means "all"
            requested = {s for s in (qs.get("feeds", [""])[0]).split(",") if s}
            which = (requested & {"amendments", "speeches", "divisions"}) or None
            try:
                data = track_bill(bid, since, which)
                data["key"] = key
                data["resolved"] = "error" not in data
                if cfg:
                    data["label"] = cfg["label"]
                self._json(200, data)
            except Exception as e:
                self._json(500, {"error": f"{type(e).__name__}: {e}"})
            return

        self._send(404, b"Not found", "text/plain")


def find_port(start):
    for p in range(start, start + 20):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            if s.connect_ex((HOST, p)) != 0:
                return p
    return start


def main():
    _load_state()
    port = PORT if HOSTED else find_port(PORT)
    url = f"http://{HOST}:{port}"
    server = ThreadingHTTPServer((HOST, port), Handler)
    print("\n  🏛️  UK Parliament Bill Tracker is running")
    print(f"      → {url}")
    print("      Tracking amendments · ministerial commitments + votes · watch-term mentions")
    print("      Press Ctrl+C here to stop.\n", flush=True)
    if not HOSTED:
        try:
            webbrowser.open(url)
        except Exception:
            pass
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n  Stopped. Bye.\n")
        server.shutdown()


if __name__ == "__main__":
    sys.exit(main())
