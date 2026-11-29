#!/usr/bin/env python3
"""
RSS Feed Collector for News Intelligence System v5.0
Collects articles from RSS feeds with advanced deduplication.
Excludes sports, entertainment, and pop culture content.
"""

import hashlib
import json
import logging
import os
import re
import sys
import time
from datetime import datetime, timezone
from urllib.parse import urljoin, urlparse

import feedparser
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
import psycopg2
import psycopg2.errors


def _utc_aware(dt):
    """Return a timezone-aware datetime in UTC. Feed and DB datetimes may be naive or aware."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _insert_domain_article(cur, schema_name: str, insert_vals: tuple, paper_meta=None, quality_version=None, quality_tier=None):
    """
    Insert into {schema}.articles with provenance columns when present.
    insert_vals: title, url, content, summary, published_at, created_at, source_domain,
                 quality_score, bias_score, enrichment_status, enrichment_attempts
    """
    published_at = insert_vals[4]
    created_at = insert_vals[5]
    event_date = published_at or created_at
    ingestion_date = created_at

    meta_obj: dict = {}

    if paper_meta:
        meta_obj.update(paper_meta)

    # quality_version column exists; write provenance (Phase B1)
    qv_sql_extra = ", quality_version" if quality_version is not None else ""
    qv_val_extra = ", %s" if quality_version is not None else ""
    
    # quality_tier column exists; compute tier from score
    qt_sql_extra = ", quality_tier" if quality_tier is not None else ""
    qt_val_extra = ", %s" if quality_tier is not None else ""

    if meta_obj:
        try:
            cur.execute(
                f"""
                INSERT INTO {schema_name}.articles
                (title, url, content, summary, published_at, created_at, source_domain,
                 quality_score, bias_score, enrichment_status, enrichment_attempts, metadata,
                 event_date, ingestion_date{qv_sql_extra}{qt_sql_extra})
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s{qv_val_extra}{qt_val_extra})
                RETURNING id
                """,
                (
                    *insert_vals,
                    json.dumps(meta_obj),
                    event_date,
                    ingestion_date,
                    quality_version,
                    quality_tier,
                ),
            )
            return
        except psycopg2.errors.UndefinedColumn:
            cur.execute(
                f"""
                INSERT INTO {schema_name}.articles
                (title, url, content, summary, published_at, created_at, source_domain,
                 quality_score, bias_score, enrichment_status, enrichment_attempts, metadata)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)
                RETURNING id
                """,
                (*insert_vals, json.dumps(meta_obj)),
            )
            return

    try:
        cur.execute(
            f"""
            INSERT INTO {schema_name}.articles
            (title, url, content, summary, published_at, created_at, source_domain,
             quality_score, bias_score, enrichment_status, enrichment_attempts,
             event_date, ingestion_date{qv_sql_extra}{qt_sql_extra})
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s{qv_val_extra}{qt_val_extra})
            RETURNING id
            """,
            (*insert_vals, event_date, ingestion_date, quality_version, quality_tier),
        )
    except psycopg2.errors.UndefinedColumn:
        cur.execute(
            f"""
            INSERT INTO {schema_name}.articles
            (title, url, content, summary, published_at, created_at, source_domain,
             quality_score, bias_score, enrichment_status, enrichment_attempts)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING id
            """,
            insert_vals,
        )


from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeoutError

# Add parent directory to path for service imports
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from api.shared.article_processing_gates import (
    article_eligible_for_context,
    finalize_rss_enrichment_after_inline,
    rss_item_passes_ingest_gates,
)
from services.bias_detection_service import calculate_domain_bias_score

# Credit-card / banking product native ads and CNN commerce verticals (Underscored, etc.).
# Used by is_advertisement and quality scoring — not hard news.
_FINANCIAL_NATIVE_AD_PHRASES: tuple[str, ...] = (
    "subject to credit approval",
    "member fdic",
    "member fdic.",
    "0% intro apr",
    "introductory apr",
    "intro apr",
    "see issuer",
    "see rates and fees",
    "rates & fees",
    "rates and fees",
    "variable apr",
    "credit card offer",
    "credit card offers",
    "best credit cards",
    "cash back rewards",
    "earn unlimited",
    "points per dollar",
    "terms apply",
    "cnn underscored",
    "partner offer",
    "paid partner",
    "bonus miles after",
    "bonus points after",
    "earn miles on every",
    "earn points on every",
    "prequalified offer",
    "pre-approved offer",
)

# Legal / professional-services software promos (Lexis, Westlaw, etc.) — not court news.
_LEGAL_SOFTWARE_NATIVE_AD_PHRASES: tuple[str, ...] = (
    "product spotlight",
    "product spotlight:",
    "lexis create",
    "lexis® create",
    "lexis create+",
    "lexis® create+",
    "create+ for litigators",
    "for litigators —",
    "lexis+ ai",
    "lexis+ for",
    "lexisnexis create",
    "powered by lexisnexis",
    "sponsored by lexis",
    "sponsored by lexisnexis",
    "presented by lexisnexis",
    "westlaw edge free trial",
    "try westlaw free",
    "westlaw precision",
    "practical law free trial",
    "casetext co-counsel",
    "harvey ai for law firms",
    "legal tech demo",
    "schedule your demo",
    "book a demo with",
    "free firm trial",
    "legal practice management software",
    "case management software for lawyers",
    "westlaw free trial",
    "lexis free trial",
    "lexisnexis free trial",
    "try lexis",
    "try westlaw",
    "upgrade to westlaw",
    "upgrade to lexis",
)

# DTC pharma / drug marketing and telehealth promo — not trial outcomes or regulatory news.
_MEDICINE_PHARMA_NATIVE_AD_PHRASES: tuple[str, ...] = (
    "savings card",
    "copay card",
    "instant savings offer",
    "pay as little as $",
    "pay no more than",
    "$0 copay",
    "eligible commercially insured",
    "eligible patients may pay",
    "not actual patients",
    "not actual patient",
    "not a real patient",
    "actor portrayal",
    "paid actor",
    "paid actors",
    "paid spokesperson",
    "prescribing information and medication guide",
    "scroll for important safety",
    "scroll for isi",
    "important safety information, including boxed warning",
    "fda-approved treatment option",
    "prescription treatment website",
    "get your prescription online",
    "same-day prescription delivery",
    "order medication online",
    "weight loss prescription online",
    "miracle supplement",
    "this statement has not been evaluated by the fda",
    "not intended to diagnose, treat, cure",
)

# AI chatbot / LLM SaaS promos — not research papers, benchmarks, or policy news.
_AI_BOT_NATIVE_AD_PHRASES: tuple[str, ...] = (
    "ai chatbot free trial",
    "no-code ai chatbot",
    "no-code chatbot",
    "white-label ai chatbot",
    "white-label chatbot",
    "custom ai chatbot for your",
    "ai chatbot for your business",
    "ai chatbot for your website",
    "automate customer service with ai",
    "customer service ai chatbot",
    "conversational ai platform",
    "enterprise ai chatbot",
    "sales ai bot",
    "ai sdr",
    "ai sales assistant",
    "hire an ai employee",
    "digital worker powered by ai",
    "replace your support team with ai",
    "gpt for your business",
    "custom gpt for your",
    "build your own chatgpt",
    "clone yourself with ai",
    "deploy your llm in minutes",
    "rag-as-a-service",
    "try our ai assistant",
    "book a demo with our ai",
    "start your free ai trial",
    "unlimited ai messages",
    "ai agent free trial",
    "virtual assistant for your sales team",
    "automate your workflow with our ai",
    "get more leads with ai bots",
)


def _native_vertical_promo_match(lower: str) -> bool:
    """Legal SaaS, pharma DTC-style, or AI bot/SaaS promo copy (substring, case-insensitive)."""
    if any(p in lower for p in _LEGAL_SOFTWARE_NATIVE_AD_PHRASES):
        return True
    if any(p in lower for p in _MEDICINE_PHARMA_NATIVE_AD_PHRASES):
        return True
    if any(p in lower for p in _AI_BOT_NATIVE_AD_PHRASES):
        return True
    return False


def _url_looks_like_commerce_native(url: str) -> bool:
    """CNN Underscored and similar paths are commerce, not politics news."""
    u = (url or "").lower()
    return any(
        p in u
        for p in (
            "/cnn-underscored",
            "/underscored/",
            "/cnn/cnn-underscored",
            "/videos/cnn-underscored",
        )
    )


# Personal-finance affiliate / card-comparison sites (paths are not hard news).
_FINANCE_AFFILIATE_URL_FRAGMENTS: tuple[str, ...] = (
    "nerdwallet.com",
    "bankrate.com",
    "thepointsguy.com",
    "creditcards.com",
    "cardratings.com",
    "wallethub.com",
    "comparecards.com",
    "doctorofcredit.com",
    "millionmilesecrets.com",
    "upgradedpoints.com",
    "/personal-finance/credit-cards",
    "/money/credit-cards",
    "/finance/credit-cards",
)


def _url_looks_like_finance_affiliate_vertical(url: str) -> bool:
    u = (url or "").lower()
    if not u:
        return False
    return any(p in u for p in _FINANCE_AFFILIATE_URL_FRAGMENTS)


def _commerce_or_finance_vertical_url(url: str) -> bool:
    return _url_looks_like_commerce_native(url) or _url_looks_like_finance_affiliate_vertical(
        url
    )


_CC_ROUNDUP_TITLE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)^(the\s+)?(best|top|our|these)\s+\d+\s+.*\bcredit\s+cards?\b"),
    re.compile(
        r"(?i)^(the\s+)?(best|top)\s+(cash[-\s]?back|rewards|travel|student|business)\s+cards?\b"
    ),
    re.compile(r"(?i)^(compare|comparing)\s+(the\s+)?(best\s+)?.*\bcredit\s+cards?\b"),
    re.compile(r"(?i)\bcredit\s+card\s+rewards\b.*\b(best|top|our|compare)\b"),
)


def _title_looks_like_credit_card_product_roundup(title: str) -> bool:
    """
    Card marketing / roundup titles when the RSS body is empty or too short to match phrases.
    Skips likely policy/regulatory stories that mention credit cards in passing.
    """
    if not title or len(title.strip()) < 6:
        return False
    tl = title.lower()
    if re.search(
        r"\b(bill|bills|law|hearing|hearings|vote|votes|voted|cfpb|ftc|fcc|"
        r"lawsuit|lawsuits|settlement|settlements|regulation|regulations|interchange|"
        r"congress|senate|house|committee)\b",
        tl,
    ):
        return False
    for pat in _CC_ROUNDUP_TITLE_PATTERNS:
        if pat.search(title):
            return True
    return False



# Import deduplication system
try:
    from api.modules.deduplication import DeduplicationManager

    DEDUPLICATION_AVAILABLE = True
except ImportError:
    DEDUPLICATION_AVAILABLE = False
    logger = logging.getLogger(__name__)
    logger.warning("Deduplication system not available - falling back to basic collection")

# Configure logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


_rss_http_session: requests.Session | None = None


def _rss_http_user_agent() -> str:
    return os.environ.get(
        "RSS_HTTP_USER_AGENT",
        "NewsIntelligence/1.0 (+https://github.com/news-intelligence)",
    )


def _get_rss_http_session() -> requests.Session:
    """Shared requests session: retries, consistent User-Agent."""
    global _rss_http_session
    if _rss_http_session is None:
        s = requests.Session()
        retries = Retry(
            total=3,
            connect=3,
            read=3,
            backoff_factor=0.5,
            status_forcelist=[429, 500, 502, 503, 504],
        )
        adapter = HTTPAdapter(max_retries=retries)
        s.mount("http://", adapter)
        s.mount("https://", adapter)
        s.headers.update({"User-Agent": _rss_http_user_agent()})
        _rss_http_session = s
    return _rss_http_session


def _rss_fetch_timeout() -> int:
    try:
        return max(5, int(os.environ.get("RSS_TIMEOUT", "30").strip() or "30"))
    except ValueError:
        return 30


def _rss_env_int(name: str, default: int, lo: int, hi: int) -> int:
    try:
        n = int(os.environ.get(name, str(default)).strip() or default)
    except ValueError:
        n = default
    return max(lo, min(hi, n))


def _rss_feed_process_timeout_sec() -> int:
    """Wall clock for one feed including parse + inline fetches (RSS_FEED_PROCESS_TIMEOUT_SEC)."""
    return _rss_env_int("RSS_FEED_PROCESS_TIMEOUT_SEC", 45, 10, 300)


def _rss_cycle_deadline_sec() -> int:
    """Stop starting new feeds so the 10-minute secondary loop can sleep (RSS_CYCLE_DEADLINE_SEC)."""
    return _rss_env_int("RSS_CYCLE_DEADLINE_SEC", 480, 60, 3600)


# Reader production silos — round-robin these ahead of legal/neurodiversity clones.
_RSS_PRODUCTION_DOMAIN_ORDER = (
    "politics",
    "finance",
    "artificial-intelligence",
    "medicine",
)


def _rss_domain_rank(domain_key: str) -> int:
    k = (domain_key or "").strip().lower().replace("_", "-")
    try:
        return _RSS_PRODUCTION_DOMAIN_ORDER.index(k)
    except ValueError:
        return 100


def _interleave_feeds_round_robin(feeds_by_domain: list[list]) -> list:
    """Mix silos so one domain cannot consume the whole cycle deadline."""
    lists = [list(x) for x in feeds_by_domain if x]
    if not lists:
        return []
    out: list = []
    remaining = True
    while remaining:
        remaining = False
        for lst in lists:
            if lst:
                out.append(lst.pop(0))
                remaining = True
    return out


def _rss_inline_fail_streak_limit() -> int:
    """Give up inline HTTP for the rest of a feed after this many failed fetches."""
    return _rss_env_int("RSS_INLINE_FAIL_STREAK", 2, 1, 20)


def _rss_inline_fulltext_enabled() -> bool:
    v = os.environ.get("RSS_INLINE_FULLTEXT", "1").strip().lower()
    return v not in ("0", "false", "no", "off")


# Hosts whose article HTML is a cookie/login wall. RSS XML is still ingested; skip inline fetch.
_INLINE_SKIP_HOSTS = (
    "nature.com",
    "idp.nature.com",
)


def _host_blocks_inline_fetch(url: str | None) -> bool:
    """True when fetching the article URL cannot yield public HTML (cookie wall / login idp)."""
    if not url:
        return False
    raw = str(url).strip().lower()
    if "cookies_not_supported" in raw:
        return True
    try:
        host = (urlparse(raw).hostname or "").lower()
    except Exception:
        return False
    if host.startswith("www."):
        host = host[4:]
    if not host:
        return False
    for suffix in _INLINE_SKIP_HOSTS:
        if host == suffix or host.endswith("." + suffix):
            return True
    return False


class _RssInlineBudget:
    """Per-feed cap on inline HTTP so a paywall publisher cannot stall the RSS cycle."""

    def __init__(
        self,
        deadline_mono: float | None = None,
        fail_streak_limit: int | None = None,
    ):
        timeout = _rss_feed_process_timeout_sec()
        self.deadline_mono = (
            time.monotonic() + timeout if deadline_mono is None else deadline_mono
        )
        self.fail_streak_limit = (
            _rss_inline_fail_streak_limit()
            if fail_streak_limit is None
            else fail_streak_limit
        )
        self.fail_streak = 0
        self.gave_up = False

    def remaining(self) -> bool:
        if time.monotonic() >= self.deadline_mono:
            self.gave_up = True
            return False
        return True

    def allow_fetch(self, url: str | None) -> bool:
        if not self.remaining():
            return False
        if self.fail_streak >= self.fail_streak_limit:
            self.gave_up = True
            return False
        if _host_blocks_inline_fetch(url):
            return False
        return True

    def record_attempt(self, success: bool) -> None:
        if success:
            self.fail_streak = 0
            return
        self.fail_streak += 1
        if self.fail_streak >= self.fail_streak_limit:
            self.gave_up = True


def _rss_summary_from_body(html_or_text: str | None, *, max_len: int = 400) -> str:
    """Plain excerpt for articles.summary at ingest (home dek); enrichment may replace later."""
    if not html_or_text:
        return ""
    t = re.sub(r"<[^>]+>", " ", html_or_text)
    t = re.sub(r"\s+", " ", t).strip()
    if len(t) <= max_len:
        return t
    return t[: max_len - 1].rsplit(" ", 1)[0] + "…"


def _rss_plain_text_len(html_or_text: str | None) -> int:
    """Approximate visible text length (strip tags) for deciding snippet vs full body."""
    if not html_or_text:
        return 0
    t = re.sub(r"<[^>]+>", " ", html_or_text)
    t = re.sub(r"\s+", " ", t).strip()
    return len(t)


def _rss_fulltext_fetch_threshold() -> int:
    """
    If RSS body plaintext is shorter than this, try trafilatura on the article URL at ingest.
    Default 900 — catches most headline+teaser feeds while avoiding redundant fetches when
    the feed already carries content:encoded. Override: RSS_FULLTEXT_FETCH_THRESHOLD_CHARS.
    """
    try:
        return max(200, int(os.environ.get("RSS_FULLTEXT_FETCH_THRESHOLD_CHARS", "900")))
    except ValueError:
        return 900


def _rss_should_fetch_fulltext(body: str | None, url: str | None) -> bool:
    if not url or not str(url).strip():
        return False
    if _host_blocks_inline_fetch(url):
        return False
    try:
        from services.article_content_enrichment_service import needs_arxiv_fulltext

        arxiv = bool(needs_arxiv_fulltext(url, body))
    except Exception:
        arxiv = "arxiv.org" in str(url).lower()
    if not _rss_inline_fulltext_enabled() and not arxiv:
        return False
    if os.environ.get("RSS_ALWAYS_FETCH_FULLTEXT", "").strip().lower() in ("1", "true", "yes"):
        return True
    # arXiv abs/HTML pages ship abstracts (~1–2k chars) that would otherwise skip enrichment.
    if arxiv:
        return True
    return _rss_plain_text_len(body) < _rss_fulltext_fetch_threshold()


def _rss_entry_savepoint_release(feed_cur) -> None:
    """End per-entry subtransaction after a skip or merge path (keeps outer xact healthy)."""
    try:
        feed_cur.execute("RELEASE SAVEPOINT sp_article")
    except Exception:
        try:
            feed_cur.execute("ROLLBACK TO SAVEPOINT sp_article")
        except Exception:
            pass


def _rss_entry_savepoint_rollback(feed_cur, feed_conn) -> None:
    """Undo failed entry so the connection is not left in aborted state.

    Do not ``connection.rollback()`` when no savepoint exists — that closes
    the feed cursor and aborts the later batch INSERT (``cursor already closed``).
    """
    try:
        feed_cur.execute("ROLLBACK TO SAVEPOINT sp_article")
    except Exception:
        pass


def _rss_release_before_slow_io(feed_cur, feed_conn) -> None:
    """Commit any open savepoint/xact before HTTP so the pool is not idle-in-transaction."""
    _rss_entry_savepoint_release(feed_cur)
    try:
        feed_conn.commit()
    except Exception:
        try:
            feed_conn.rollback()
        except Exception:
            pass


def _extract_rss_entry_body(entry) -> str:
    """
    Best-effort article HTML/text from a feedparser entry.
    Prefer the longest plaintext among content:encoded blocks; otherwise summary/description.
    """
    candidates: list[tuple[str, str, int]] = []
    if isinstance(entry, dict):
        raw_content = entry.get("content")
    else:
        raw_content = getattr(entry, "content", None)
    if raw_content:
        for block in raw_content:
            if not isinstance(block, dict):
                continue
            val = (block.get("value") or "").strip()
            if not val:
                continue
            candidates.append(("content", val, _rss_plain_text_len(val)))
    for key in ("summary", "description"):
        try:
            raw = entry.get(key, "") if hasattr(entry, "get") else getattr(entry, key, "") or ""
        except (AttributeError, TypeError):
            raw = getattr(entry, key, "") or ""
        val = (raw or "").strip() if isinstance(raw, str) else str(raw or "").strip()
        if val:
            candidates.append((key, val, _rss_plain_text_len(val)))
    if not candidates:
        return ""
    # Longest plaintext first; tie-break: prefer content blocks over summary/description
    pref = {"content": 0, "summary": 1, "description": 2}
    candidates.sort(key=lambda x: (-x[2], pref.get(x[0], 9)))
    return candidates[0][1]


def _maybe_inline_fetch_article_body(
    rss_body: str, url: str | None, budget: _RssInlineBudget | None = None
) -> tuple[str, bool, bool]:
    """
    Optionally fetch full article text from URL when the feed body looks like a snippet.
    Returns (body_for_store, trafilatura_attempted, trafilatura_ok).
    """
    if budget is not None and not budget.allow_fetch(url):
        return rss_body, False, False
    if not _rss_should_fetch_fulltext(rss_body, url):
        return rss_body, False, False
    try:
        from services.article_content_enrichment_service import enrich_article_content

        full_text, ok = enrich_article_content(url)
        success = bool(ok and full_text)
        if budget is not None:
            budget.record_attempt(success)
        if success:
            return full_text, True, True
        return rss_body, True, False
    except Exception:
        if budget is not None:
            budget.record_attempt(False)
        return rss_body, True, False


def fetch_and_parse_rss(feed_url: str):
    """
    Fetch feed with retries and parse via feedparser.
    If RSS_HTML_FEED_DISCOVERY=true and the URL returns HTML with no entries, try <link rel=alternate> RSS/Atom.
    """
    timeout = _rss_fetch_timeout()
    session = _get_rss_http_session()
    r = session.get(feed_url, timeout=timeout)
    r.raise_for_status()
    content = r.content
    ct = (r.headers.get("Content-Type") or "").lower()
    parsed = feedparser.parse(content)
    entries = getattr(parsed, "entries", None) or []
    if (
        len(entries) == 0
        and "html" in ct
        and os.environ.get("RSS_HTML_FEED_DISCOVERY", "").lower() in ("1", "true", "yes")
    ):
        try:
            text = r.text
            m = re.search(
                r'<link[^>]+type=["\']application/(?:rss|atom)\+xml["\'][^>]+href=["\']([^"\']+)["\']',
                text,
                re.I,
            )
            if not m:
                m = re.search(
                    r'<link[^>]+href=["\']([^"\']+)["\'][^>]+type=["\']application/(?:rss|atom)\+xml',
                    text,
                    re.I,
                )
            if m:
                alt = m.group(1).strip()
                if alt.startswith("//"):
                    alt = "https:" + alt
                elif alt.startswith("/"):
                    alt = urljoin(feed_url, alt)
                r2 = session.get(alt, timeout=timeout)
                r2.raise_for_status()
                parsed = feedparser.parse(r2.content)
        except Exception as e:
            logger.debug("RSS HTML feed discovery failed: %s", e)
    return parsed


def _rss_max_entries_per_feed() -> int:
    """Cap items processed per feed per run (env RSS_MAX_ENTRIES_PER_FEED, default 100, clamped 1–500)."""
    try:
        n = int(os.environ.get("RSS_MAX_ENTRIES_PER_FEED", "100").strip() or "100")
    except ValueError:
        n = 100
    return max(1, min(n, 500))



# Use shared pool (run with api as cwd or PYTHONPATH=api)
from api.shared.database import get_db_config
from api.shared.database import get_db_connection as _get_conn
from api.shared.pipeline_state_constants import QUEUE_PENDING, QUEUE_PROCESSING, QUEUE_COMPLETED, QUEUE_FAILED


def get_db_connection():
    """Get database connection from shared pool. Raises if DB unreachable."""
    return _get_conn()


def calculate_article_impact_score(title: str, content: str) -> float:
    """
    Calculate a simple impact score (0.0-1.0) for an article.

    Higher scores indicate more important/newsworthy content.
    Lower scores indicate fluff, lifestyle, or low-impact content.

    Args:
        title: Article title
        content: Article content/summary

    Returns:
        Impact score between 0.0 and 1.0
    """
    text_to_check = f"{title} {content}".lower()
    score = 0.5  # Base score

    # High-impact indicators (increase score)
    high_impact_keywords = [
        # Breaking news / Urgency
        "breaking",
        "urgent",
        "crisis",
        "emergency",
        "alert",
        "warning",
        "developing",
        "exclusive",
        "just in",
        "live",
        "update",
        "latest",
        "reports",
        # Policy & Government
        "policy",
        "policies",
        "legislation",
        "regulation",
        "regulations",
        "law",
        "laws",
        "bill",
        "bills",
        "act",
        "acts",
        "congress",
        "parliament",
        "senate",
        "house",
        "government",
        "official",
        "officials",
        "minister",
        "ministers",
        "president",
        "prime minister",
        "cabinet",
        "administration",
        "executive",
        "legislative",
        "judicial",
        "supreme court",
        "federal",
        "state",
        "municipal",
        # Elections & Democracy
        "election",
        "elections",
        "vote",
        "voting",
        "campaign",
        "campaigns",
        "poll",
        "polls",
        "ballot",
        "ballots",
        "candidate",
        "candidates",
        "primary",
        "primaries",
        "referendum",
        "referendums",
        "democracy",
        "democratic",
        "republican",
        "constituency",
        "constituencies",
        "electoral",
        "voter",
        "voters",
        # Economy & Finance
        "economy",
        "economic",
        "economics",
        "market",
        "markets",
        "financial",
        "finance",
        "trade",
        "trading",
        "gdp",
        "inflation",
        "deflation",
        "recession",
        "depression",
        "unemployment",
        "employment",
        "jobs",
        "wages",
        "salary",
        "salaries",
        "interest rate",
        "interest rates",
        "federal reserve",
        "fed",
        "central bank",
        "stock market",
        "stocks",
        "bonds",
        "currency",
        "currencies",
        "exchange rate",
        "budget",
        "deficit",
        "surplus",
        "debt",
        "tax",
        "taxes",
        "taxation",
        "tariff",
        "tariffs",
        "sanctions",
        "embargo",
        "embargoes",
        "merger",
        "mergers",
        "acquisition",
        "acquisitions",
        "ipo",
        "bankruptcy",
        "foreclosure",
        "foreclosures",
        "default",
        "defaults",
        # Business & Corporate
        "corporation",
        "corporations",
        "company",
        "companies",
        "business",
        "businesses",
        "industry",
        "industries",
        "sector",
        "sectors",
        "quarterly",
        "earnings",
        "revenue",
        "profit",
        "profits",
        "loss",
        "losses",
        "shareholder",
        "shareholders",
        "ceo",
        "cfo",
        "executive",
        "executives",
        "board",
        "board of directors",
        # International Relations
        "international",
        "diplomatic",
        "diplomacy",
        "treaty",
        "treaties",
        "alliance",
        "alliances",
        "summit",
        "summits",
        "negotiation",
        "negotiations",
        "agreement",
        "agreements",
        "trade deal",
        "trade war",
        "conflict",
        "conflicts",
        "war",
        "peace",
        "ceasefire",
        "truce",
        "military",
        "defense",
        "defence",
        "nato",
        "united nations",
        "un",
        "who",
        "wto",
        "imf",
        "world bank",
        # Legal & Justice
        "investigation",
        "investigations",
        "probe",
        "probes",
        "inquiry",
        "inquiries",
        "scandal",
        "scandals",
        "corruption",
        "fraud",
        "lawsuit",
        "lawsuits",
        "trial",
        "trials",
        "court",
        "courts",
        "judge",
        "judges",
        "jury",
        "announcement",
        "announcements",
        "decision",
        "decisions",
        "ruling",
        "rulings",
        "verdict",
        "verdicts",
        "sentence",
        "sentencing",
        "appeal",
        "appeals",
        "prosecution",
        "prosecutor",
        "attorney",
        "attorneys",
        "lawyer",
        "lawyers",
        # Social & Public Policy
        "healthcare",
        "health care",
        "medicare",
        "medicaid",
        "social security",
        "education",
        "school",
        "schools",
        "university",
        "universities",
        "college",
        "colleges",
        "immigration",
        "immigrant",
        "immigrants",
        "refugee",
        "refugees",
        "climate",
        "environment",
        "environmental",
        "emissions",
        "carbon",
        "renewable",
        "energy",
        "infrastructure",
        "transportation",
        "housing",
        "homelessness",
        "poverty",
        "inequality",
        "discrimination",
        "civil rights",
        "human rights",
        # Technology & Innovation
        "technology",
        "tech",
        "innovation",
        "artificial intelligence",
        "ai",
        "cybersecurity",
        "cyber attack",
        "data breach",
        "privacy",
        "regulation",
        "startup",
        "startups",
        "venture capital",
        "investment",
        "investments",
        # Impact & Consequences
        "impact",
        "impacts",
        "consequence",
        "consequences",
        "effect",
        "effects",
        "implication",
        "implications",
        "significance",
        "important",
        "major",
        "significant",
        "critical",
        "crucial",
        "historic",
        "historical",
        "unprecedented",
        "first time",
        "milestone",
        "landmark",
        "watershed",
    ]

    # Count high-impact keyword matches (more matches = higher score)
    high_impact_matches = sum(1 for keyword in high_impact_keywords if keyword in text_to_check)
    if high_impact_matches > 0:
        # Boost score based on number of matches (diminishing returns)
        score += min(0.3, high_impact_matches * 0.03)  # Max +0.3 boost

    # Low-impact indicators — only clearly non-news content (no ambiguous terms)
    low_impact_keywords = [
        # Recipes / cooking (unambiguous)
        "recipe",
        "recipes",
        "how to cook",
        "cooking tips",
        "meal prep",
        "food blog",
        "cookbook",
        "cooking show",
        # Home / lifestyle tips (unambiguous)
        "home decor",
        "diy project",
        "organizing tips",
        "cleaning tips",
        "gift wrapping",
        "skincare routine",
        "makeup tutorial",
        "outfit ideas",
        "wardrobe tips",
        "packing tips",
        # Clickbait patterns (unambiguous)
        "you won't believe",
        "one weird trick",
        "doctors hate",
        "hack that will",
        "this one thing",
        "number one reason",
        # Advice columns (unambiguous)
        "dear abby",
        "ask amy",
        "horoscope",
        "horoscopes",
        "zodiac",
        # Sponsored content (unambiguous)
        "sponsored content",
        "paid partnership",
        "advertorial",
    ]

    # Count low-impact keyword matches (more matches = lower score)
    low_impact_matches = sum(1 for keyword in low_impact_keywords if keyword in text_to_check)
    if low_impact_matches > 0:
        # Reduce score based on number of matches
        score -= min(0.4, low_impact_matches * 0.08)  # Max -0.4 reduction

    # Content length factor (longer articles often more substantial)
    content_length = len(content or "")
    if content_length > 2000:
        score += 0.15  # Very long articles often more in-depth
    elif content_length > 1000:
        score += 0.1
    elif content_length > 500:
        score += 0.05
    elif content_length < 200:
        score -= 0.15  # Very short articles often fluff

    # Title analysis (news titles vs clickbait)
    title_lower = title.lower()
    if any(phrase in title_lower for phrase in ["breaking", "urgent", "exclusive", "developing"]):
        score += 0.1  # Breaking news indicators
    if any(
        phrase in title_lower
        for phrase in ["you won't believe", "shocking", "amazing trick", "one weird"]
    ):
        score -= 0.2  # Clickbait indicators

    # Clamp to 0.0-1.0 range
    return max(0.0, min(1.0, score))


def calculate_article_quality_score(
    title: str, content: str, source: str = "", url: str = ""
) -> float:
    """
    Calculate a simple quality score (0.0-1.0) for an article.

    Based on content length, structure, and source reliability.

    Args:
        title: Article title
        content: Article content/summary
        source: Source name/domain
        url: Article URL (used to skip CNN commerce boost and cap native-ad quality)

    Returns:
        Quality score between 0.0 and 1.0
    """
    score = 0.5  # Base score

    # Content length factor
    content_length = len(content or "")
    if content_length > 1000:
        score += 0.2
    elif content_length > 500:
        score += 0.1
    elif content_length < 200:
        score -= 0.2

    # Title quality (not too short, not clickbait)
    title_length = len(title or "")
    if 20 <= title_length <= 100:
        score += 0.1
    elif title_length < 10:
        score -= 0.1

    # Source reliability (reputable sources get boost)
    reputable_sources = [
        # Wire services & major news
        "reuters",
        "ap news",
        "associated press",
        "bbc",
        "bloomberg",
        "financial times",
        "wall street journal",
        "wsj",
        "economist",
        "guardian",
        "new york times",
        "washington post",
        "cnn",
        "fox news",
        "nbc",
        "abc",
        "cbs",
        "pbs",
        "npr",
        "ap",
        "afp",
        "agence france-presse",
        # Financial news
        "bloomberg",
        "financial times",
        "ft",
        "wall street journal",
        "wsj",
        "marketwatch",
        "cnbc",
        "yahoo finance",
        "forbes",
        "fortune",
        "barrons",
        "investors business daily",
        "seeking alpha",
        # International
        "bbc",
        "guardian",
        "telegraph",
        "times",
        "independent",
        "le monde",
        "der spiegel",
        "frankfurter allgemeine",
        # Business
        "harvard business review",
        "mckinsey",
        "boston consulting",
        "strategy+business",
        "sloan review",
    ]
    source_lower = source.lower()
    commerce_url = _commerce_or_finance_vertical_url(url)
    # Do not boost "CNN" in source name for CNN Underscored / commerce URLs — those are ads.
    if any(reputable in source_lower for reputable in reputable_sources) and not commerce_url:
        score += 0.15

    # Content structure indicators (journalistic quality markers)
    text_to_check = (title + " " + content + " " + (url or "")).lower()
    quality_indicators = [
        # Attribution & sources
        "according to",
        "reported",
        "sources",
        "source",
        "official",
        "officials",
        "spokesperson",
        "spokesman",
        "spokeswoman",
        "statement",
        "announced",
        # Data & evidence
        "data",
        "statistics",
        "statistical",
        "study",
        "studies",
        "research",
        "analysis",
        "analyst",
        "analysts",
        "report",
        "reports",
        "survey",
        "poll",
        "polls",
        "findings",
        "evidence",
        "figures",
        "numbers",
        # Professional terms
        "expert",
        "experts",
        "economist",
        "economists",
        "analyst",
        "analysts",
        "professor",
        "researcher",
        "scholar",
        "academic",
        "institution",
        # News structure
        "breaking",
        "developing",
        "update",
        "latest",
        "exclusive",
        "investigation",
        "inquiry",
        "probe",
        "hearing",
        "testimony",
    ]
    indicator_count = sum(1 for indicator in quality_indicators if indicator in text_to_check)
    score += min(0.2, indicator_count * 0.025)  # Max +0.2 boost for quality indicators

    # Clamp to 0.0-1.0 range
    score = max(0.0, min(1.0, score))
    # Financial / legal SaaS native ads often still reach ~0.4–0.5 from length + source boost; force below ingest cutoff.
    if commerce_url or any(p in text_to_check for p in _FINANCIAL_NATIVE_AD_PHRASES):
        score = min(score, 0.22)
    if _native_vertical_promo_match(text_to_check):
        score = min(score, 0.22)
    if _title_looks_like_credit_card_product_roundup(title):
        score = min(score, 0.22)
    return score


def _quality_score_to_tier(qscore: float) -> int:
    """Map a 0-1 quality score to tier 1-4. Mirrors ContentQualityService._assign_quality_tier.

    Tier meanings:
        1 = best (intelligence grade, >=0.8)
        2 = good (>=0.6)
        3 = medium (>=0.4)
        4 = low-value / clickbait (<0.4)
    """
    if qscore is None:
        return 4
    if qscore >= 0.8:
        return 1
    if qscore >= 0.6:
        return 2
    if qscore >= 0.4:
        return 3
    return 4


def is_clickbait_title(title: str) -> bool:
    """
    Check if article title is clickbait.
    Excludes news briefs, press releases, and official filings.

    Args:
        title: Article title

    Returns:
        True if title is clickbait, False otherwise
    """
    if not title:
        return False

    title_lower = title.lower()

    # Allow official/press release indicators (these are NOT clickbait)
    official_indicators = [
        "press release",
        "press release:",
        "for immediate release",
        "official statement",
        "official announcement",
        "filing",
        "filed",
        "sec filing",
        "sec form",
        "regulatory filing",
        "news brief",
        "brief:",
        "announcement:",
        "statement:",
        "report:",
    ]

    # If it's an official document, it's not clickbait
    if any(indicator in title_lower for indicator in official_indicators):
        return False

    # Clickbait patterns
    clickbait_patterns = [
        r"you won\'t believe",
        r"shocking.*will.*blow.*mind",
        r"amazing trick",
        r"one weird trick",
        r"doctors hate",
        r"this one thing",
        r"number one reason",
        r"secret.*will.*blow.*mind",
        r"\d+.*things.*need.*know",
        r"before.*die",
        r"changed.*life.*forever",
        r"everyone.*talking.*about",
        r"going.*viral",
        r"trending.*now",
        r"you.*never.*guess",
        r"what.*happens.*next.*shock",
    ]

    for pattern in clickbait_patterns:
        if re.search(pattern, title_lower):
            return True

    return False


def is_advertisement(title: str, content: str, url: str = "") -> bool:
    """
    Check if article is an advertisement or sponsored content.
    Excludes press releases and official announcements.

    Args:
        title: Article title
        content: Article content
        url: Article URL

    Returns:
        True if article is an ad, False otherwise
    """
    text_to_check = f"{title} {content} {url}".lower()

    # Allow official/press release indicators (these are NOT ads)
    official_indicators = [
        "press release",
        "for immediate release",
        "official statement",
        "official announcement",
        "filing",
        "sec filing",
        "regulatory filing",
        "news brief",
        "announcement:",
        "statement:",
        "report:",
    ]

    # If it's an official document, it's not an ad
    if any(indicator in text_to_check for indicator in official_indicators):
        return False

    # Title-only / URL-only signals (RSS body often empty for card roundups)
    if _title_looks_like_credit_card_product_roundup(title):
        return True
    if _url_looks_like_finance_affiliate_vertical(url):
        return True

    # Advertisement indicators
    # Substrings only — never bare "deal"/"sale"/"marketing" (politics/finance news).
    ad_indicators = [
        "sponsored",
        "sponsored content",
        "advertisement",
        "advertisements",
        "paid partnership",
        "affiliate",
        "buy now",
        "shop now",
        "limited time offer",
        "special offer",
        "promo code",
        "coupon",
        "click here to",
        "order now",
        "get yours",
        "shop here",
        "advertorial",
    ]

    # Check for ad indicators
    for indicator in ad_indicators:
        if indicator in text_to_check:
            return True

    for phrase in _FINANCIAL_NATIVE_AD_PHRASES:
        if phrase in text_to_check:
            return True

    if _native_vertical_promo_match(text_to_check):
        return True

    if _commerce_or_finance_vertical_url(url):
        return True

    # URL patterns that indicate ads
    ad_url_patterns = [
        "/ad/",
        "/ads/",
        "/advertisement/",
        "/sponsored/",
        "/promo/",
        "/promotion/",
        "/shop/",
        "/store/",
        "/buy/",
        "/deal/",
        "/offer/",
    ]

    url_lower = url.lower()
    if any(pattern in url_lower for pattern in ad_url_patterns):
        return True

    return False


def is_excluded_content(
    title: str, content: str, feed_name: str = "", feed_url: str = "", domain: str = ""
) -> bool:
    """
    Check if article should be excluded (sports, entertainment, pop culture).
    When domain is provided, also applies domain-specific exclusion keywords
    from domain_synthesis_config (e.g. artificial-intelligence excludes chatbot spam keywords).

    Args:
        title: Article title
        content: Article content/summary
        feed_name: Name of the RSS feed
        feed_url: URL of the RSS feed
        domain: Domain key for domain-specific filtering

    Returns:
        True if article should be excluded, False otherwise
    """
    # Combine all text for checking
    text_to_check = f"{title} {content} {feed_name}".lower()

    # Briefing config hard-exclude (global + per-domain exclude_keywords)
    try:
        from services.briefing_filter_helper import get_ingest_exclude_keywords

        for kw in get_ingest_exclude_keywords(domain or None):
            if kw and kw in text_to_check:
                logger.debug(
                    "Article excluded (briefing_filters ingest exclude %r): %s...",
                    kw,
                    title[:60],
                )
                return True
    except ImportError:
        pass

    # Domain-specific exclusions from synthesis config
    if domain:
        try:
            from services.domain_synthesis_config import get_domain_synthesis_config

            cfg = get_domain_synthesis_config(domain)
            if cfg.is_excluded_topic(text_to_check):
                logger.debug(f"Article excluded (domain '{domain}' topic filter): {title[:60]}...")
                return True
        except ImportError:
            pass

    # Sports keywords — only unambiguous sports terms (no common English words)
    sports_keywords = [
        # Specific sports (unambiguous)
        "football",
        "soccer",
        "basketball",
        "baseball",
        "hockey",
        "tennis",
        "golf",
        "cricket",
        "rugby",
        "volleyball",
        "boxing",
        "mma",
        "ufc",
        "nascar",
        "motorsport",
        "olympic",
        "olympics",
        "paralympic",
        # Leagues and events (unambiguous)
        "nba",
        "nfl",
        "mlb",
        "nhl",
        "fifa",
        "uefa",
        "ncaa",
        "world cup",
        "super bowl",
        "stanley cup",
        "world series",
        "final four",
        "championship game",
        "playoff game",
        "playoff series",
        # Sports-specific roles (unambiguous)
        "quarterback",
        "pitcher",
        "goalkeeper",
        "goalie",
        "referee",
        "umpire",
        "head coach",
        "offensive coordinator",
        "defensive coordinator",
        # Sports-specific phrases (unambiguous)
        "fantasy football",
        "fantasy baseball",
        "fantasy basketball",
        "starting lineup",
        "depth chart",
        "injury report",
        "injury update",
        "power rankings",
        "all-star game",
        "hall of fame induction",
        "draft pick",
        "trade deadline",
        "free agent signing",
        "sports betting",
        "point spread",
    ]

    # Entertainment keywords — only unambiguous entertainment terms
    entertainment_keywords = [
        # Celebrity/gossip (unambiguous)
        "celebrity news",
        "celebrity gossip",
        "red carpet",
        "paparazzi",
        "tabloid gossip",
        "reality tv",
        "reality show",
        "kardashian",
        "jenner",
        "real housewives",
        "love island",
        # Awards shows (unambiguous)
        "oscars ceremony",
        "grammy awards",
        "emmy awards",
        "golden globes ceremony",
        "academy awards",
        "tony awards",
        # Box office / movie industry (unambiguous)
        "box office",
        "opening weekend",
        "film festival",
        "movie premiere",
        "nielsen ratings",
        "tv ratings",
        # Music industry (unambiguous)
        "billboard hot 100",
        "top 40 chart",
        "album release",
        "concert tour",
        "music video",
        "spotify playlist",
        # Showbiz (unambiguous)
        "showbiz",
        "show business",
        "tinseltown",
    ]

    # Pop culture keywords — only unambiguous pop culture terms
    pop_culture_keywords = [
        # Influencer culture (unambiguous)
        "tiktok star",
        "instagram model",
        "youtube star",
        "onlyfans",
        "twitch streamer",
        "viral tiktok",
        # Gaming (unambiguous — tech industry news may appear in AI domain feeds)
        "esports tournament",
        "fortnite",
        "call of duty",
        "speedrun",
        # Comics/anime (unambiguous)
        "comic con",
        "cosplay",
        "anime convention",
        "manga release",
        # Fandom (unambiguous)
        "fan theory",
        "fanfiction",
        "kpop",
        "jpop",
        "boy band",
        # Fashion/beauty (unambiguous — not "style" or "trend" alone)
        "fashion week",
        "red carpet fashion",
        "beauty guru",
        "makeup tutorial",
        # Reality TV (unambiguous)
        "married at first sight",
        # Not "the challenge" alone — matches normal English ("the challenge of reform").
        "vanderpump rules",
        "90 day fiance",
        "love after lockup",
    ]

    # Lifestyle/fluff keywords — only unambiguous non-news terms
    lifestyle_fluff_keywords = [
        # Recipes (unambiguous)
        "recipe",
        "recipes",
        "how to cook",
        "cooking tips",
        "meal prep",
        "meal planning",
        "food blog",
        "cookbook",
        # Home/DIY (unambiguous)
        "home decor",
        "diy project",
        "organizing tips",
        "cleaning tips",
        "gift wrapping",
        "wrapping presents",
        # Lifestyle tips (unambiguous)
        "skincare routine",
        "makeup tutorial",
        "outfit ideas",
        "wardrobe tips",
        "packing tips",
        # Advice columns (unambiguous)
        "dear abby",
        "ask amy",
        "horoscope",
        "zodiac sign",
        # Holiday fluff (unambiguous)
        "holiday recipes",
        "christmas recipes",
        "stocking stuffers",
        "gift guide",
    ]

    # Check for exclusion keywords
    all_exclusion_keywords = (
        sports_keywords + entertainment_keywords + pop_culture_keywords + lifestyle_fluff_keywords
    )

    for keyword in all_exclusion_keywords:
        # Use word boundaries to avoid partial matches
        pattern = r"\b" + re.escape(keyword) + r"\b"
        if re.search(pattern, text_to_check):
            logger.debug(f"Article excluded (matched keyword '{keyword}'): {title[:60]}...")
            return True

    # Pattern matching — only multi-word patterns that are unambiguously non-news
    exclusion_patterns = [
        r"\b\d+\s*-\s*\d+\s*(final|score|points?|goals?)\b",  # "3-2 final" (sports score)
        r"\b(football|basketball|baseball|hockey|soccer|tennis|golf|cricket)\s+(game|match|season|league|team)\b",
        r"\b\w+\s+vs\.?\s+\w+\s+(game|match|final|semifinal|championship)\b",
        r"\b(album|single|ep)\s+release\b",
        r"\bcelebrity\s+(gossip|rumor)\b",
        r"\b(pop|rock|hip hop|rap|country)\s+(music|song|album)\b",
        r"\b(you won\'t believe|one weird trick|doctors hate)\b",
    ]

    for pattern in exclusion_patterns:
        if re.search(pattern, text_to_check):
            logger.debug(f"Article excluded (matched pattern '{pattern}'): {title[:60]}...")
            return True

    return False


def collect_rss_feeds() -> dict:
    """
    Collect articles from all active RSS feeds with deduplication.

    Returns:
        Dict with activity counts and error summaries:
            activity (int): new inserts + same-URL updates in this run
            articles_added, articles_updated, duplicates_rejected, excluded
            filtered_clickbait, filtered_ads, filtered_quality, filtered_impact
            errors (list[str]): per-feed error messages for visibility into failures
    """
    logger.info("Starting RSS feed collection with deduplication (v5.0 domain-aware)...")

    # Initialize deduplication manager if available
    if DEDUPLICATION_AVAILABLE:
        try:
            DeduplicationManager(get_db_config())
            logger.info("Deduplication system initialized successfully")
        except Exception as e:
            logger.warning(f"Failed to initialize deduplication system: {e}")

    conn = get_db_connection()
    if not conn:
        logger.error("Failed to connect to database")
        return 0

    try:
        cur = conn.cursor()

        # Domains: full registry minus RSS_INGEST_EXCLUDE_* unless RSS_INGEST_MIRROR_PIPELINE matches pipeline silos.
        from api.config.settings import (
            get_rss_ingest_excluded_domain_keys,
            rss_ingest_mirror_pipeline_enabled,
        )
        from api.shared.domain_registry import pipeline_url_schema_pairs, url_schema_pairs

        feeds = []
        feeds_by_domain: list[tuple[str, list]] = []
        skip_dk = get_rss_ingest_excluded_domain_keys()
        base_pairs = (
            list(pipeline_url_schema_pairs())
            if rss_ingest_mirror_pipeline_enabled()
            else list(url_schema_pairs())
        )
        if rss_ingest_mirror_pipeline_enabled():
            logger.info(
                "RSS ingest domain list = pipeline_url_schema_pairs() (RSS_INGEST_MIRROR_PIPELINE)"
            )
        domains = [
            (dk, sch)
            for dk, sch in base_pairs
            if str(dk).strip().lower() not in skip_dk
        ]
        if skip_dk:
            logger.info("RSS ingest skipping domain_key(s) per RSS_INGEST_EXCLUDE_DOMAIN_KEYS: %s", sorted(skip_dk))

        for domain_key, schema_name in domains:
            try:
                cur.execute(
                    f"""
                    SELECT id, feed_name, feed_url, %s::text AS domain_key, %s::text AS schema_name
                    FROM {schema_name}.rss_feeds
                    WHERE is_active = true
                    ORDER BY last_fetched_at ASC NULLS FIRST, id ASC
                """,
                    (domain_key, schema_name),
                )
                domain_feeds = list(cur.fetchall() or [])
                feeds_by_domain.append((domain_key, domain_feeds))
                logger.info(f"Found {len(domain_feeds)} active feeds in {domain_key} domain")
            except Exception as e:
                logger.warning(f"Error querying feeds from {schema_name} schema: {e}")
                continue

        feeds_by_domain.sort(key=lambda pair: (_rss_domain_rank(pair[0]), pair[0]))
        feeds = _interleave_feeds_round_robin([lst for _dk, lst in feeds_by_domain])
        logger.info(
            "RSS feed order: round-robin silos (production first: %s); %d feeds",
            ", ".join(_RSS_PRODUCTION_DOMAIN_ORDER),
            len(feeds),
        )

        total_articles_added = 0
        total_articles_updated = 0
        total_duplicates_rejected = 0
        total_excluded = 0
        total_filtered_clickbait = 0
        total_filtered_ads = 0
        total_filtered_quality = 0
        total_filtered_impact = 0

        # OPTIMIZATION: Process feeds in parallel (max 5 concurrent)
        def process_single_feed(feed_data):
            """Process a single RSS feed - designed for parallel execution"""
            import time as _time

            feed_start = _time.time()
            feed_id, feed_name, feed_url, domain_key, schema_name = feed_data
            if not schema_name:
                from api.shared.domain_registry import first_active_domain_key, resolve_domain_schema

                dk = (domain_key or "").strip() or first_active_domain_key()
                schema_name = resolve_domain_schema(dk)

            def _rss_log(status, fetched=0, saved=0, err=None):
                try:
                    from api.shared.logging.activity_logger import log_rss_pull

                    log_rss_pull(
                        feed_id=feed_id,
                        feed_name=feed_name,
                        status=status,
                        articles_fetched=fetched,
                        articles_saved=saved,
                        duration_ms=(_time.time() - feed_start) * 1000,
                        error=err,
                    )
                except Exception:
                    pass

            # Parse feed BEFORE taking a DB connection (HTTP must not hold pool slots)
            try:
                def parse_feed():
                    return fetch_and_parse_rss(feed_url)

                with ThreadPoolExecutor(max_workers=1) as executor:
                    future = executor.submit(parse_feed)
                    try:
                        feed = future.result(timeout=30)
                    except FutureTimeoutError:
                        raise TimeoutError("RSS parsing timeout")
            except TimeoutError:
                logger.error(f"⏱️ Timeout processing feed: {feed_name}")
                feed_conn = get_db_connection()
                if feed_conn:
                    try:
                        feed_cur = feed_conn.cursor()
                        feed_cur.execute(
                            f"""
                            UPDATE {schema_name}.rss_feeds
                            SET last_fetched_at = NOW(),
                                last_error_message = %s,
                                status = 'error'
                            WHERE id = %s
                            """,
                            ("Timeout", feed_id),
                        )
                        feed_conn.commit()
                    except Exception:
                        try:
                            feed_conn.rollback()
                        except Exception:
                            pass
                    finally:
                        feed_conn.close()
                _rss_log("error", err="Timeout")
                return {
                    "articles_added": 0,
                    "articles_updated": 0,
                    "duplicates": 0,
                    "excluded": 0,
                    "error": "Timeout",
                }
            except Exception as e:
                logger.error(f"❌ Error processing feed {feed_name}: {e}")
                feed_conn = get_db_connection()
                if feed_conn:
                    try:
                        feed_cur = feed_conn.cursor()
                        feed_cur.execute(
                            f"""
                            UPDATE {schema_name}.rss_feeds
                            SET last_fetched_at = NOW(),
                                last_error_message = %s,
                                status = 'error'
                            WHERE id = %s
                            """,
                            (str(e)[:500], feed_id),
                        )
                        feed_conn.commit()
                    except Exception:
                        try:
                            feed_conn.rollback()
                        except Exception:
                            pass
                    finally:
                        feed_conn.close()
                _rss_log("error", err=str(e))
                return {
                    "articles_added": 0,
                    "articles_updated": 0,
                    "duplicates": 0,
                    "excluded": 0,
                    "error": str(e),
                }

            # Each thread gets its own database connection (DB work only after parse)
            feed_conn = get_db_connection()
            if not feed_conn:
                logger.error(f"Failed to get DB connection for feed: {feed_name}")
                _rss_log("error", err="No DB connection")
                return {
                    "articles_added": 0,
                    "articles_updated": 0,
                    "duplicates": 0,
                    "excluded": 0,
                    "error": "No DB connection",
                }

            try:
                feed_cur = feed_conn.cursor()
                articles_added = 0
                articles_updated = 0
                duplicates_rejected = 0
                excluded_count = 0
                filtered_clickbait = 0
                filtered_ads = 0
                filtered_quality = 0
                filtered_impact = 0
                new_candidates: list[tuple] = []

                try:
                    _cap = _rss_max_entries_per_feed()
                    inline_budget = _RssInlineBudget()

                    for entry in feed.entries[:_cap]:
                        if not inline_budget.remaining():
                            logger.warning(
                                "⏱️ Feed time budget exhausted for %s — inserting %d candidates collected so far",
                                feed_name,
                                len(new_candidates),
                            )
                            break
                        try:
                            title = (entry.get("title") or "")[:500]
                            url = (entry.get("link") or "")[:500]
                            content = _extract_rss_entry_body(entry)

                            # Filter excluded content (sports/entertainment/pop culture + domain-specific)
                            if is_excluded_content(
                                title, content, feed_name, feed_url, domain=domain_key
                            ):
                                excluded_count += 1
                                continue

                            # Filter clickbait titles (but allow press releases/official filings)
                            if is_clickbait_title(title):
                                filtered_clickbait += 1
                                excluded_count += 1
                                logger.debug(f"Article excluded (clickbait): {title[:60]}...")
                                continue

                            # Filter advertisements (but allow press releases/official filings)
                            if is_advertisement(title, content, url):
                                filtered_ads += 1
                                excluded_count += 1
                                logger.debug(f"Article excluded (advertisement): {title[:60]}...")
                                continue

                            # Calculate scores BEFORE filtering (need scores for threshold check)
                            impact_score = calculate_article_impact_score(title, content)
                            quality_score = calculate_article_quality_score(
                                title, content, feed_name, url
                            )

                            # Filter by minimum quality score
                            if quality_score < 0.3:
                                filtered_quality += 1
                                excluded_count += 1
                                logger.debug(
                                    f"Article excluded (quality score {quality_score:.2f} < 0.3): {title[:60]}..."
                                )
                                continue

                            # Filter by minimum impact score
                            if impact_score < 0.25:
                                filtered_impact += 1
                                excluded_count += 1
                                logger.debug(
                                    f"Article excluded (impact score {impact_score:.2f} < 0.25): {title[:60]}..."
                                )
                                continue

                            ok_ingest, _ingest_reason = rss_item_passes_ingest_gates(
                                title, content, url
                            )
                            if not ok_ingest:
                                excluded_count += 1
                                continue

                            # Parse published date (normalize to UTC-aware)
                            published_date = None
                            if hasattr(entry, "published_parsed") and entry.published_parsed:
                                published_date = _utc_aware(datetime(*entry.published_parsed[:6]))
                            elif hasattr(entry, "updated_parsed") and entry.updated_parsed:
                                published_date = _utc_aware(datetime(*entry.updated_parsed[:6]))
                            else:
                                published_date = datetime.now(timezone.utc)
                            feed_updated_dt = None
                            if hasattr(entry, "updated_parsed") and entry.updated_parsed:
                                feed_updated_dt = _utc_aware(datetime(*entry.updated_parsed[:6]))

                            # Inline full-text fetch (enrich article body from source URL)
                            fetched_content, inline_attempted, inline_ok = (
                                _maybe_inline_fetch_article_body(
                                    content, url, budget=inline_budget
                                )
                            )
                            if inline_budget.gave_up and inline_attempted and not inline_ok:
                                logger.warning(
                                    "Skipping remaining inline fetches for %s after %d consecutive failures",
                                    feed_name,
                                    inline_budget.fail_streak,
                                )

                            # Accumulate candidate for post-loop batch processing
                            created_at_ins = datetime.now(timezone.utc)
                            raw_bias = calculate_domain_bias_score(
                                domain_key, title, fetched_content, feed_name
                            )
                            bias_score = (raw_bias + 1) / 2 if raw_bias is not None else 0.5
                            bias_score = max(0.0, min(1.0, bias_score))
                            quality_score_clamped = max(0.0, min(1.0, quality_score))
                            quality_tier_val = _quality_score_to_tier(quality_score_clamped)
                            # Complete only when full text actually arrived; failed HTTP stays pending.
                            enrichment_status = (
                                "complete" if inline_ok else "pending"
                            )  # complete = RSS inline body-ready (see ARTICLE_RSS_COMPLETE)
                            enrichment_attempts = 1 if inline_attempted else 0
                            new_candidates.append((
                                url, title, fetched_content, published_date, created_at_ins,
                                feed_name, quality_score_clamped, bias_score,
                                enrichment_status, enrichment_attempts, domain_key,
                                feed_updated_dt, quality_tier_val,
                            ))

                        except Exception as e:
                            logger.warning(f"Error processing article from {feed_name}: {e}")
                            _rss_entry_savepoint_rollback(feed_cur, feed_conn)
                    # Successful HTTP+parse of feed: stamp fetch + success (schema: last_fetched_at / last_success)
                    feed_cur.execute(
                        f"""
                        UPDATE {schema_name}.rss_feeds
                        SET last_fetched_at = NOW(),
                            last_success = NOW(),
                            last_error_message = NULL,
                            status = 'active'
                        WHERE id = %s
                    """,
                        (feed_id,),
                    )

                    # ============================================================
                    # Batch insert new candidates (bulk upsert by URL)
                    # ============================================================
                    if new_candidates:
                        articles_added = 0
                        articles_updated = 0
                        duplicates_rejected = 0

                        try:
                            # Extract URLs for dedup check
                            urls = [c[0] for c in new_candidates]

                            # Check which URLs already exist
                            feed_cur.execute(
                                f"SELECT url FROM {schema_name}.articles WHERE url = ANY(%s)",
                                (urls,),
                            )
                            existing_urls = {row[0] for row in feed_cur.fetchall()}

                            # Filter to new URLs only
                            insert_candidates = [c for c in new_candidates if c[0] not in existing_urls]

                            if insert_candidates:
                                duplicates_rejected = len(existing_urls)

                                # Build bulk INSERT with multi-row VALUES clause
                                placeholders_sql = ", ".join(
                                    f"(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
                                    for _ in insert_candidates
                                )

                                all_values = []
                                for c in insert_candidates:
                                    # Unpack candidate tuple:
                                    # (url, title, content, published_date, created_at_ins,
                                    #  feed_name, quality_score_clamped, bias_score,
                                    #  enrichment_status, enrichment_attempts, domain_key,
                                    #  feed_updated_dt)
                                    url, title, body_text, pub_dt, created_ins = c[:5]
                                    _feed_name, qscore, bias = c[5:8]
                                    e_status, e_attempts, _domain_key = c[8:11]
                                    _upd_dt = c[11]

                                    all_values.extend([
                                        title,       # title
                                        url,         # url
                                        body_text,   # content
                                        _rss_summary_from_body(body_text),  # dek until enrichment
                                        pub_dt,      # published_at
                                        created_ins, # created_at
                                        _feed_name,  # source_domain
                                        qscore,      # quality_score
                                        bias,        # bias_score
                                        e_status,    # enrichment_status
                                        e_attempts,  # enrichment_attempts
                                        pub_dt or created_ins,  # event_date
                                        created_ins,            # ingestion_date
                                    ])

                                insert_sql = f"""
                                    INSERT INTO {schema_name}.articles
                                    (title, url, content, summary, published_at, created_at, source_domain,
                                     quality_score, bias_score, enrichment_status, enrichment_attempts,
                                     event_date, ingestion_date)
                                    VALUES {placeholders_sql}
                                """
                                feed_cur.execute(insert_sql, all_values)

                                # Commit both the RSS feed metadata UPDATE and article INSERT atomically
                                feed_conn.commit()

                                articles_added = len(insert_candidates)
                            else:
                                duplicates_rejected = len(existing_urls)

                        except Exception as e:
                            logger.error(f"Batch insert error for feed {feed_name}: {e}")
                            feed_conn.rollback()
                            # Return error to prevent fallthrough to success path (the rollback
                            # above clears the rss_feeds UPDATE too, so we let the outer handler
                            # re-set status='error' on its own commit)
                            return {
                                "articles_added": 0,
                                "articles_updated": 0,
                                "duplicates": 0,
                                "excluded": excluded_count,
                                "filtered_clickbait": filtered_clickbait,
                                "filtered_ads": filtered_ads,
                                "filtered_quality": filtered_quality,
                                "filtered_impact": filtered_impact,
                                "error": str(e),
                            }
                    else:
                        articles_added = 0
                        articles_updated = 0
                        duplicates_rejected = 0

                    # Log detailed stats for this feed
                    filter_summary = []
                    if excluded_count > 0:
                        filter_summary.append(f"excluded: {excluded_count}")
                    if filtered_clickbait > 0:
                        filter_summary.append(f"clickbait: {filtered_clickbait}")
                    if filtered_ads > 0:
                        filter_summary.append(f"ads: {filtered_ads}")
                    if filtered_quality > 0:
                        filter_summary.append(f"low-quality: {filtered_quality}")
                    if filtered_impact > 0:
                        filter_summary.append(f"low-impact: {filtered_impact}")
                    if duplicates_rejected > 0:
                        filter_summary.append(f"duplicates: {duplicates_rejected}")

                    filter_str = f" ({', '.join(filter_summary)})" if filter_summary else ""
                    logger.info(f"✅ {feed_name}: Added {articles_added} articles{filter_str}")
                    entries_count = min(_rss_max_entries_per_feed(), len(feed.entries)) if feed.entries else 0
                    _rss_log("success", fetched=entries_count, saved=articles_added)

                    # Note: Topic clustering will be handled by periodic background tasks
                    # Articles are now in database and will be picked up by scheduled clustering
                    if articles_added > 0:
                        logger.debug(
                            f"📊 {articles_added} new articles added - will be processed by topic clustering scheduler"
                        )

                    return {
                        "articles_added": articles_added,
                        "articles_updated": articles_updated,
                        "duplicates": duplicates_rejected,
                        "excluded": excluded_count,
                        "filtered_clickbait": filtered_clickbait,
                        "filtered_ads": filtered_ads,
                        "filtered_quality": filtered_quality,
                        "filtered_impact": filtered_impact,
                        "error": None,
                    }

                except TimeoutError:
                    logger.error(f"⏱️ Timeout processing feed: {feed_name}")
                    try:
                        feed_conn.rollback()
                        feed_cur.execute(
                            f"""
                            UPDATE {schema_name}.rss_feeds
                            SET last_fetched_at = NOW(),
                                last_error_message = %s,
                                status = 'error'
                            WHERE id = %s
                            """,
                            ("Timeout", feed_id),
                        )
                        feed_conn.commit()
                    except Exception:
                        try:
                            feed_conn.rollback()
                        except Exception:
                            pass
                    _rss_log("error", err="Timeout")
                    return {
                        "articles_added": 0,
                        "articles_updated": 0,
                        "duplicates": 0,
                        "excluded": 0,
                        "error": "Timeout",
                    }
                except Exception as e:
                    logger.error(f"❌ Error processing feed {feed_name}: {e}")
                    try:
                        feed_conn.rollback()
                        feed_cur.execute(
                            f"""
                            UPDATE {schema_name}.rss_feeds
                            SET last_fetched_at = NOW(),
                                last_error_message = %s,
                                status = 'error'
                            WHERE id = %s
                            """,
                            (str(e)[:500], feed_id),
                        )
                        feed_conn.commit()
                    except Exception:
                        try:
                            feed_conn.rollback()
                        except Exception:
                            pass
                    _rss_log("error", err=str(e))
                    return {
                        "articles_added": 0,
                        "articles_updated": 0,
                        "duplicates": 0,
                        "excluded": 0,
                        "error": str(e),
                    }
                finally:
                    feed_cur.close()

            finally:
                if feed_conn:
                    feed_conn.close()

        # Release the feed-list connection before parallel work (H2: was held ~15+ min)
        try:
            cur.close()
        except Exception:
            pass
        try:
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
        conn.close()
        conn = None

        # Process feeds sequentially — one at a time to keep DB connections and memory low.
        # Spreads work out steadily instead of spiking the connection pool.
        # Cycle deadline: a hung/paywalled feed must not eat the next 10-minute slot.
        logger.info(f"📡 Processing {len(feeds)} feeds sequentially (one-at-a-time)...")
        results = []
        cycle_deadline = time.monotonic() + _rss_cycle_deadline_sec()
        deferred = 0
        for i, feed in enumerate(feeds):
            if time.monotonic() >= cycle_deadline:
                deferred = len(feeds) - i
                logger.warning(
                    "RSS cycle deadline reached after %d/%d feeds; %d deferred "
                    "(those keep older last_fetched_at and run first next cycle)",
                    i,
                    len(feeds),
                    deferred,
                )
                break
            try:
                results.append(process_single_feed(feed))
            except Exception as feed_err:
                fname = feed[1] if len(feed) > 1 else feed
                logger.error("❌ Uncaught error processing feed %s: %s", fname, feed_err)
                results.append(
                    {
                        "articles_added": 0,
                        "articles_updated": 0,
                        "duplicates": 0,
                        "excluded": 0,
                        "error": str(feed_err),
                    }
                )

        # Aggregate results from sequential processing + collect errors
        errors_seen: list[str] = []
        for result in results:
            total_articles_added += result.get("articles_added", 0)
            total_articles_updated += result.get("articles_updated", 0)
            total_duplicates_rejected += result.get("duplicates", 0)
            total_excluded += result.get("excluded", 0)
            total_filtered_clickbait += result.get("filtered_clickbait", 0)
            total_filtered_ads += result.get("filtered_ads", 0)
            total_filtered_quality += result.get("filtered_quality", 0)
            total_filtered_impact += result.get("filtered_impact", 0)
            if result.get("error"):
                errors_seen.append(result["error"])

        # Note: No need to commit here - each feed connection commits its own transaction

        # Log final results with detailed breakdown
        logger.info("📊 RSS collection completed:")
        logger.info(f"  ✅ Articles added: {total_articles_added}")
        if total_articles_updated > 0:
            logger.info(f"  🔄 Articles updated (same URL, new content): {total_articles_updated}")
        if total_duplicates_rejected > 0:
            logger.info(f"  🔄 Duplicates rejected: {total_duplicates_rejected}")
        if total_excluded > 0:
            logger.info(f"  🚫 Total articles filtered: {total_excluded}")
            if total_filtered_clickbait > 0:
                logger.info(f"     - Clickbait: {total_filtered_clickbait}")
            if total_filtered_ads > 0:
                logger.info(f"     - Advertisements: {total_filtered_ads}")
            if total_filtered_quality > 0:
                logger.info(f"     - Low quality score (<0.3): {total_filtered_quality}")
            if total_filtered_impact > 0:
                logger.info(f"     - Low impact score (<0.25): {total_filtered_impact}")
            # Content exclusion (sports/entertainment) is the remainder
            content_excluded = (
                total_excluded
                - total_filtered_clickbait
                - total_filtered_ads
                - total_filtered_quality
                - total_filtered_impact
            )
            if content_excluded > 0:
                logger.info(f"     - Content exclusion (sports/entertainment): {content_excluded}")

        activity = total_articles_added + total_articles_updated
        return {
            "activity": activity,
            "articles_added": total_articles_added,
            "articles_updated": total_articles_updated,
            "duplicates_rejected": total_duplicates_rejected,
            "excluded": total_excluded,
            "filtered_clickbait": total_filtered_clickbait,
            "filtered_ads": total_filtered_ads,
            "filtered_quality": total_filtered_quality,
            "filtered_impact": total_filtered_impact,
            "errors": errors_seen,
        }

    except Exception as e:
        logger.error(f"Error during RSS collection: {e}")
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        return {"activity": 0, "articles_added": 0, "errors": [str(e)], "errors_seen": []}
    finally:
        if conn:
            conn.close()


def collect_rss_feed(feed_url: str, feed_name: str = "Unknown") -> int:
    """
    Collect articles from a specific RSS feed
    Args:
        feed_url: URL of the RSS feed
        feed_name: Name of the feed for logging
    Returns:
        Number of articles added
    """
    logger.info(f"Collecting from single feed: {feed_name}")

    conn = get_db_connection()
    if not conn:
        return 0

    try:
        cur = conn.cursor()

        # Parse RSS feed with thread-based timeout (works in background threads)
        def parse_feed():
            return fetch_and_parse_rss(feed_url)

        # Use ThreadPoolExecutor for timeout (works in any thread)
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(parse_feed)
            try:
                feed = future.result(timeout=30)  # 30 second timeout
            except FutureTimeoutError:
                raise TimeoutError("RSS parsing timeout")

        articles_added = 0
        duplicates_rejected = 0

        # Resolve schema from registry (all domain rss_feeds tables), not only built-in three.
        from api.shared.domain_registry import (
            rss_feed_lookup_param_count,
            rss_feed_lookup_union_sql,
            schema_to_primary_domain_key,
        )

        schema_name = ""
        domain_key_single = ""
        _sql = rss_feed_lookup_union_sql()
        _n = rss_feed_lookup_param_count()
        cur.execute(_sql, (feed_url,) * _n)
        r = cur.fetchone()
        if not r:
            logger.error(
                "collect_rss_feed: feed_url not found in any domain rss_feeds (register feed first): %s",
                feed_url[:120],
            )
            return 0
        schema_name = r[0]
        try:
            domain_key_single = schema_to_primary_domain_key(schema_name)
        except KeyError:
            domain_key_single = (schema_name or "").replace("_", "-")

        # Accumulate candidates for batch processing
        new_candidates: list[tuple] = []  # (url, title, content, published_date, created_at_ins, feed_name, quality_score_clamped, bias_score, enrichment_status, enrichment_attempts, domain_key, feed_updated_dt)
        single_inline_budget = _RssInlineBudget()

        for entry in feed.entries[: _rss_max_entries_per_feed()]:
            if not single_inline_budget.remaining():
                logger.warning(
                    "⏱️ Feed time budget exhausted for %s — inserting %d candidates collected so far",
                    feed_name,
                    len(new_candidates),
                )
                break
            try:
                title = (entry.get("title") or "")[:500]
                url = (entry.get("link") or "")[:500]
                content = _extract_rss_entry_body(entry)

                if is_excluded_content(
                    title, content, feed_name, feed_url, domain=domain_key_single
                ):
                    logger.debug(f"Skipping excluded article: {title[:60]}...")
                    continue

                # Filter clickbait titles (but allow press releases/official filings)
                if is_clickbait_title(title):
                    logger.debug(f"Skipping clickbait article: {title[:60]}...")
                    continue

                # Filter advertisements (but allow press releases/official filings)
                if is_advertisement(title, content, url):
                    logger.debug(f"Skipping advertisement: {title[:60]}...")
                    continue

                impact_score = calculate_article_impact_score(title, content)
                quality_score = calculate_article_quality_score(title, content, feed_name, url)

                # Filter by minimum quality score
                if quality_score < 0.3:
                    logger.debug(
                        f"Skipping article (quality score {quality_score:.2f} < 0.3): {title[:60]}..."
                    )
                    continue

                # Filter by minimum impact score
                if impact_score < 0.25:
                    logger.debug(
                        f"Skipping article (impact score {impact_score:.2f} < 0.25): {title[:60]}..."
                    )
                    continue

                ok_ingest, _ingest_reason = rss_item_passes_ingest_gates(title, content, url)
                if not ok_ingest:
                    continue

                published_date = None
                if hasattr(entry, "published_parsed") and entry.published_parsed:
                    published_date = _utc_aware(datetime(*entry.published_parsed[:6]))
                elif hasattr(entry, "updated_parsed") and entry.updated_parsed:
                    published_date = _utc_aware(datetime(*entry.updated_parsed[:6]))
                else:
                    published_date = datetime.now(timezone.utc)

                # URL domain key from registry (used for bias + enrichment tracking)
                try:
                    domain_key = schema_to_primary_domain_key(schema_name)
                except KeyError:
                    domain_key = (schema_name or "").replace("_", "-")

                quality_score_clamped = max(0.0, min(1.0, quality_score))
                created_at_ins = datetime.now(timezone.utc)

                # Inline full-text fetch (enrich article body from source URL)
                fetched_content, inline_attempted, inline_ok = _maybe_inline_fetch_article_body(
                    content, url, budget=single_inline_budget
                )

                # Compute bias and enrichment tracking (uses inline-fetched content if available)
                raw_bias = calculate_domain_bias_score(domain_key, title, fetched_content, feed_name)
                bias_score = (raw_bias + 1) / 2 if raw_bias is not None else 0.5
                bias_score = max(0.0, min(1.0, bias_score))
                enrichment_status = "complete" if inline_ok else "pending"
                enrichment_attempts = 1 if inline_attempted else 0

                new_candidates.append((
                    url, title, fetched_content, published_date, created_at_ins, feed_name,
                    quality_score_clamped, bias_score, enrichment_status, enrichment_attempts,
                    domain_key, None,  # feed_updated_dt = None for single-feed path
                ))

            except Exception as e:
                logger.warning(f"Error processing article: {e}")
                _rss_entry_savepoint_rollback(cur, conn)
                continue

        # ============================================================
        # Batch insert new candidates (bulk upsert by URL)
        # ============================================================
        if new_candidates:
            articles_added = 0
            duplicates_rejected = 0

            try:
                # Extract URLs for dedup check
                urls = [c[0] for c in new_candidates]

                # Check which URLs already exist
                cur.execute(
                    f"SELECT url FROM {schema_name}.articles WHERE url = ANY(%s)",
                    (urls,),
                )
                existing_urls = {row[0] for row in cur.fetchall()}

                # Filter to new URLs only
                insert_candidates = [c for c in new_candidates if c[0] not in existing_urls]

                if insert_candidates:
                    duplicates_rejected = len(existing_urls)

                    # Build bulk INSERT with multi-row VALUES clause
                    placeholders_sql = ", ".join(
                        f"(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
                        for _ in insert_candidates
                    )

                    all_values = []
                    for c in insert_candidates:
                        # Unpack candidate tuple:
                        # (url, title, content, published_date, created_at_ins,
                        #  feed_name, quality_score_clamped, bias_score,
                        #  enrichment_status, enrichment_attempts, domain_key,
                        #  feed_updated_dt)
                        url, title, body_text, pub_dt, created_ins = c[:5]
                        _feed_name, qscore, bias = c[5:8]
                        e_status, e_attempts, _domain_key = c[8:11]

                        all_values.extend([
                            title,       # title
                            url,         # url
                            body_text,   # content
                            _rss_summary_from_body(body_text),
                            pub_dt,      # published_at
                            created_ins, # created_at
                            _feed_name,  # source_domain
                            qscore,      # quality_score
                            bias,        # bias_score
                            e_status,    # enrichment_status
                            e_attempts,  # enrichment_attempts
                            pub_dt or created_ins,  # event_date
                            created_ins,            # ingestion_date
                            'rss_heuristic',        # quality_version
                            quality_tier_val,       # quality_tier
                        ])

                    insert_sql = f"""
                        INSERT INTO {schema_name}.articles
                        (title, url, content, summary, published_at, created_at, source_domain,
                         quality_score, bias_score, enrichment_status, enrichment_attempts,
                         event_date, ingestion_date)
                        VALUES {placeholders_sql}
                    """
                    cur.execute(insert_sql, all_values)
                    articles_added = len(insert_candidates)
                else:
                    duplicates_rejected = len(existing_urls)

            except Exception as e:
                logger.error(f"Batch insert error for feed {feed_name}: {e}")
                conn.rollback()
                return 0
        else:
            articles_added = 0
            duplicates_rejected = 0

        conn.commit()
        
        if articles_added > 0:
            logger.info(
                f"Added {articles_added} new articles from {feed_name} (rejected {duplicates_rejected} duplicates)"
            )
        else:
            logger.info(f"No new articles from {feed_name} (rejected {duplicates_rejected} duplicates)")
        
        return articles_added

    except TimeoutError:
        logger.error(f"Timeout processing feed: {feed_name}")
        return 0
    except Exception as e:
        logger.error(f"Error processing feed {feed_name}: {e}")
        conn.rollback()
        return 0
    finally:
        if conn:
            conn.close()


if __name__ == "__main__":
    # Test RSS collection
    print("Testing RSS collection...")
    result = collect_rss_feeds()
    # collect_rss_feeds now returns a dict — extract activity count for display
    count = result.get("activity", 0) if isinstance(result, dict) else result
    print(f"Collection completed. RSS activity (new + updated): {count}")
