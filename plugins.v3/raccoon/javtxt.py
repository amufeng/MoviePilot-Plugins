# -*- coding: utf-8 -*-
"""javtxt Chinese title/plot source, in-plugin (v0.9.85).

Ported from the javdb-api service's javtxt implementation (same
author, same measured selectors): search javtxt by exact catalogue
number, parse the detail page for the Chinese title, the Chinese
and Japanese plots, actors and studio. Until v0.9.84 this source
existed only behind the self-hosted service, so the direct-login
route had no Chinese data at all; the port makes the two routes
equal — a plugin user needs nothing but a JavDB account.

All I/O goes through the injected ``fetch`` callable
(``fetch(url) -> (status, body_text)``, raising on transport
errors), so tests drive it with fixtures and the plugin wires in
its proxied requester. Lookup results keep the service payload
shape: ``status`` is "ok" (fields filled), "miss" (the source was
read and does not index the number) or "error" (the source itself
failed) — a failure must never be mistaken for a genuine miss.
"""
import html as _html
import re
import threading
import time
from urllib.parse import urlencode

JAVTXT_HOSTS = ("https://javtxt.com", "https://javtxt.net", "https://javtxt.org")
JAVTXT_INTERVAL = 2.0  # seconds between upstream requests, per host politeness

_COMMENT = re.compile(r"<!--.*?-->", re.S)
_TAG = re.compile(r"<[^>]+>")
_DIV_EDGE = re.compile(r"<div\b[^>]*>|</div>", re.I)
_JAVTXT_CARD = re.compile(r'<a[^>]*class="[^"]*\bwork\b[^"]*"[^>]*href="/v/(\d+)"[^>]*>(.*?)</a>',
                          re.S | re.I)
_JAVTXT_WORK_ID = re.compile(r'<h4 class="work-id"[^>]*>(.*?)</h4>', re.S | re.I)
_JAVTXT_H1_JP = re.compile(r'<h1[^>]*class="[^"]*\btext-jp\b[^"]*"[^>]*>(.*?)</h1>', re.S | re.I)
_JAVTXT_H2_ZH = re.compile(r'<h2[^>]*class="[^"]*\btext-zh\b[^"]*"[^>]*>(.*?)</h2>', re.S | re.I)
_JAVTXT_P_JP = re.compile(r'<p[^>]*class="[^"]*\btext-jp\b[^"]*"[^>]*>(.*?)</p>', re.S | re.I)
_JAVTXT_ACTRESS = re.compile(
    r'<a[^>]*class="[^"]*\bactress\b[^"]*"[^>]*href="/actress/(\d+)"[^>]*>(.*?)</a>', re.S | re.I)
_JAVTXT_DL_ACTRESS = re.compile(r'<dl[^>]*class="[^"]*\bdl-actress\b[^"]*"[^>]*>(.*?)</dl>', re.S | re.I)
_JAVTXT_BREADCRUMB = re.compile(r'<nav[^>]*class="[^"]*\bbreadcrumb\b[^"]*"[^>]*>(.*?)</nav>', re.S | re.I)
_JAVTXT_STUDIO = re.compile(r'<li[^>]*>\s*<a[^>]*href="/studio/\d+"[^>]*>(.*?)</a>', re.S | re.I)
_BLOCK_MARKERS = ("just a moment", "attention required", "are you a robot",
                  "verify you are human", "cf-challenge", "g-recaptcha")

_lock = threading.Lock()
_last_fetch_at = [0.0]


def _clean_text(value):
    text = _TAG.sub(" ", str(value or ""))
    text = _html.unescape(text)
    text = text.replace("\u200b", "").replace("\ufeff", "").replace("\u200c", "")
    return re.sub(r"\s+", " ", text).strip()


def _first(match):
    return match.group(1) if match else ""


def _div_block(text, opener):
    start = text.find(opener)
    if start < 0:
        return ""
    depth = 0
    pos = start
    while True:
        edge = _DIV_EDGE.search(text, pos)
        if not edge:
            return text[start:]
        if edge.group(0).lower().startswith("</"):
            depth -= 1
            if depth <= 0:
                return text[start:edge.end()]
        else:
            depth += 1
        pos = edge.end()


def _class_block(text, class_name):
    return _div_block(text, f'<div class="{class_name}">')


def _norm_key(number):
    return re.sub(r"[^0-9A-Za-z]", "", str(number or "")).upper()


def _javtxt_variants(code):
    text = str(code or "").strip()
    compact = re.sub(r"[^0-9A-Za-z]", "", text)
    # The trailing number is the compact form's digit SUFFIX only
    # (review P1-5): collecting every digit in the code folded
    # digits belonging to the prefix into the tail — FC2-PPV-1234567
    # became FC2PPV-21234567 and 259LUXU-1234 became
    # 259LUXU-2591234, a guaranteed-empty extra search each time.
    tail = re.search(r"(\d+)$", compact)
    digits = tail.group(1) if tail else ""
    prefix = re.sub(r"\d+$", "", compact)
    out = []
    for item in (text, compact, f"{prefix}-{digits}" if prefix and digits else ""):
        if item and item not in out:
            out.append(item)
    return out


def _is_block_page(status, body):
    if status in (403, 429, 503):
        return True
    head = (body or "")[:4000].lower()
    return any(marker in head for marker in _BLOCK_MARKERS)


def _parse_javtxt_search(body):
    clean = _COMMENT.sub("", body or "")
    cards = []
    for match in _JAVTXT_CARD.finditer(clean):
        card = match.group(2)
        cards.append({
            "id": match.group(1),
            "url": f"/v/{match.group(1)}",
            "number": _clean_text(_first(_JAVTXT_WORK_ID.search(card))),
        })
    return cards


def _parse_javtxt_detail(body):
    clean = _COMMENT.sub("", body or "")
    intro = _class_block(clean, "intro")
    info = _class_block(clean, "info")
    scope = intro or info or clean
    plot_jp = _clean_text(_first(_JAVTXT_P_JP.search(scope)))
    zh_block = _class_block(scope, "text-zh") or ""
    zh_parts = [_clean_text(p) for p in re.findall(r"<p[^>]*>(.*?)</p>", zh_block, re.S | re.I)]
    plot_zh = "\n".join(p for p in zh_parts if p)
    actors = []
    dl = _JAVTXT_DL_ACTRESS.search(scope)
    if dl:
        for match in _JAVTXT_ACTRESS.finditer(dl.group(1)):
            name = _clean_text(_TAG.sub(" ", match.group(2)))
            if name:
                actors.append(name)
    crumb = _first(_JAVTXT_BREADCRUMB.search(clean))
    studio = _clean_text(_first(_JAVTXT_STUDIO.search(crumb))) if crumb else ""
    return {
        "title_jp": _clean_text(_first(_JAVTXT_H1_JP.search(clean))),
        "title_zh": _clean_text(_first(_JAVTXT_H2_ZH.search(clean))),
        "plot_jp": plot_jp,
        "plot_zh": plot_zh,
        "zh_is_machine": "机翻" in zh_block,
        "actors": actors,
        "studio": studio,
    }


def _spaced_fetch(fetch, url, sleeper, clock):
    """One fetch under the shared politeness interval (review
    P1-5). The slot is RESERVED under the lock — read the last
    stamp, claim the earliest free start, stamp it — while the
    sleep and the HTTP request run outside the lock, so parallel
    lookups no longer queue behind each other's network I/O (the
    old shape held the lock across every mirror request). The
    completion stamp never moves backwards, keeping the interval
    measured from the previous fetch's end, as before."""
    with _lock:
        now = clock()
        start = max(now, _last_fetch_at[0] + JAVTXT_INTERVAL)
        _last_fetch_at[0] = start
        wait = start - now
    if wait > 0:
        sleeper(wait)
    try:
        return fetch(url)
    finally:
        with _lock:
            finished = clock()
            if finished > _last_fetch_at[0]:
                _last_fetch_at[0] = finished


def javtxt_lookup(code, fetch, sleeper=time.sleep, clock=time.monotonic):
    """Search javtxt by exact number and parse the detail page.

    Returns the service-shaped payload dict with status ok/miss/
    error. Requests stay spaced by the politeness interval via
    _spaced_fetch's slot reservation: javtxt rate-limits
    aggressively, and a scrape pass may ask for several numbers
    in a row.
    """
    result = {"found": False, "status": "error", "code": code,
              "title_zh": "", "title_jp": "", "plot_zh": "", "plot_jp": "",
              "zh_is_machine": False, "actors": [], "studio": "",
              "error": ""}
    target = _norm_key(code)
    if not target:
        result["error"] = "code required"
        return result
    clean_seen = False
    detail_failed = False
    last_error = ""

    def spaced_fetch(url):
        return _spaced_fetch(fetch, url, sleeper, clock)

    for host in JAVTXT_HOSTS:
        hit = None
        for variant in _javtxt_variants(code):
            try:
                status, body = spaced_fetch(
                    f"{host}/search?{urlencode({'type': 'id', 'q': variant})}")
            except Exception as exc:
                last_error = f"search fetch failed: {exc}"[:200]
                continue
            if _is_block_page(status, body):
                last_error = f"blocked page (HTTP {status})"
                break  # this host is blocked; try the next mirror
            if status != 200:
                last_error = f"search HTTP {status}"
                continue
            clean_seen = True
            for card in _parse_javtxt_search(body):
                if _norm_key(card["number"]) == target:
                    hit = card
                    break
            if hit:
                break
        if not hit:
            if clean_seen:
                break  # clean pages were read and no variant hit: a
                       # genuine miss. The mirrors carry the same
                       # index, so don't crawl them for nothing.
            continue
        try:
            status, body = spaced_fetch(f"{host}{hit['url']}")
        except Exception as exc:
            last_error = f"detail fetch failed: {exc}"[:200]
            detail_failed = True
            continue
        if _is_block_page(status, body) or status != 200:
            last_error = f"detail blocked/HTTP {status}"
            detail_failed = True
            continue
        result.update(_parse_javtxt_detail(body))
        result.update({"found": True, "status": "ok", "error": ""})
        return result
    # Deliberate deviation from the service original, which
    # ends on "miss" whenever any search page was clean: a
    # number that WAS indexed but whose detail page could not
    # be read is a source failure, not a genuine miss — the
    # caller's retry scheduling depends on the distinction.
    if detail_failed or not clean_seen:
        result["status"] = "error"
        result["error"] = last_error
    else:
        result["status"] = "miss"
    return result
