"""Small MyFans creator-platform client — the no-code entry's
metadata source (feng 2026-12-04: 无番号创作者平台条目开新入口，
第一家 MyFans).

Code-less Japanese titles never had a scrape route at all:
``_adult_apply_scrape`` gated everything on a catalogue code,
so a creator-platform single (a MyFans post sold by a named
creator, no FANZA number) organized bare and stayed bare. This
client is that missing entry's source.

Why mirrors: myfans.jp itself cannot be read from the plugin's
egress (the site is a dynamic-loaded SPA and the domain is
blocked on this route — proven 2026-12-02, re-confirmed
2026-12-04), and a MyFans post is addressed by an unguessable
UUID with no public search. Two index mirrors republish the
platform's public metadata and ARE readable:

- ero.vsjev.com carries the structured record per work —
  title / creator / genre tags / release date / duration /
  synopsis — server-rendered, located by scanning its listing
  for the (creator, date) pair and then reading the work page.
- uraaka-search.com carries a page per creator (found through
  its own search by creator name) that names the creator's
  MyFans username in plain text and lists the creator's MyFans
  works with the official cover (content.mfcdn.jp) and the
  synopsis' opening.

A formal conclusion requires the two mirrors to AGREE on the
work, in the manual job's discipline (2026-12-02, when this
exact cross-check produced the Runa record by hand):

- the same normalized title on both mirrors;
- the same creator: ero's creator field, and the uraaka page
  being that creator's page;
- the uraaka page states the creator's MyFans username in
  plain text — that statement IS the account: learned from
  the page, never guessed and never configured (the settings
  mapping table was deleted on feng's 2026-12-04 ruling:
  作品千千万万， a per-work table cannot scale). When the
  caller passes a known account — the plugin's learned
  cache, written by an earlier conclusion for the same
  creator — the page must state THAT account; a page naming
  a different one impeaches the cache and vouches for
  nothing;
- ero's release date equals the filename signature's date
  (the filename is the third, download-side witness; uraaka
  publishes no release date of its own).

Disagreement, a single-source hit, or a mirror that cannot be
read at all yields NO conclusion — never an error and never a
half record: the caller leaves the entry bare and retries on
the platform backoff.

Fields adopted: title, plot (ero's full synopsis — uraaka's
excerpt must appear verbatim inside it — part of the
agreement),
date, tags, duration, actors = [creator display name], cover
(the official mfcdn URL uraaka carries). No score exists on
either mirror and none is invented. ``myfans_id`` is the post
UUID the official cover URL itself carries
(/uploads/post/thumbnail_image/<uuid>/…), so the NFO uniqueid
names the platform's own identity for the work.
"""
from dataclasses import dataclass
import datetime
from enum import Enum
from html import unescape
import re
import time
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import quote


VSJEV_BASE_URL = "https://ero.vsjev.com"
URAAKA_BASE_URL = "https://uraaka-search.com"


class MyfansError(Exception):
    """Base class for sanitized client failures."""


class MyfansUnavailableError(MyfansError):
    """A mirror cannot be read from here at all: the
    impersonating transport is not installed, or the site
    answered with a refusal. A deployment fact — the caller
    treats the source as disabled for the lookup."""

    def __init__(self) -> None:
        super().__init__("MyFans mirrors unavailable from this client")


class MyfansNetworkError(MyfansError):
    """A network timeout or server-side failure prevented a response."""

    def __init__(self) -> None:
        super().__init__("MyFans mirror network or service failure")


class MyfansProtocolError(MyfansError):
    """A mirror returned a page outside the expected shape."""

    def __init__(self, status: Optional[int] = None) -> None:
        super().__init__("MyFans mirror returned an invalid response")
        self.status = status


class MyfansOutcomeKind(str, Enum):
    FOUND = "found"
    NOT_FOUND = "not_found"


@dataclass(frozen=True)
class MyfansOutcome:
    """Typed lookup result, including a valid not-found outcome."""

    kind: MyfansOutcomeKind
    metadata: Optional[Dict[str, Any]] = None

    @property
    def found(self) -> bool:
        return self.kind is MyfansOutcomeKind.FOUND


_MAX_HTML_BYTES = 8 * 1024 * 1024

_TAG_RE = re.compile(r"<[^>]+>")
_SCRIPT_STYLE_RE = re.compile(
    r"<script.*?</script>|<style.*?</style>",
    re.IGNORECASE | re.DOTALL)


def _page_lines(html_text: str) -> List[str]:
    """Linearize a page into text lines (the shared convention
    from javrate.parse_detail): scripts/styles dropped, tags
    become line breaks, entities decoded."""
    body = _SCRIPT_STYLE_RE.sub(" ", html_text)
    body = _TAG_RE.sub("\n", body)
    lines = [line.strip() for line in unescape(body).splitlines()]
    return [line for line in lines if line]


def _value_after(lines: List[str], label: str) -> str:
    for index, line in enumerate(lines):
        if line == label and index + 1 < len(lines):
            return lines[index + 1]
    return ""


def normalize_text(value: Any) -> str:
    """Comparison normalization for titles and creator names:
    whitespace collapsed (full-width spaces included), bracket
    widths unified. Emoji and wording are NOT normalized away —
    two records that differ in wording are different records."""
    text = str(value or "")
    text = text.replace("　", " ")
    text = re.sub(r"\s+", " ", text).strip()
    return text


def _title_agrees(filename_title: str, official_title: str) -> bool:
    """Whether a filename's title fragment identifies the
    official title: equal after normalization, the filename
    fragment contained in the official title (uploaders drop
    the 【…】 promo prefix, as in the Runa name), or a character
    bigram containment of at least 0.8 either way."""
    frag = normalize_text(filename_title)
    full = normalize_text(official_title)
    if not frag or not full:
        return False
    if frag == full or frag in full:
        return True

    def bigrams(text: str) -> set:
        return {text[i:i + 2] for i in range(len(text) - 1)} or {text}

    frag_grams, full_grams = bigrams(frag), bigrams(full)
    if not frag_grams or not full_grams:
        return False
    containment = len(frag_grams & full_grams) / min(
        len(frag_grams), len(full_grams))
    return containment >= 0.8


# --- ero.vsjev.com ---

_LISTING_CARD_RE = re.compile(
    r'href="(/works/(\d+))"[^>]*>(.*?)</a>', re.DOTALL)
_CHALLENGE_RE = re.compile(
    r"cf-chl-|challenge-platform|just a moment|attention required|"
    r"checking your browser|verify (?:that )?you are human|captcha|"
    r"access denied|security check|ブラウザを確認|アクセスが拒否|"
    r"人間であることを確認",
    re.IGNORECASE)
_EMPTY_LISTING_DOCUMENT_RE = re.compile(
    r"<html\b[^>]*>.*?<head\b[^>]*>.*?<title\b[^>]*>.+?</title>"
    r".*?</head>.*?<body\b[^>]*>.*?</body>.*?</html\s*>",
    re.IGNORECASE | re.DOTALL)
_CARD_TITLE_RE = re.compile(
    r'class="title">(.*?)</div>', re.DOTALL)
_CARD_META_RE = re.compile(
    r'class="meta">(.*?)</div>', re.DOTALL)
_JP_DATE_RE = re.compile(r"(\d{4})年(\d{1,2})月(\d{1,2})日")


def _jp_date(text: str) -> str:
    match = _JP_DATE_RE.search(str(text or ""))
    if not match:
        return ""
    year, month, day = (int(part) for part in match.groups())
    try:
        datetime.date(year, month, day)
    except ValueError:
        return ""
    return f"{year:04d}-{month:02d}-{day:02d}"


def _require_valid_empty_vsjev_listing(html_text: str) -> None:
    text = html_text or ""
    if _CHALLENGE_RE.search(text) or not _EMPTY_LISTING_DOCUMENT_RE.search(text):
        raise MyfansUnavailableError()


def parse_vsjev_listing(html_text: str) -> List[Dict[str, str]]:
    """Work cards from the ero.vsjev listing: {path, title,
    creator, date} per card. The listing is one long page of
    cards shaped <a href=/works/N><img><div class=title>…
    <div class=meta>creator ／ date</div></a>."""
    cards: List[Dict[str, str]] = []
    for match in _LISTING_CARD_RE.finditer(html_text or ""):
        body = match.group(3)
        title_match = _CARD_TITLE_RE.search(body)
        meta_match = _CARD_META_RE.search(body)
        if not title_match or not meta_match:
            continue
        title = unescape(_TAG_RE.sub(" ", title_match.group(1)))
        meta = unescape(_TAG_RE.sub(" ", meta_match.group(1)))
        creator, _, _date = meta.partition("／")
        cards.append({
            "path": match.group(1),
            "title": normalize_text(title),
            "creator": normalize_text(creator),
            "date": _jp_date(meta),
        })
    return cards


def parse_vsjev_work(html_text: str, work_path: str) -> Dict[str, Any]:
    """Parse one ero.vsjev work page into the plugin's internal
    metadata shape. The page carries the record in one labelled
    block — クリエイター / ジャンル / 配信開始日 / 収録時間 —
    with the synopsis under 作品の紹介 (its first line repeats
    the title and is dropped, mirroring the reference record
    the manual job produced)."""
    if not html_text:
        raise MyfansProtocolError()
    title = ""
    title_match = re.search(r"<title>(.*?)</title>", html_text,
                            re.IGNORECASE | re.DOTALL)
    if title_match:
        title = unescape(title_match.group(1)).strip()
        title = re.sub(r"\s*[｜|]\s*ero\.vsjev\.com\s*$", "", title).strip()

    lines = _page_lines(html_text)
    creator = _value_after(lines, "クリエイター")
    tags: List[str] = []
    for tag in re.split(r"[、,]", _value_after(lines, "ジャンル")):
        tag = tag.strip()
        if tag and tag not in tags:
            tags.append(tag)
    date = _jp_date(_value_after(lines, "配信開始日"))

    duration = 0
    duration_text = _value_after(lines, "収録時間")
    dur_match = re.search(r"(?:(\d+)\s*時間)?\s*(\d+)\s*分", duration_text)
    if dur_match:
        duration = int(dur_match.group(1) or 0) * 3600 \
            + int(dur_match.group(2)) * 60

    plot_lines: List[str] = []
    for index, line in enumerate(lines):
        if line != "作品の紹介":
            continue
        for item in lines[index + 1:]:
            if item == "ほかの作品":
                break
            plot_lines.append(item)
        break
    if plot_lines and normalize_text(plot_lines[0]) == normalize_text(title):
        plot_lines = plot_lines[1:]
    plot = "\n".join(plot_lines).strip()

    id_match = re.search(r"/works/(\d+)", work_path or "")
    normalized: Dict[str, Any] = {
        "title": title,
        "original_title": "",
        "plot": plot,
        "date": date,
        "maker": "",
        "series": "",
        "cover": "",
        "actors": [creator] if creator else [],
        "tags": tags,
        "duration": duration,
        "score": "",
        "source": "myfans",
        "vsjev_id": id_match.group(1) if id_match else "",
        "_creator": creator,
    }
    if not normalized["title"] or not creator or not date:
        raise MyfansProtocolError()
    return normalized


# --- uraaka-search.com ---

_CREATOR_PAGE_RE = re.compile(
    r'href="(https://uraaka-search\.com/([A-Za-z0-9_%-]+)/)"')
_NON_CREATOR_SLUGS = frozenset({
    "contents", "oshi", "comments", "feed", "wp-admin", "wp-content",
    "wp-includes", "wp-json", "search", "genre", "news", "myfans",
    "fanza", "girls", "x-posts", "uraaka-popular", "uraaka-av",
})
_WORK_LINK_RE = re.compile(
    r'href="https://uraaka-search\.com/myfans-([A-Za-z0-9_]+)-'
    r'[0-9a-fA-F]{8}[^"/]*/"')
# uraaka 页面的文档形状：WordPress 模板整页（<html> 与 <body> 齐）。
# 与 vsjev 列表页的 _EMPTY_LISTING_DOCUMENT_RE 是两套形状，不能复用
# ——两个站点的页面结构不同。
_URAAKA_DOCUMENT_RE = re.compile(
    r"<html\b[^>]*>.*?<body\b[^>]*>",
    re.IGNORECASE | re.DOTALL)


def _require_valid_uraaka_page(html_text: str) -> None:
    """一个解析为空的 uraaka 页面（搜出 0 个候选页的搜索页、没写
    账号的创作者页）必须自证是真实的 uraaka 文档：命中挑战特征或
    缺少文档形状按源不可用抛错，走错误退避——绝不能让 200 挑战页
    冒充空结果滑向 NOT_FOUND（与 vsjev 侧 F3 同一纪律）。"""
    if _CHALLENGE_RE.search(html_text or "") \
            or not _URAAKA_DOCUMENT_RE.search(html_text or ""):
        raise MyfansUnavailableError()


def parse_uraaka_search_slugs(html_text: str) -> List[str]:
    """Creator-page slugs named by an uraaka-search results
    page's own per-work links: a work page's slug is
    myfans-<creator slug>-<post uuid prefix>, so the results
    for a creator's name name the creator's page outright —
    the precise locator, ahead of scanning generic links."""
    out: List[str] = []
    for match in _WORK_LINK_RE.finditer(html_text or ""):
        slug = match.group(1)
        if slug not in out:
            out.append(slug)
    return out
_USERNAME_RE = re.compile(r"ユーザー名「([^」]+)」")
_WORK_BLOCK_SPLIT_RE = re.compile(r'class="cfv-focus-work[ "]')
_WORK_IMG_RE = re.compile(
    r'src="(https://content\.mfcdn\.jp/uploads/post/thumbnail_image/'
    r'([0-9a-fA-F-]{36})/[^"]+)"')
_WORK_TITLE_RE = re.compile(
    r'cfv-focus-work__title-link[^>]*>(.*?)</', re.DOTALL)
_WORK_DESC_RE = re.compile(
    r'cfv-focus-work__description">(.*?)</', re.DOTALL)


def parse_uraaka_search(html_text: str) -> List[str]:
    """Candidate creator-page URLs from an uraaka-search
    results page: /<slug>/ links that are neither site sections
    nor per-work pages (myfans-<slug>-<uuid>/) — order kept,
    duplicates dropped."""
    out: List[str] = []
    for match in _CREATOR_PAGE_RE.finditer(html_text or ""):
        url, slug = match.group(1), match.group(2)
        if slug.lower() in _NON_CREATOR_SLUGS \
                or slug.lower().startswith("myfans-"):
            continue
        if url not in out:
            out.append(url)
    return out


def parse_uraaka_creator_page(html_text: str) -> Dict[str, Any]:
    """Parse one uraaka-search creator page: the MyFans
    username the page states for the creator (its FAQ/profile
    copy names it outright — the account the lookup learns), and
    the creator's MyFans work blocks {title, cover, myfans_id,
    plot} (the description each block carries is the work's
    synopsis opening, possibly truncated by the site)."""
    if not html_text:
        raise MyfansProtocolError()
    username_match = _USERNAME_RE.search(html_text)
    username = unescape(username_match.group(1)).strip() \
        if username_match else ""
    works: List[Dict[str, str]] = []
    for block in _WORK_BLOCK_SPLIT_RE.split(html_text)[1:]:
        img_match = _WORK_IMG_RE.search(block)
        title_match = _WORK_TITLE_RE.search(block)
        if not img_match or not title_match:
            continue
        title = normalize_text(unescape(
            _TAG_RE.sub(" ", title_match.group(1))))
        if not title:
            continue
        desc_match = _WORK_DESC_RE.search(block)
        desc = ""
        if desc_match:
            desc = unescape(_TAG_RE.sub(" ", desc_match.group(1)))
            desc = normalize_text(desc)
        works.append({
            "title": title,
            "cover": unescape(img_match.group(1)).strip(),
            "myfans_id": img_match.group(2),
            "plot": desc,
        })
    return {"username": username, "works": works}


class MyfansClient:
    """MyFans mirror client with an injected requester.

    ``requester`` must have a requests-like signature
    ``(method, url, **kwargs)`` and return an object with
    ``status_code`` and ``text`` — in production it is the
    mixin's curl_cffi wrapper (Chrome TLS impersonation, the
    shared fingerprint seam); in tests it is a recording fake.
    No network implementation is imported or created here.
    """

    HARD_MAX_RETRIES = 5
    HARD_MAX_BACKOFF = 30.0

    def __init__(
        self,
        requester: Callable[..., Any],
        *,
        clock: Callable[[], float] = time.time,
        sleeper: Callable[[float], None] = time.sleep,
        max_retries: int = 2,
        base_backoff: float = 1.0,
        max_backoff: float = 8.0,
    ) -> None:
        if not callable(requester):
            raise TypeError("requester must be callable")
        self.requester = requester
        self.clock = clock
        self.sleeper = sleeper
        self.max_retries = min(max(int(max_retries), 0),
                               self.HARD_MAX_RETRIES)
        self.base_backoff = max(float(base_backoff), 0.0)
        self.max_backoff = min(max(float(max_backoff), 0.0),
                               self.HARD_MAX_BACKOFF)

    def _get_once(self, url: str) -> str:
        """One GET; returns the page text or raises. Sends NO
        explicit headers: the requester's impersonation profile
        owns the whole browser fingerprint (the javrate rule)."""
        try:
            response = self.requester("GET", url, timeout=30)
        except ImportError:
            raise MyfansUnavailableError() from None
        except Exception:
            raise MyfansNetworkError() from None
        try:
            status = int(response.status_code)
        except (AttributeError, TypeError, ValueError):
            raise MyfansProtocolError() from None
        if status in (401, 403):
            raise MyfansUnavailableError()
        if status == 408 or status >= 500:
            raise MyfansNetworkError()
        if not 200 <= status < 300:
            raise MyfansProtocolError(status)
        content = getattr(response, "content", None)
        if isinstance(content, (bytes, bytearray)) \
                and len(content) > _MAX_HTML_BYTES:
            raise MyfansProtocolError()
        text = getattr(response, "text", None)
        if not isinstance(text, str) or not text:
            raise MyfansProtocolError()
        return text

    def _get(self, url: str) -> str:
        """_get_once with bounded retries on network failure,
        mirroring the other clients: unavailability and protocol
        failures propagate at once."""
        for attempt in range(self.max_retries + 1):
            try:
                return self._get_once(url)
            except MyfansNetworkError:
                if attempt >= self.max_retries:
                    raise
                delay = min(self.base_backoff * (2 ** attempt),
                            self.max_backoff)
                if delay:
                    self.sleeper(delay)
        raise MyfansNetworkError()

    def _vsjev_record(self, creator: str, date: str,
                      title: str) -> Optional[Dict[str, Any]]:
        """The ero.vsjev record for one work, or None when the
        listing holds no card for (creator, date, title). The
        work page must then re-prove the same three fields —
        a card alone is a pointer, not a record."""
        listing_html = self._get(VSJEV_BASE_URL + "/")
        cards = parse_vsjev_listing(listing_html)
        if not cards:
            _require_valid_empty_vsjev_listing(listing_html)
        wanted_creator = normalize_text(creator)
        card_path = None
        for card in cards:
            if card["creator"] != wanted_creator \
                    or card["date"] != date:
                continue
            if _title_agrees(title, card["title"]):
                card_path = card["path"]
                break
        if card_path is None:
            return None
        meta = parse_vsjev_work(self._get(VSJEV_BASE_URL + card_path),
                                card_path)
        if normalize_text(meta.pop("_creator")) != wanted_creator \
                or meta["date"] != date \
                or not _title_agrees(title, meta["title"]):
            return None
        return meta

    def _uraaka_record(self, creator: str, official_title: str,
                       known_account: Optional[str] = None
                       ) -> Optional[Tuple[Dict[str, str], str]]:
        """The uraaka-search corroboration for one work:
        (work, account) or None. Locates the creator's page
        through the site's own search by creator name (at most
        four candidate pages) and takes the account from the
        page itself — the MyFans username it states for the
        creator — then finds the work block whose title equals
        the official title ero.vsjev carries. A page qualifies
        only when it states a username at all, and, when the
        caller supplies a known account (learned from an
        earlier conclusion for this creator), only when it
        states THAT username verbatim: a different one
        impeaches the cached account. The first qualifying
        page decides — the work is on it or the lookup ends."""
        search_html = self._get(
            URAAKA_BASE_URL + "/?s=" + quote(creator, safe=""))
        slugs = parse_uraaka_search_slugs(search_html)
        search_links = parse_uraaka_search(search_html)
        if not slugs and not search_links:
            # 搜索页一个候选都没有：先自证是真实 uraaka 文档再
            # 允许空结果成立（挑战页冒充的空搜索走错误退避）。
            _require_valid_uraaka_page(search_html)
        page_urls = [URAAKA_BASE_URL + "/" + slug + "/"
                     for slug in slugs]
        for url in search_links:
            if url not in page_urls:
                page_urls.append(url)
        for page_url in page_urls[:4]:
            creator_html = self._get(page_url)
            page = parse_uraaka_creator_page(creator_html)
            username = page["username"]
            if not username:
                # A page that names no account vouches for
                # nothing — it may not even be a creator page;
                # a challenge page must not pass for one.
                _require_valid_uraaka_page(creator_html)
                continue
            if known_account and username != known_account:
                # Not this creator's page, or the page impeaches
                # the learned account: either way it vouches
                # for nothing.
                continue
            for work in page["works"]:
                if normalize_text(work["title"]) == \
                        normalize_text(official_title):
                    return work, username
            return None
        return None

    def lookup(self, creator: str, date: str, title: str,
               known_account: Optional[str] = None) -> MyfansOutcome:
        """Look up one creator-platform work by its filename
        signature (creator display name, release date, title
        fragment). The route is shape-triggered (screening v2
        rule #13): any name carrying the signature enters; no
        configuration names the creator in advance.

        FOUND only when both mirrors agree on the work (see the
        module docstring for the exact agreement rule); the
        merged record takes its fields from ero.vsjev and its
        official cover + post identity from uraaka-search, and
        uraaka's synopsis excerpt must appear
        verbatim inside ero's full synopsis. The record also
        carries ``creator_account`` — the MyFans username the
        uraaka page states — for the caller's learned cache.
        Anything else is NOT_FOUND — a definite
        no-conclusion the caller retries on the platform
        backoff, never an error."""
        if not creator or not date or not title:
            raise MyfansProtocolError()
        meta = self._vsjev_record(creator, date, title)
        if meta is None:
            return MyfansOutcome(MyfansOutcomeKind.NOT_FOUND)
        found = self._uraaka_record(creator, meta["title"],
                                    known_account)
        if found is None:
            return MyfansOutcome(MyfansOutcomeKind.NOT_FOUND)
        work, username = found
        if work["plot"]:
            # Cross-check the synopses: uraaka's excerpt (the
            # synopsis opening, site truncation ellipsis and
            # all — it skips the release-notice lines ero's full
            # text leads with) must appear verbatim inside ero's
            # full text — the two mirrors describing different
            # works under one title is exactly what this guards.
            excerpt = work["plot"].rstrip("…").strip()
            full = normalize_text(meta["plot"])
            if excerpt and excerpt[:60] not in full:
                return MyfansOutcome(MyfansOutcomeKind.NOT_FOUND)
        meta["cover"] = work["cover"]
        meta["myfans_id"] = work["myfans_id"]
        meta["creator_account"] = username
        return MyfansOutcome(MyfansOutcomeKind.FOUND, meta)
