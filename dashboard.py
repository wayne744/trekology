#!/usr/bin/env python3
"""
Trek-Z Funnel Dashboard, Day 5 of the 5 Day Customer Challenge.

Serves a live funnel + A/B dashboard on http://localhost:7775/.
Reads Klaviyo (opt-ins, audience, email) and Shopify (scans, page visits,
coupon redemptions). Every source is optional and fails soft: a missing key
just makes that stage read "check connection", the rest still render.

Run:  python3 dashboard.py
Stop: Ctrl+C
"""

import os
import re
import json
import math
import time
import base64
import hashlib
import secrets
import threading
import webbrowser
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError

try:
    from dotenv import load_dotenv
    # Load .env from this file's directory, not the current working directory,
    # so the dashboard finds its secrets no matter where it is launched from.
    load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))
except Exception:
    pass  # dotenv is optional; env vars may already be set (e.g. on a host)

# ----------------------------------------------------------------------------
# Config
# ----------------------------------------------------------------------------
HOST = os.getenv("HOST", "127.0.0.1")
PORT = int(os.getenv("PORT", "7775"))
IS_LOCAL = HOST in ("127.0.0.1", "localhost", "")

DASH_PASSWORD = os.getenv("DASHBOARD_PASSWORD", "").strip()
SESSION_SECRET = os.getenv("SESSION_SECRET", "").strip()

KLAVIYO_API_KEY = os.getenv("KLAVIYO_API_KEY", "").strip()
KLAVIYO_REVISION = os.getenv("KLAVIYO_REVISION", "2024-10-15").strip()
KLAVIYO_LIST_ID = os.getenv("KLAVIYO_LIST_ID", "").strip()
KLAVIYO_CONVERSION_METRIC_ID = os.getenv("KLAVIYO_CONVERSION_METRIC_ID", "").strip()
KLAVIYO_SUBSCRIBE_METRIC_ID = os.getenv("KLAVIYO_SUBSCRIBE_METRIC_ID", "").strip()
KLAVIYO_AMAZON_SEGMENT_ID = os.getenv("KLAVIYO_AMAZON_SEGMENT_ID", "").strip()
KLAVIYO_BASE_URL = (os.getenv("KLAVIYO_BASE_URL", "").strip() or "https://a.klaviyo.com").rstrip("/")

SHOPIFY_STORE = os.getenv("SHOPIFY_STORE", "").strip()
SHOPIFY_ACCESS_TOKEN = os.getenv("SHOPIFY_ACCESS_TOKEN", "").strip()
SHOPIFY_API_VERSION = os.getenv("SHOPIFY_API_VERSION", "2024-10").strip()
SHOPIFY_BASE_URL = os.getenv("SHOPIFY_BASE_URL", "").strip()

OFFER_DISCOUNT_CODE = os.getenv("OFFER_DISCOUNT_CODE", "").strip()
ASIN = os.getenv("ASIN", "").strip()

try:
    KLAVIYO_AMAZON_SEGMENTS = json.loads(os.getenv("KLAVIYO_AMAZON_SEGMENTS", "") or "{}")
    if not isinstance(KLAVIYO_AMAZON_SEGMENTS, dict):
        KLAVIYO_AMAZON_SEGMENTS = {}
except Exception:
    KLAVIYO_AMAZON_SEGMENTS = {}

try:
    # Optional {insert_id: segment_id} map. When an insert's id is present here,
    # its opt-in count comes from that saved segment's profile_count (exact, no
    # page-size cap) instead of the $source profiles-filter fallback.
    INSERT_SEGMENT_IDS = json.loads(os.getenv("INSERT_SEGMENT_IDS", "") or "{}")
    if not isinstance(INSERT_SEGMENT_IDS, dict):
        INSERT_SEGMENT_IDS = {}
except Exception:
    INSERT_SEGMENT_IDS = {}

APP_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.getenv("DATA_DIR", "").strip() or APP_DIR
UPLOADS_DIR = os.path.join(DATA_DIR, "uploads")
os.makedirs(UPLOADS_DIR, exist_ok=True)

REVIEW_LINK = "https://www.amazon.com/review/create-review?asin=%s" % ASIN if ASIN else ""

# Landing / offer page filenames the dashboard serves (public, no password).
FUNNEL_PAGES = [
    "trekology-video.html", "trekology-download.html", "trekology-offer.html",
    "trekology-welcome.html", "trekology-trail-tips-guide.html",
]

# ----------------------------------------------------------------------------
# Benchmarks (held as constants; sources noted in the walkthrough)
# ----------------------------------------------------------------------------
# Between-step funnel benchmarks (low, high) as percentages.
STEP_BENCHMARKS = {
    "visits":       (85, 97),   # Inserts scanned -> Page visits
    "optins":       (25, 45),   # Page visits -> Opt-ins
    "offer_clicks": (10, 25),   # Opt-ins -> Offer clicks
    "review_clicks": (3, 8),    # Opt-ins -> Review link clicks (non-adjacent denom)
    "est_reviews":  (15, 35),   # Review link clicks -> Est. reviews
}
REVIEW_CLICK_RATE = 0.25   # est. reviews = ~25% of review-link clickers
OPTIN_FLOOR = 20.0         # below this on every insert -> "hook not landing"

# Email benchmarks (ecommerce flow emails), percentages.
EMAIL_OPEN_HEALTHY = (40, 55)
EMAIL_OPEN_FLOOR = 30
EMAIL_CTR_HEALTHY = (3, 6)
EMAIL_CTR_FLOOR = 2

# Optional program-level scan-rate benchmarks by category (low, high).
SCAN_BENCHMARKS = {
    "high_ticket":    {"label": "High ticket", "low": 10, "high": 18, "note": "Higher-value buyers scan more."},
    "electronics":    {"label": "Electronics", "low": 8,  "high": 15, "note": "Setup-driven scans."},
    "beauty":         {"label": "Beauty", "low": 7, "high": 12, "note": "Avg around 10.8%."},
    "health_wellness": {"label": "Health & wellness", "low": 7, "high": 12, "note": "Avg around 9.2%."},
    "fitness":        {"label": "Fitness & outdoors", "low": 7, "high": 11, "note": "Trek-Z sits here."},
    "kitchen":        {"label": "Kitchen", "low": 5, "high": 10, "note": ""},
    "apparel":        {"label": "Apparel", "low": 5, "high": 10, "note": "Avg around 10.1%."},
    "commodity":      {"label": "Commodity / low cost", "low": 2, "high": 6, "note": "Low motivation to scan."},
    "other":          {"label": "Other", "low": 5, "high": 12, "note": "General range."},
}

# ----------------------------------------------------------------------------
# JSON state helpers (all under DATA_DIR so a mounted disk persists them)
# ----------------------------------------------------------------------------
_state_lock = threading.Lock()


def _path(name):
    return os.path.join(DATA_DIR, name)


def load_json(name, default):
    try:
        with open(_path(name), "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def save_json(name, data):
    with _state_lock:
        tmp = _path(name) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp, _path(name))


def default_inserts():
    # Seeded for Trek-Z: two inserts, each pointing at its own landing page.
    # Attribution here is by landing-page PATH (the QR URLs carry no utm_content),
    # so each insert id maps to the page path it drives.
    # source_label = the exact Klaviyo profile properties["$source"] value the live
    # opt-in form writes on submit (confirmed 2026-07-20 by a real signup on each
    # page). No insert_variant property is written anywhere upstream; $source is
    # the only field that actually distinguishes the two forms today.
    return {
        "products": [{"slug": "trek-z", "label": "Trek-Z Cork Poles"}],
        "inserts": {
            "trek-z": [
                {"id": "insert-a", "name": "Video setup hook", "note": "QR to /trek-z-setup (video landing)",
                 "image": "", "path": "/trek-z-setup", "source_label": "Trek-Z setup video opt-in"},
                {"id": "insert-b", "name": "Trail guide hook", "note": "QR to /trek-z-challenge (download landing)",
                 "image": "", "path": "/trek-z-challenge", "source_label": "Trail Tips Guide opt-in"},
            ]
        },
        "quick_links": [],
    }


# ----------------------------------------------------------------------------
# Auth
# ----------------------------------------------------------------------------
def session_token():
    """Deterministic from the password so it survives restarts and free-tier sleep.
    Changing the password rotates it (logs everyone out), which is the wanted behavior."""
    if DASH_PASSWORD:
        raw = ("funnel-dashboard-session::" + SESSION_SECRET + "::" + DASH_PASSWORD).encode()
        return hashlib.sha256(raw).hexdigest()
    return secrets.token_hex(16)


SESSION_TOKEN = session_token()
COOKIE_MAX_AGE = 60 * 60 * 24 * 30  # 30 days


def cookie_header():
    secure = "" if IS_LOCAL else " Secure;"
    return ("dash_session=%s; Path=/; Max-Age=%d; HttpOnly; SameSite=Lax;%s"
            % (SESSION_TOKEN, COOKIE_MAX_AGE, secure))


def logout_cookie_header():
    secure = "" if IS_LOCAL else " Secure;"
    return "dash_session=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax;%s" % secure


def is_authed(handler):
    if not DASH_PASSWORD:
        return True  # no password set -> open (announced at startup)
    cookies = handler.headers.get("Cookie", "") or ""
    for part in cookies.split(";"):
        if "=" in part:
            k, v = part.strip().split("=", 1)
            if k == "dash_session" and secrets.compare_digest(v, SESSION_TOKEN):
                return True
    return False


# ----------------------------------------------------------------------------
# HTTP fetch helpers
# ----------------------------------------------------------------------------
def http_json(url, method="GET", headers=None, body=None, timeout=25):
    data = None
    if body is not None:
        data = json.dumps(body).encode()
    req = Request(url, data=data, method=method, headers=headers or {})
    with urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8")
        return json.loads(raw) if raw else {}


def klaviyo_headers(post=False):
    h = {
        "Authorization": "Klaviyo-API-Key %s" % KLAVIYO_API_KEY,
        "revision": KLAVIYO_REVISION,
        "accept": "application/json",
    }
    if post:
        h["content-type"] = "application/json"
    return h


def klaviyo_get(path):
    return http_json(KLAVIYO_BASE_URL + path, headers=klaviyo_headers())


def klaviyo_post(path, body):
    return http_json(KLAVIYO_BASE_URL + path, method="POST",
                     headers=klaviyo_headers(post=True), body=body)


def shopify_base():
    if SHOPIFY_BASE_URL:
        return SHOPIFY_BASE_URL.rstrip("/")
    return "https://%s/admin/api/%s" % (SHOPIFY_STORE, SHOPIFY_API_VERSION)


def shopify_graphql(query, variables=None):
    url = shopify_base() + "/graphql.json"
    headers = {
        "X-Shopify-Access-Token": SHOPIFY_ACCESS_TOKEN,
        "content-type": "application/json",
        "accept": "application/json",
    }
    return http_json(url, method="POST", headers=headers,
                     body={"query": query, "variables": variables or {}})


# ----------------------------------------------------------------------------
# Statistics: two-proportion z-test, all stdlib
# ----------------------------------------------------------------------------
def normal_sf(z):
    return 0.5 * math.erfc(z / math.sqrt(2))


def two_proportion_test(c1, n1, c2, n2):
    """Return dict with p (two-tailed), confidence %, significant flag.
    c=conversions, n=sample. None-safe: needs positive samples."""
    if not n1 or not n2 or n1 <= 0 or n2 <= 0:
        return {"p": None, "confidence": None, "significant": False}
    p1, p2 = c1 / n1, c2 / n2
    p_pool = (c1 + c2) / (n1 + n2)
    se = math.sqrt(p_pool * (1 - p_pool) * (1 / n1 + 1 / n2))
    if se == 0:
        return {"p": None, "confidence": None, "significant": False}
    z = abs(p1 - p2) / se
    p = 2 * normal_sf(z)
    return {"p": round(p, 4), "confidence": round((1 - p) * 100, 1),
            "significant": p <= 0.05}


# ----------------------------------------------------------------------------
# Klaviyo fetchers (each returns (value, error_or_None))
# ----------------------------------------------------------------------------
def kl_ready():
    return bool(KLAVIYO_API_KEY)


def fetch_segment_count(segment_id, _retried=False):
    if not kl_ready() or not segment_id:
        return None, "no segment configured"
    try:
        path = "/api/segments/%s/?additional-fields[segment]=profile_count" % segment_id
        r = klaviyo_get(path)
        return r.get("data", {}).get("attributes", {}).get("profile_count"), None
    except HTTPError as e:
        if e.code == 429 and not _retried:
            time.sleep(0.6)  # one quick retry past a transient burst-limit hit
            return fetch_segment_count(segment_id, _retried=True)
        return None, str(e)
    except Exception as e:
        return None, str(e)


def fetch_optins_by_variant(insert_id, source_label=None, segment_id=None):
    """Count profiles that opted in through one insert's landing page.

    Confirmed 2026-07-20: Klaviyo's Profiles API does not support filtering on
    ANY custom property (not insert_variant, not $source, not anything else,
    a live 400 spells out the full filterable-field allowlist and properties.*
    is not on it). So the only correct, scalable source for this number is a
    saved segment's profile_count (exact, no page-size cap), the same pattern
    fetch_segment_count already uses for the Amazon audience count. Until a
    segment exists for this insert, be honest that the number isn't available
    rather than attempt a query that is guaranteed to fail.
    """
    if not segment_id:
        return None, "no saved segment configured for this insert yet"
    return fetch_segment_count(segment_id)


def fetch_daily_optins(days=28):
    """Daily Subscribed-to-List counts via metric aggregates."""
    if not kl_ready() or not KLAVIYO_SUBSCRIBE_METRIC_ID:
        return [], "no subscribe metric"
    try:
        end = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
        start = end - timedelta(days=days)
        body = {"data": {"type": "metric-aggregate", "attributes": {
            "metric_id": KLAVIYO_SUBSCRIBE_METRIC_ID,
            "interval": "day",
            "measurements": ["count"],
            "filter": ["greater-or-equal(datetime,%s)" % start.strftime("%Y-%m-%dT00:00:00"),
                       "less-than(datetime,%s)" % end.strftime("%Y-%m-%dT00:00:00")],
            "timezone": "US/Pacific",
        }}}
        r = klaviyo_post("/api/metric-aggregates/", body)
        attrs = r.get("data", {}).get("attributes", {})
        dates = attrs.get("dates", [])
        data = attrs.get("data", [])
        counts = data[0].get("measurements", {}).get("count", []) if data else []
        series = [{"date": d[:10], "value": (counts[i] if i < len(counts) else 0)}
                  for i, d in enumerate(dates)]
        return series, None
    except Exception as e:
        return [], str(e)


def fetch_campaign_values(ids, statistics):
    body = {"data": {"type": "campaign-values-report", "attributes": {
        "statistics": statistics,
        "timeframe": {"key": "last_30_days"},
        "filter": 'any(campaign_id,["%s"])' % '","'.join(ids),
    }}}
    if KLAVIYO_CONVERSION_METRIC_ID:
        body["data"]["attributes"]["conversion_metric_id"] = KLAVIYO_CONVERSION_METRIC_ID
    r = klaviyo_post("/api/campaign-values-reports/", body)
    return r.get("data", {}).get("attributes", {}).get("results", [])


def fetch_flow_values(ids, statistics):
    # flow_id only supports equals / contains-any (any() is rejected with a 400)
    body = {"data": {"type": "flow-values-report", "attributes": {
        "statistics": statistics,
        "timeframe": {"key": "last_30_days"},
        "filter": 'contains-any(flow_id,["%s"])' % '","'.join(ids),
    }}}
    if KLAVIYO_CONVERSION_METRIC_ID:
        body["data"]["attributes"]["conversion_metric_id"] = KLAVIYO_CONVERSION_METRIC_ID
    r = klaviyo_post("/api/flow-values-reports/", body)
    return r.get("data", {}).get("attributes", {}).get("results", [])


EMAIL_STATS = ["recipients", "opens_unique", "clicks_unique", "conversions", "conversion_value"]


def _kpis_from_stats(s):
    rec = s.get("recipients", 0) or 0
    opens = s.get("opens_unique", 0) or 0
    clicks = s.get("clicks_unique", 0) or 0
    conv = s.get("conversions", 0) or 0
    val = s.get("conversion_value", 0) or 0
    return {
        "recipients": rec,
        "open_rate": round(opens / rec * 100, 1) if rec else 0,
        "ctr": round(clicks / rec * 100, 1) if rec else 0,
        "ctor": round(clicks / opens * 100, 1) if opens else 0,
        "conversion_rate": round(conv / rec * 100, 2) if rec else 0,
        "order_rate_conv": conv, "order_rate_n": rec,
        "revenue_per_recipient": round(val / rec, 2) if rec else 0,
        "_opens": opens, "_clicks": clicks,
    }


def fetch_email_tests():
    tests = load_json("tests.json", {}).get("email_tests", [])
    out = []
    for t in tests:
        a_id = (t.get("a") or {}).get("id", "")
        b_id = (t.get("b") or {}).get("id", "")
        card = {"label": t.get("label", "Email test"), "kpi": t.get("kpi", "open_rate"),
                "product": t.get("product"), "report": t.get("report", "campaign"),
                "variants": [], "status": "not_set", "winner": None,
                "p": None, "confidence": None, "significant": False}
        if not (a_id and b_id):
            card["status"] = "Fill in the A/B ids in tests.json to activate this test."
            card["variants"] = [{"name": (t.get("a") or {}).get("name", "A"), "kpi_value": None},
                                {"name": (t.get("b") or {}).get("name", "B"), "kpi_value": None}]
            out.append(card)
            continue
        if not kl_ready():
            card["status"] = "Klaviyo key not connected yet."
            out.append(card)
            continue
        try:
            report = t.get("report", "campaign")
            if report == "flow_message":
                # A/B inside one flow: pull the whole flow, split rows per flow message
                results = fetch_flow_values([t.get("flow_id", "")], EMAIL_STATS)
            elif report == "flow":
                results = fetch_flow_values([a_id, b_id], EMAIL_STATS)
            else:
                results = fetch_campaign_values([a_id, b_id], EMAIL_STATS)
            by_id = {}
            for row in results:
                gid = (row.get("groupings") or {})
                key = (gid.get("flow_message_id") or gid.get("campaign_id")
                       or gid.get("flow_id") or gid.get("send_channel") or "")
                by_id[key] = _kpis_from_stats(row.get("statistics", {}))
            va = by_id.get(a_id, {}); vb = by_id.get(b_id, {})
            kpi = card["kpi"]
            for label, v in [((t.get("a") or {}).get("name", "A"), va),
                             ((t.get("b") or {}).get("name", "B"), vb)]:
                card["variants"].append({"name": label, "kpi_value": v.get(kpi),
                                         "recipients": v.get("recipients", 0), "all": v})
            # significance on a rate; revenue uses order-rate
            if kpi == "revenue_per_recipient":
                test = two_proportion_test(va.get("order_rate_conv", 0), va.get("order_rate_n", 0),
                                           vb.get("order_rate_conv", 0), vb.get("order_rate_n", 0))
                card["revenue_note"] = "Significance computed on order rate; revenue/recipient shown as magnitude."
            elif kpi == "ctr":
                test = two_proportion_test(va.get("_clicks", 0), va.get("recipients", 0),
                                           vb.get("_clicks", 0), vb.get("recipients", 0))
            elif kpi == "ctor":
                test = two_proportion_test(va.get("_clicks", 0), va.get("_opens", 0),
                                           vb.get("_clicks", 0), vb.get("_opens", 0))
            else:  # open_rate / conversion default to opens over recipients
                test = two_proportion_test(va.get("_opens", 0), va.get("recipients", 0),
                                           vb.get("_opens", 0), vb.get("recipients", 0))
            card.update(p=test["p"], confidence=test["confidence"], significant=test["significant"])
            va_k = va.get(kpi) or 0; vb_k = vb.get(kpi) or 0
            if card["variants"][0]["recipients"] or card["variants"][1]["recipients"]:
                lead = card["variants"][0] if va_k >= vb_k else card["variants"][1]
                card["status"] = "running"
                if test["significant"]:
                    card["winner"] = lead["name"]
                    card["status"] = "winner"
            else:
                card["status"] = "No recipients yet, this test has not started sending."
        except Exception as e:
            card["status"] = "Klaviyo report error: %s" % e
        out.append(card)
    return out


# ----------------------------------------------------------------------------
# Shopify fetchers
# ----------------------------------------------------------------------------
def sh_ready():
    return bool(SHOPIFY_ACCESS_TOKEN and (SHOPIFY_STORE or SHOPIFY_BASE_URL))


def fetch_shopify_sessions():
    """Sessions grouped by landing page path, funnel pages only.

    Rewritten 2026-07-20 against a live token on API 2025-07: the old dialect
    (`SHOW count GROUP BY landing_page`, `TableResponse` fragment, `rowData`)
    no longer exists. Current schema: measure is `sessions`, column is
    `landing_page_path`, the response object exposes `parseErrors` (list of
    strings) + `tableData { columns { name } rows }`, and `rows` is a JSON list
    of dicts with string-typed numbers. A WHERE filter keeps the result to the
    funnel's own pages, both because grouped results cap at 1000 rows (low-
    traffic funnel pages fall off the end on a busy store) and because the
    funnel's "Page visits" should not include unrelated storefront traffic.
    Returns ({path: count}, None) or (None, error)."""
    if not sh_ready():
        return None, "Shopify not connected"
    inserts = load_json("inserts.json", default_inserts())
    hints = set()
    for arr in (inserts.get("inserts") or {}).values():
        for ins in arr:
            p = (ins.get("path") or "").strip("/")
            if p:
                hints.add(p)
    hints.update(["trek-z-offer", "trek-z-welcome"])
    where = " OR ".join("landing_page_path CONTAINS '%s'" % h for h in sorted(hints))
    try:
        q = ('{ shopifyqlQuery(query: "FROM sessions SHOW sessions '
             'GROUP BY landing_page_path WHERE %s SINCE -28d UNTIL today") '
             '{ parseErrors tableData { columns { name } rows } } }' % where)
        r = shopify_graphql(q)
        if r.get("errors"):
            return None, str(r["errors"])[:200]
        node = (r.get("data", {}) or {}).get("shopifyqlQuery", {}) or {}
        pe = node.get("parseErrors") or []
        if pe:
            return None, "; ".join(str(p) for p in pe)[:200]
        rows = (node.get("tableData") or {}).get("rows") or []
        out = {}
        for row in rows:
            path = str(row.get("landing_page_path", ""))
            try:
                n = int(float(row.get("sessions", 0)))
            except (TypeError, ValueError):
                continue
            out[path] = out.get(path, 0) + n
        return out, None
    except Exception as e:
        return None, str(e)


def fetch_coupon_redemptions(code):
    """Confirmed offer take-up = orders using the discount code (last 28d).

    The order-search date filter must be an ABSOLUTE date: the old relative
    form `created_at:>-28d` is silently invalid and matches nothing (verified
    live 2026-07-20, it returned 0 while the absolute form found real orders)."""
    if not sh_ready() or not code:
        return None, "no discount code / Shopify"
    try:
        since = (datetime.now(timezone.utc) - timedelta(days=28)).strftime("%Y-%m-%d")
        q = ('{ orders(first: 100, query: "discount_code:%s created_at:>%s") '
             '{ edges { node { id } } } }' % (code, since))
        r = shopify_graphql(q)
        edges = (((r.get("data", {}) or {}).get("orders", {}) or {}).get("edges", []) or [])
        return len(edges), None
    except Exception as e:
        return None, str(e)


# ----------------------------------------------------------------------------
# Build the dashboard data
# ----------------------------------------------------------------------------
def slugify(label):
    return re.sub(r"[^a-z0-9]+", "-", (label or "").lower()).strip("-") or "product"


def _pct(n, d):
    return round(n / d * 100, 1) if d else 0.0


def build_data(product=None, content=None):
    inserts = load_json("inserts.json", default_inserts())
    manual = load_json("manual.json", {})
    markers = load_json("markers.json", {})

    # products = registry products (analytics-derived would merge here too)
    products = inserts.get("products", [])
    prod_slugs = [p["slug"] for p in products]
    active_product = product if product in prod_slugs else None

    prod_inserts = []
    for p in products:
        prod_inserts += [dict(i, product=p["slug"]) for i in inserts.get("inserts", {}).get(p["slug"], [])]
    if active_product:
        prod_inserts = [i for i in prod_inserts if i["product"] == active_product]

    # --- live sources (fail soft) ---
    sessions, sess_err = fetch_shopify_sessions()
    redemptions, redeem_err = fetch_coupon_redemptions(OFFER_DISCOUNT_CODE)

    sources = {
        "shopify": {"connected": sh_ready(), "error": sess_err if sh_ready() else "Add SHOPIFY_ACCESS_TOKEN to .env"},
        "klaviyo": {"connected": kl_ready(), "error": None if kl_ready() else "Add KLAVIYO_API_KEY to .env"},
    }

    # Attribute scans/visits by insert (page path). Content filter narrows to one.
    def scans_for_path(path):
        # None = source unavailable; {} = source fine, zero traffic. Only the
        # former should render as "no data", the latter is an honest 0.
        if sessions is None:
            return None
        total = 0
        for k, v in sessions.items():
            if path and path in str(k):
                total += v
        return total

    insert_metrics = []
    total_scans = 0
    for ins in prod_inserts:
        s = scans_for_path(ins.get("path"))
        opt, _ = fetch_optins_by_variant(ins["id"], ins.get("source_label"),
                                         INSERT_SEGMENT_IDS.get(ins["id"]))
        insert_metrics.append({"id": ins["id"], "name": ins.get("name", ins["id"]),
                               "image": ins.get("image", ""), "note": ins.get("note", ""),
                               "path": ins.get("path", ""), "scans": s, "optins": opt})
        if s:
            total_scans += s

    # content filter (a single insert)
    selected = None
    if content:
        selected = next((m for m in insert_metrics if m["id"] == content), None)

    # ---- Funnel counts ----
    if selected:
        scans = selected["scans"]
        optins = selected["optins"]
        # page visits estimated proportional to this variant's scans
        raw_visits = sum(v for k, v in sessions.items()) if sessions is not None else None
        visits = None
        if raw_visits and total_scans and scans:
            visits = round(raw_visits * scans / total_scans)
        scan_rate_hidden = True
    else:
        scans = total_scans if sessions is not None else None
        optins = sum((m["optins"] or 0) for m in insert_metrics) if kl_ready() else None
        visits = sum(v for k, v in sessions.items()) if sessions is not None else None
        scan_rate_hidden = False

    offer_clicks = redemptions  # coupon-page proxy / confirmed redemptions
    review_clicks = manual.get("review_clicks")  # from ESP review-ask campaign (manual until live)
    est_reviews = round(review_clicks * REVIEW_CLICK_RATE) if isinstance(review_clicks, (int, float)) else None

    def conv(numer, denom):
        if numer is None or denom is None or denom == 0:
            return None
        return round(numer / denom * 100, 1)

    stages = [
        {"key": "scans", "label": "Inserts scanned", "count": scans},
        {"key": "visits", "label": "Page visits", "count": visits,
         "conv": conv(visits, scans), "bench": STEP_BENCHMARKS["visits"]},
        {"key": "optins", "label": "Opt-ins", "count": optins,
         "conv": conv(optins, visits), "bench": STEP_BENCHMARKS["optins"]},
        {"key": "offer_clicks", "label": "Offer clicks", "count": offer_clicks,
         "conv": conv(offer_clicks, optins), "bench": STEP_BENCHMARKS["offer_clicks"]},
        {"key": "review_clicks", "label": "Review link clicks", "count": review_clicks,
         "conv": conv(review_clicks, optins), "bench": STEP_BENCHMARKS["review_clicks"],
         "denom": "Opt-ins"},
        {"key": "est_reviews", "label": "Est. reviews", "count": est_reviews, "estimate": True,
         "conv": conv(est_reviews, review_clicks), "bench": STEP_BENCHMARKS["est_reviews"],
         "denom": "Review clicks"},
    ]

    # weakest step: only flagged when BELOW its benchmark low end
    weakest = None
    for st in stages[1:]:
        c = st.get("conv"); b = st.get("bench")
        if c is not None and b and c < b[0]:
            if weakest is None or c - b[0] < weakest["_gap"]:
                weakest = {"key": st["key"], "label": st["label"], "conv": c,
                           "bench": b, "_gap": c - b[0]}
    if weakest:
        weakest.pop("_gap", None)

    # ---- Program-level scan rate (directional only) ----
    scan_rate_block = None
    cat_key = "category_%s" % active_product if active_product else "category"
    units_key = "units_sold_%s" % active_product if active_product else "units_sold"
    units = manual.get(units_key)
    category = manual.get(cat_key)
    if units and not scan_rate_hidden and scans:
        rate = round(scans / units * 100, 1)
        bench = SCAN_BENCHMARKS.get(category)
        scan_rate_block = {"rate": rate, "units": units, "category": category,
                           "benchmark": bench, "directional": True}

    # ---- Insert A/B (opt-in rate per insert, page-path attribution) ----
    insert_ab = None
    have_two = len([m for m in insert_metrics if m["scans"]]) >= 2
    ab_variants = []
    for m in insert_metrics:
        rate = _pct(m["optins"], m["scans"]) if (m["optins"] is not None and m["scans"]) else None
        ab_variants.append({"id": m["id"], "name": m["name"], "image": m["image"],
                            "scans": m["scans"], "optins": m["optins"], "optin_rate": rate})
    if have_two:
        ranked = [v for v in ab_variants if v["optin_rate"] is not None]
        ranked.sort(key=lambda v: v["optin_rate"], reverse=True)
        insert_ab = {"variants": ab_variants, "leader": ranked[0]["id"] if ranked else None}
        if len(ranked) >= 2:
            a, b = ranked[0], ranked[1]
            test = two_proportion_test(a["optins"], a["scans"], b["optins"], b["scans"])
            insert_ab.update(p=test["p"], confidence=test["confidence"],
                             significant=test["significant"])
            all_weak = all((v["optin_rate"] or 0) < OPTIN_FLOOR for v in ranked)
            insert_ab["both_weak"] = all_weak and all(v["scans"] and v["scans"] >= 50 for v in ranked)

    # ---- Email tests + benchmark list ----
    email_tests = fetch_email_tests()
    emails = build_email_benchmarks(active_product)

    # ---- Amazon audience ----
    seg_id = KLAVIYO_AMAZON_SEGMENTS.get(active_product) if active_product else KLAVIYO_AMAZON_SEGMENT_ID
    if not seg_id:
        seg_id = KLAVIYO_AMAZON_SEGMENT_ID
    amazon_count, amazon_err = fetch_segment_count(seg_id)

    # ---- History (list growth), bucketed per product ----
    history = load_json("history.json", {})
    bucket = active_product or "__all__"
    if isinstance(history, list):  # migrate legacy flat file
        history = {"__all__": {h.get("date"): h.get("value") for h in history}}
        save_json("history.json", history)
    if amazon_count is not None:
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        history.setdefault(bucket, {})[today] = amazon_count
        save_json("history.json", history)
    growth_series = [{"date": d, "value": v} for d, v in sorted(history.get(bucket, {}).items())]

    daily_optins, _ = fetch_daily_optins()

    # ---- Scan-signal trend around latest marker ----
    signal = compute_signal(markers.get(bucket, []), sessions)

    # ---- Decisions ----
    decisions = build_decisions(weakest, insert_ab, email_tests, emails, scan_rate_block,
                                signal, insert_metrics, products, active_product)

    # ---- Inserts admin (registry merged with live metrics) ----
    inserts_admin = build_inserts_admin(inserts, insert_metrics, active_product)

    # ---- Test history filtered to active product ----
    test_history = load_json("test-history.json", [])
    if active_product:
        test_history = [t for t in test_history if not t.get("product") or t.get("product") == active_product]

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "brand": {"name": "Trekology", "accent": "#E57A44", "text": "#7D5A4C",
                  "bg": "#F2EDE3"},
        "products": products, "active_product": active_product,
        "content_filter": content, "selected_insert": selected["name"] if selected else None,
        "sources": sources,
        "funnel": {"stages": stages, "weakest": weakest,
                   "scan_rate": scan_rate_block, "scan_rate_hidden_by_insert": scan_rate_hidden,
                   "visits_estimated": bool(selected),
                   "scan_benchmarks_list": [{"slug": k, **v} for k, v in SCAN_BENCHMARKS.items()],
                   "units_sold": units, "product_category": category},
        "insert_ab": insert_ab,
        "insert_variants_panel": ab_variants,
        "email_tests": email_tests,
        "emails": emails,
        "decisions": decisions,
        "amazon": {"count": amazon_count, "error": amazon_err, "segment_set": bool(seg_id)},
        "growth_series": growth_series,
        "daily_optins": daily_optins,
        "signal": signal,
        "inserts_admin": inserts_admin,
        "quick_links": inserts.get("quick_links", []),
        "test_history": test_history,
        "review_link": REVIEW_LINK,
        "discount_code": OFFER_DISCOUNT_CODE,
        "significance_note": ("Winners use a two-proportion z-test at 95% confidence "
                              "(p <= 0.05). Below ~150 conversions per variant or two full "
                              "weeks, treat a result as not yet callable, do not peek."),
    }


def build_email_benchmarks(active_product):
    """Per-email health vs benchmark. Live pull requires each email's id; until the
    flow is live and ids are known we surface the sequence with a 'not live yet' note."""
    seq = [
        ("Email 1, Welcome", None, None), ("Email 2, Tips", None, None),
        ("Email 3, Story", None, None), ("Email 4, Review ask", None, None),
        ("Email 5, Education", None, None), ("Email 6, Social proof", None, None),
        ("Email 7, Offer", None, None),
    ]
    out = []
    for name, opn, ctr in seq:
        status = "no data yet"
        if opn is not None and ctr is not None:
            if opn < EMAIL_OPEN_FLOOR:
                status = "below baseline, test subject"
            elif ctr < EMAIL_CTR_FLOOR:
                status = "below baseline, test content"
            else:
                status = "healthy"
        out.append({"name": name, "open_rate": opn, "ctr": ctr, "status": status,
                    "open_bench": EMAIL_OPEN_HEALTHY, "ctr_bench": EMAIL_CTR_HEALTHY})
    return out


def compute_signal(marker_list, sessions):
    if not marker_list:
        return None
    latest = sorted(marker_list, key=lambda m: m.get("date", ""))[-1]
    # Without a daily-scans series we cannot compute before/after here; the
    # Over Time tab draws the marker. Return the marker so the UI can show it.
    return {"label": latest.get("label"), "date": latest.get("date"),
            "delta_pct": latest.get("delta_pct"), "before": latest.get("before"),
            "after": latest.get("after")}


def build_decisions(weakest, insert_ab, email_tests, emails, scan_rate_block,
                    signal, insert_metrics, products, active_product):
    cards = []

    def add(priority, kind, title, verdict, **extra):
        c = {"priority": priority, "kind": kind, "title": title, "verdict": verdict}
        c.update(extra)
        c["prompt"] = extra.get("prompt", "")
        cards.append(c)

    # p1: weakest step BELOW benchmark
    if weakest:
        fix_map = {
            "visits": ("Scans are not reaching the page. Check the QR link and page load.", "/insert-creator"),
            "optins": ("The landing page is not converting scanners. Test the hook and headline.", "/landing-page"),
            "offer_clicks": ("The offer is not landing. Test a stronger post-opt-in offer.", "/post-optin"),
            "review_clicks": ("The review ask is weak. Test the review email angle.", "/email-flow"),
            "est_reviews": ("Few clickers post a review. Tune the review ask.", "/email-flow"),
        }
        why, skill = fix_map.get(weakest["key"], ("Investigate this step.", ""))
        add(1, "leak", "Biggest leak: %s (%.0f%%, below %d%%)" % (
            weakest["label"], weakest["conv"], weakest["bench"][0]),
            "%s Below the %d to %d%% benchmark. Run %s." % (why, weakest["bench"][0], weakest["bench"][1], skill),
            prompt="Help me improve my funnel's %s step. It is converting at %.0f%%, below the %d to %d%% benchmark. %s" % (
                weakest["label"], weakest["conv"], weakest["bench"][0], weakest["bench"][1], why))

    # p2: both inserts weak / scan-rate flag / scan drop
    if insert_ab and insert_ab.get("both_weak"):
        add(2, "insert", "Both inserts underperform",
            "Every insert is below the %.0f%% opt-in floor. The hook is not landing for any of them, test a fresh insert-c rather than picking the less-bad one." % OPTIN_FLOOR,
            prompt="Both my inserts have opt-in rates below 20%. Help me design a fresh insert hook (insert-c) to test.")
    if scan_rate_block and scan_rate_block.get("benchmark"):
        b = scan_rate_block["benchmark"]
        if scan_rate_block["rate"] < b["low"]:
            add(2, "scan", "Scan rate looks low (directional)",
                "Your program-level scan rate is %.1f%%, below the %s benchmark (%d to %d%%). Directional only. Consider a louder QR call-to-action on the next print run." % (
                    scan_rate_block["rate"], b["label"], b["low"], b["high"]),
                prompt="My insert scan rate is about %.1f%%, below the category benchmark. Help me make the QR call-to-action on my insert more compelling." % scan_rate_block["rate"])

    # p4/p5: insert A/B winner or running
    if insert_ab and insert_ab.get("p") is not None:
        if insert_ab.get("significant"):
            lead = next((v for v in insert_ab["variants"] if v["id"] == insert_ab["leader"]), None)
            add(4, "ab", "Insert winner: %s" % (lead["name"] if lead else insert_ab["leader"]),
                "Significant at %.0f%% confidence (p=%.3f). Ship it as control, archive the test, and build a fresh challenger." % (
                    insert_ab.get("confidence") or 0, insert_ab.get("p") or 0),
                archivable=True, layer="Insert", kpi="opt-in rate",
                prompt="My insert A/B test has a significant winner. Help me plan the next insert challenger to test against it.")
        else:
            add(5, "ab", "Insert test still running",
                "Not significant yet (p=%s). Keep both in circulation until you have enough sample and two full weeks." % insert_ab.get("p"))

    # p4/p5: email tests
    for t in email_tests:
        if active_product and t.get("product") and t["product"] != active_product:
            continue
        if t.get("status") == "winner":
            add(4, "ab", "Email winner: %s (%s)" % (t.get("winner"), t.get("label")),
                "Decided by %s. Significant. Ship the winner to the rest of the list and archive." % t.get("kpi"),
                archivable=True, layer="Email", kpi=t.get("kpi"),
                prompt="My email A/B test '%s' has a significant winner on %s. Help me set up the next email test." % (t.get("label"), t.get("kpi")))
        elif t.get("status") == "running":
            add(5, "ab", "Email test running: %s" % t.get("label"),
                "Judged on %s. Not significant yet, keep it running." % t.get("kpi"))
        elif t.get("status", "").startswith("Fill in"):
            add(6, "setup", "Activate test: %s" % t.get("label"),
                "Set the Klaviyo A/B ids in tests.json to start tracking this head-to-head.")

    # p3: below-baseline emails (only when live numbers exist)
    for e in emails:
        if e["status"] == "below baseline, test subject":
            add(3, "email", "%s: open rate low" % e["name"], "Test the subject line.")
        elif e["status"] == "below baseline, test content":
            add(3, "email", "%s: click rate low" % e["name"], "Test the content or CTA.")

    # p6: single-variant layers / one-insert
    n_ins = len([m for m in insert_metrics])
    if n_ins == 1:
        add(6, "build", "Only one insert",
            "You have a single insert. Build a second so you can A/B the hook, this is the slowest layer to iterate, so keep a test running here always.",
            prompt="Help me build a second insert variant to A/B test against my current one.")

    # weakest step within benchmark -> optional polish
    if not weakest:
        add(6, "polish", "No leaks below benchmark",
            "Every tracked step is within or above its benchmark. Optional: pick your lowest step and test one improvement anyway.")

    cards.sort(key=lambda c: c["priority"])
    return cards


def build_inserts_admin(inserts, insert_metrics, active_product):
    by_id = {m["id"]: m for m in insert_metrics}
    out = []
    for p in inserts.get("products", []):
        if active_product and p["slug"] != active_product:
            continue
        group = {"product": p["slug"], "label": p["label"], "inserts": []}
        for ins in inserts.get("inserts", {}).get(p["slug"], []):
            m = by_id.get(ins["id"], {})
            if m.get("scans"):
                metric = "%s scans" % m["scans"]
                if m.get("optins") is not None and m["scans"]:
                    metric += " . %.0f%% opt-in" % _pct(m["optins"], m["scans"])
            else:
                metric = "No live data yet"
            group["inserts"].append({"id": ins["id"], "name": ins.get("name", ins["id"]),
                                     "note": ins.get("note", ""), "image": ins.get("image", ""),
                                     "path": ins.get("path", ""), "metric": metric})
        out.append(group)
    return out


# ----------------------------------------------------------------------------
# Login page (built with .replace, never .format/%, the CSS has { } %)
# ----------------------------------------------------------------------------
LOGIN_HTML = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Trek-Z Dashboard, Log in</title>
<link href="https://fonts.googleapis.com/css2?family=Poppins:wght@400;500;600;700;800&display=swap" rel="stylesheet">
<style>
  body { font-family: Poppins, sans-serif; background: #F2EDE3; color: #7D5A4C;
    display: flex; min-height: 100vh; align-items: center; justify-content: center; margin: 0; }
  .card { background: #fff; padding: 40px 36px; border-radius: 16px; width: 320px;
    box-shadow: 0 8px 30px rgba(125,90,76,.12); text-align: center; }
  h1 { font-size: 20px; margin: 0 0 6px; font-weight: 800; }
  p { font-size: 13px; margin: 0 0 22px; opacity: .8; }
  input { width: 100%; box-sizing: border-box; padding: 12px 14px; border: 1px solid #e4d9c9;
    border-radius: 10px; font-size: 15px; font-family: inherit; margin-bottom: 12px; }
  button { width: 100%; padding: 12px; background: #E57A44; color: #fff; border: 0;
    border-radius: 10px; font-size: 15px; font-weight: 700; cursor: pointer; font-family: inherit; }
  .err { color: #c0392b; font-size: 13px; margin-bottom: 12px; min-height: 16px; }
</style></head>
<body><form class="card" method="POST" action="/login">
  <h1>Trek-Z Funnel Dashboard</h1>
  <p>Enter the dashboard password to continue.</p>
  <div class="err">__ERROR__</div>
  <input type="password" name="password" placeholder="Password" autofocus autocomplete="current-password">
  <button type="submit">Log in</button>
</form></body></html>"""


def login_page(error=""):
    return LOGIN_HTML.replace("__ERROR__", error)


# ----------------------------------------------------------------------------
# HTTP handler
# ----------------------------------------------------------------------------
PUBLIC_PREFIXES = ("/assets/", "/uploads/")
PUBLIC_FILES = set(FUNNEL_PAGES)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass  # quiet

    # --- helpers ---
    def _send(self, code, body, ctype="application/json", extra_headers=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code, obj, extra_headers=None):
        self._send(code, json.dumps(obj), "application/json", extra_headers)

    def _read_body(self):
        length = int(self.headers.get("Content-Length", 0) or 0)
        return self.rfile.read(length) if length else b""

    def _is_public(self, path):
        if path in ("/login",):
            return True
        if any(path.startswith(p) for p in PUBLIC_PREFIXES):
            return True
        fname = path.lstrip("/")
        return fname in PUBLIC_FILES

    # --- GET ---
    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path

        if path == "/login":
            return self._send(200, login_page(), "text/html")
        if path == "/logout":
            return self._send(302, "", "text/html",
                              {"Location": "/login", "Set-Cookie": logout_cookie_header()})

        # public assets + funnel pages
        if self._is_public(path):
            return self._serve_file(path)

        # everything else gated
        if not is_authed(self):
            if path == "/data.json" or path.endswith(".json"):
                return self._json(401, {"error": "unauthorized"})
            return self._send(302, "", "text/html", {"Location": "/login"})

        if path == "/" or path == "/index.html":
            return self._serve_file("/funnel-dashboard.html")
        if path == "/data.json":
            qs = parse_qs(parsed.query)
            product = (qs.get("product") or [None])[0]
            content = (qs.get("content") or [None])[0]
            try:
                data = build_data(product=product, content=content)
                return self._json(200, data)
            except Exception as e:
                return self._json(500, {"error": str(e)})
        # static files in app dir (css/js/html) when authed
        return self._serve_file(path)

    def _serve_file(self, path):
        fname = path.lstrip("/")
        if path.startswith("/uploads/"):
            base = UPLOADS_DIR
            rel = path[len("/uploads/"):]
            full = os.path.join(base, rel)
        else:
            full = os.path.join(APP_DIR, fname)
        full = os.path.normpath(full)
        # containment
        if not (full.startswith(APP_DIR) or full.startswith(os.path.normpath(UPLOADS_DIR))):
            return self._send(403, "forbidden", "text/plain")
        if not os.path.isfile(full):
            return self._send(404, "not found", "text/plain")
        ctype = "text/html"
        if full.endswith(".json"): ctype = "application/json"
        elif full.endswith(".css"): ctype = "text/css"
        elif full.endswith(".js"): ctype = "application/javascript"
        elif full.endswith(".png"): ctype = "image/png"
        elif full.endswith((".jpg", ".jpeg")): ctype = "image/jpeg"
        elif full.endswith(".svg"): ctype = "image/svg+xml"
        elif full.endswith(".pdf"): ctype = "application/pdf"
        with open(full, "rb") as f:
            return self._send(200, f.read(), ctype)

    # --- POST ---
    def do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path

        if path == "/login":
            body = self._read_body().decode("utf-8")
            fields = parse_qs(body)
            pw = (fields.get("password") or [""])[0]
            if DASH_PASSWORD and secrets.compare_digest(pw, DASH_PASSWORD):
                return self._send(302, "", "text/html",
                                  {"Location": "/", "Set-Cookie": cookie_header()})
            return self._send(200, login_page("Wrong password, try again."), "text/html")

        if not is_authed(self):
            return self._json(401, {"error": "unauthorized"})

        raw = self._read_body()
        try:
            payload = json.loads(raw.decode("utf-8")) if raw else {}
        except Exception:
            payload = {}

        try:
            if path == "/manual":
                return self._handle_manual(payload)
            if path == "/marker":
                return self._handle_marker(payload)
            if path == "/labels":
                return self._handle_labels(payload)
            if path == "/archive-test":
                return self._handle_archive(payload)
            if path == "/add-product":
                return self._handle_add_product(payload)
            if path == "/save-insert":
                return self._handle_save_insert(payload)
            if path == "/delete-insert":
                return self._handle_delete_insert(payload)
            if path == "/upload-insert":
                return self._handle_upload_insert(payload)
            if path == "/add-quicklink":
                return self._handle_add_quicklink(payload)
            if path == "/delete-quicklink":
                return self._handle_delete_quicklink(payload)
            if path == "/backfill-tags":
                return self._json(200, {"ok": True,
                    "message": "Backfill requires the Klaviyo private key. New opt-ins are tagged at signup by the landing form."})
        except Exception as e:
            return self._json(500, {"error": str(e)})
        return self._json(404, {"error": "unknown endpoint"})

    # --- POST handlers ---
    def _handle_manual(self, p):
        manual = load_json("manual.json", {})
        for k, v in p.items():
            manual[k] = v
        save_json("manual.json", manual)
        return self._json(200, {"ok": True})

    def _handle_marker(self, p):
        markers = load_json("markers.json", {})
        bucket = p.get("product") or "__all__"
        markers.setdefault(bucket, []).append({
            "date": p.get("date") or datetime.now(timezone.utc).strftime("%Y-%m-%d"),
            "label": p.get("label", "New insert")})
        save_json("markers.json", markers)
        return self._json(200, {"ok": True})

    def _handle_labels(self, p):
        labels = load_json("labels.json", {})
        if p.get("file"):
            labels[p["file"]] = p.get("name", "")
        save_json("labels.json", labels)
        return self._json(200, {"ok": True})

    def _handle_archive(self, p):
        hist = load_json("test-history.json", [])
        hist.append({"date": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
                     "layer": p.get("layer"), "kpi": p.get("kpi"),
                     "winner": p.get("winner"), "note": p.get("note", ""),
                     "product": p.get("product")})
        save_json("test-history.json", hist)
        return self._json(200, {"ok": True})

    def _handle_add_product(self, p):
        inserts = load_json("inserts.json", default_inserts())
        label = p.get("label", "").strip()
        if not label:
            return self._json(400, {"error": "label required"})
        slug = slugify(label)
        if not any(x["slug"] == slug for x in inserts["products"]):
            inserts["products"].append({"slug": slug, "label": label})
            inserts.setdefault("inserts", {}).setdefault(slug, [])
            save_json("inserts.json", inserts)
        return self._json(200, {"ok": True, "slug": slug})

    def _handle_save_insert(self, p):
        inserts = load_json("inserts.json", default_inserts())
        slug = p.get("product")
        arr = inserts.setdefault("inserts", {}).setdefault(slug, [])
        existing = next((i for i in arr if i["id"] == p.get("id")), None)
        if existing:
            existing["name"] = p.get("name", existing.get("name"))
            existing["note"] = p.get("note", existing.get("note", ""))
            if p.get("path") is not None:
                existing["path"] = p.get("path")
        else:
            arr.append({"id": p.get("id"), "name": p.get("name", p.get("id")),
                        "note": p.get("note", ""), "image": "", "path": p.get("path", "")})
        save_json("inserts.json", inserts)
        return self._json(200, {"ok": True})

    def _handle_delete_insert(self, p):
        inserts = load_json("inserts.json", default_inserts())
        slug = p.get("product")
        arr = inserts.get("inserts", {}).get(slug, [])
        inserts["inserts"][slug] = [i for i in arr if i["id"] != p.get("id")]
        save_json("inserts.json", inserts)
        return self._json(200, {"ok": True})

    def _handle_upload_insert(self, p):
        inserts = load_json("inserts.json", default_inserts())
        slug = p.get("product"); iid = p.get("id")
        data_url = p.get("data", "")
        m = re.match(r"data:([\w/+.-]+);base64,(.*)$", data_url, re.DOTALL)
        if not m:
            return self._json(400, {"error": "bad data url"})
        mime, b64 = m.group(1), m.group(2)
        ext = {"image/png": "png", "image/jpeg": "jpg", "image/jpg": "jpg",
               "application/pdf": "pdf", "image/webp": "webp"}.get(mime, "bin")
        fname = "%s-%s.%s" % (slug, iid, ext)
        with open(os.path.join(UPLOADS_DIR, fname), "wb") as f:
            f.write(base64.b64decode(b64))
        arr = inserts.setdefault("inserts", {}).setdefault(slug, [])
        ins = next((i for i in arr if i["id"] == iid), None)
        if ins:
            ins["image"] = "/uploads/%s" % fname
        save_json("inserts.json", inserts)
        return self._json(200, {"ok": True, "image": "/uploads/%s" % fname})

    def _handle_add_quicklink(self, p):
        inserts = load_json("inserts.json", default_inserts())
        url = p.get("url", "").strip()
        if url and not re.match(r"^https?://", url):
            url = "https://" + url
        inserts.setdefault("quick_links", []).insert(0, {"name": p.get("name", url), "url": url})
        save_json("inserts.json", inserts)
        return self._json(200, {"ok": True})

    def _handle_delete_quicklink(self, p):
        inserts = load_json("inserts.json", default_inserts())
        inserts["quick_links"] = [q for q in inserts.get("quick_links", [])
                                  if q.get("url") != p.get("url")]
        save_json("inserts.json", inserts)
        return self._json(200, {"ok": True})


# ----------------------------------------------------------------------------
# Main
# ----------------------------------------------------------------------------
def main():
    # seed inserts.json so the Inserts section is populated on first run
    if not os.path.isfile(_path("inserts.json")):
        save_json("inserts.json", default_inserts())

    server = ThreadingHTTPServer((HOST, PORT), Handler)
    url = "http://localhost:%d/" % PORT
    gate = "password ON" if DASH_PASSWORD else "OPEN (no DASHBOARD_PASSWORD set)"
    print("Funnel dashboard running at %s  [%s]  bound %s:%d" % (url, gate, HOST, PORT))
    print("Press Ctrl+C to stop.")
    if IS_LOCAL:
        try:
            threading.Timer(1.0, lambda: webbrowser.open(url)).start()
        except Exception:
            print("Open %s in your browser." % url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
        server.shutdown()


if __name__ == "__main__":
    main()
