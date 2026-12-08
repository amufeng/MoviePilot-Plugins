"""Small Pornhub / FapHouse HTML clients — the western line's
source-site tier (feng approved 2026-12-04, after RT10 proved
the route by hand: hidden/rt10-western-site-completion.md).

Western routing is now three definite tiers: ThePornDB (the
category's primary source) -> the title's OWN source site ->
the filename fallback. This tier runs only for a western title
TPDB definitely missed, and only when the release name carries
a site hint (the " - Pornhub.com" watermark suffix, or the
canonical release name's leading site token: FapHouse.…). A
conclusion here requires BOTH proofs RT10 used by hand:

- the detail page's title equals the release's cleaned title
  (both sides through the same normalization: case folded,
  punctuation and separators collapsed — the site's own casing
  and the filename's casing differ by convention, not by
  identity), and
- the page's stated duration cross-checks against the local
  file's probed duration within DURATION_TOLERANCE_SECONDS.

Anything less — no candidate, a title that merely resembles,
a duration that is off — is a definite NOT_FOUND and the
filename fallback proceeds: a wrong hit would write a
stranger's metadata, a miss only loses a bonus.

Deliberate omissions, measured in RT10:
- The plot stays EMPTY. Both sites' description fields are
  template boilerplate ("Watch … on Pornhub.com, the best
  hardcore porn site…"), not a synopsis; writing boilerplate
  as a plot would be fabrication. The tier's real yield is
  the official cover, the date, the performers and the
  categories/tags.
- No actor avatars: the sites' performer photos are not in
  the JavDB pool's provenance, and cross-site name matching
  for avatar borrowing is guesswork (RT10 declined it too).

Transport mirrors javrate.py: the injected requester must
present a complete browser fingerprint (the mixin wires the
same curl_cffi Chrome-impersonation requester as Javrate, so
this module sends no explicit headers of its own). Every
failure raises a Site* error; the mixin treats ALL of them as
"tier unavailable" and lets the filename fallback proceed —
unlike a JavDB/TPDB error, a source-site failure never makes
a title unresolved, because TPDB already gave the definite
answer this tier merely garnishes.
"""
from dataclasses import dataclass
import datetime
from enum import Enum
from html import unescape
import json
import re
import time
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import quote


PORNHUB_BASE_URL = "https://www.pornhub.com"
FAPHOUSE_BASE_URL = "https://faphouse.com"

# Duration cross-check bound, in seconds. The pages state whole
# seconds (Pornhub flashvars 1368 against the file's 1368.5;
# FapHouse's JSON 1077 against 1076.4 — RT10's two proofs), so
# rounding alone accounts for at most a second, and container /
# muxing slack for a little more. Five seconds absorbs both
# while staying far below the gap between different cuts of a
# scene (which differ by whole minutes), so a same-title
# different-cut upload cannot pass on this bound.
DURATION_TOLERANCE_SECONDS = 5.0

# Detail pages fetched per lookup at most: the exact-title hit
# in RT10 was the search page's top relevant result both times;
# five candidates is generous headroom, and every fetch past
# the hit is wasted traffic on a site that owes us nothing.
_MAX_CANDIDATES = 5


class SiteError(Exception):
    """Base class for sanitized source-site client failures."""


class SiteUnavailableError(SiteError):
    """The site cannot be read from here at all: the
    impersonating transport is not installed, or the site
    answered with its bot challenge / a refusal. A deployment
    fact — the tier counts as disabled for the lookup."""

    def __init__(self) -> None:
        super().__init__("source site unavailable from this client")


class SiteNetworkError(SiteError):
    """A network timeout or server-side failure prevented a response."""

    def __init__(self) -> None:
        super().__init__("source site network or service failure")


class SiteProtocolError(SiteError):
    """The site returned a page outside the expected shape.
    ``status`` carries the HTTP status when the failure IS an
    origin response, so the lookup loop can read a candidate's
    404 as that candidate being gone and move to the next."""

    def __init__(self, status: Optional[int] = None) -> None:
        super().__init__("source site returned an invalid response")
        self.status = status


class SiteOutcomeKind(str, Enum):
    FOUND = "found"
    NOT_FOUND = "not_found"


@dataclass(frozen=True)
class SiteOutcome:
    """Typed lookup result, including a valid not-found outcome."""

    kind: SiteOutcomeKind
    metadata: Optional[Dict[str, Any]] = None

    @property
    def found(self) -> bool:
        return self.kind is SiteOutcomeKind.FOUND


_MAX_HTML_BYTES = 4 * 1024 * 1024

# Cloudflare challenge markers, shared with javrate.py: a 200
# carrying one of these is not catalogue content.
_CHALLENGE_MARKERS = ("正在进行安全验证", "正在進行安全驗證",
                      "请验证您是真人", "請驗證您是真人",
                      "Just a moment", "cf-chl-")

_NON_TITLE_CHARS_RE = re.compile(r"[^0-9a-zà-ɏа-я]+", re.IGNORECASE)


def normalize_title(value: Any) -> str:
    """Comparison key for video titles: case folded, every run
    of non-word characters (dots, commas, brackets, extra
    spaces — the filename-vs-page punctuation gap) collapsed to
    one space. Two titles are the same title when their keys
    are equal; nothing weaker (no substring, no fuzzy score)
    ever counts as a match in this tier."""
    text = unescape(str(value or "")).casefold()
    return " ".join(_NON_TITLE_CHARS_RE.sub(" ", text).split())


def titles_match(page_title: Any, wanted_title: Any) -> bool:
    wanted = normalize_title(wanted_title)
    return bool(wanted) and normalize_title(page_title) == wanted


def duration_matches(page_seconds: Any, local_seconds: Any) -> bool:
    """The duration cross-check: both sides must be real,
    positive numbers within DURATION_TOLERANCE_SECONDS. A
    missing duration on either side is NO proof — the lookup
    cannot conclude (see the module docstring)."""
    try:
        page = float(page_seconds or 0)
        local = float(local_seconds or 0)
    except (TypeError, ValueError):
        return False
    if page <= 0 or local <= 0:
        return False
    return abs(page - local) <= DURATION_TOLERANCE_SECONDS


def _og(html_text: str, prop: str) -> str:
    match = re.search(
        r'property="%s"\s+content="([^"]*)"' % re.escape(prop),
        html_text or "")
    return unescape(match.group(1)).strip() if match else ""


def _iso_date(value: Any) -> str:
    """A YYYY-MM-DD date out of an ISO timestamp, else ""."""
    text = str(value or "")[:10]
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        return ""
    try:
        datetime.date(int(text[:4]), int(text[5:7]), int(text[8:10]))
    except ValueError:
        return ""
    return text


def _iso8601_duration_seconds(value: Any) -> int:
    """Seconds out of an ISO-8601 duration (PT00H22M48S), else 0."""
    match = re.fullmatch(
        r"P(?:\d+D)?T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?",
        str(value or "").strip())
    if not match:
        return 0
    hours, minutes, seconds = match.groups()
    return int(int(hours or 0) * 3600 + int(minutes or 0) * 60
               + float(seconds or 0))


class _SiteClient:
    """Shared transport + lookup skeleton for the two site
    clients; subclasses supply the search/detail shapes.

    ``requester`` must have a requests-like signature
    ``(method, url, **kwargs)`` and return an object with
    ``status_code`` and ``text`` — in production it is the
    mixin's curl_cffi wrapper (Chrome TLS impersonation,
    shared with Javrate); in tests it is a recording fake. No
    network implementation is imported or created here.
    """

    BASE_URL = ""
    SITE = ""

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

    def _get_once(self, path: str) -> str:
        """One GET; returns the page text or raises. Sends NO
        explicit headers: the requester's impersonation profile
        owns the whole browser fingerprint (the javrate.py
        discipline — a partial custom header set breaks the
        profile's consistency and the bot check refuses it)."""
        try:
            response = self.requester(
                "GET", self.BASE_URL + path, timeout=30)
        except ImportError:
            raise SiteUnavailableError() from None
        except Exception:
            raise SiteNetworkError() from None
        try:
            status = int(response.status_code)
        except (AttributeError, TypeError, ValueError):
            raise SiteProtocolError() from None
        if status in (401, 403):
            raise SiteUnavailableError()
        if status == 408 or status >= 500:
            raise SiteNetworkError()
        if not 200 <= status < 300:
            raise SiteProtocolError(status)
        content = getattr(response, "content", None)
        if isinstance(content, (bytes, bytearray)) \
                and len(content) > _MAX_HTML_BYTES:
            raise SiteProtocolError()
        text = getattr(response, "text", None)
        if not isinstance(text, str) or not text:
            raise SiteProtocolError()
        if any(marker in text for marker in _CHALLENGE_MARKERS):
            raise SiteUnavailableError()
        return text

    def _get(self, path: str) -> str:
        """_get_once with bounded retries on network failure;
        unavailability and protocol failures propagate at once
        (mirrors the other clients)."""
        for attempt in range(self.max_retries + 1):
            try:
                return self._get_once(path)
            except SiteNetworkError:
                if attempt >= self.max_retries:
                    raise
                delay = min(self.base_backoff * (2 ** attempt),
                            self.max_backoff)
                if delay:
                    self.sleeper(delay)
        raise SiteNetworkError()

    # -- subclass hooks --
    def _search_path(self, title: str) -> str:
        raise NotImplementedError

    def _search_candidates(self, html_text: str) \
            -> List[Tuple[Optional[str], str]]:
        """(page title when the results carry one, detail path)
        pairs in result order, deduplicated by path."""
        raise NotImplementedError

    def _parse_detail(self, html_text: str, path: str) \
            -> Dict[str, Any]:
        raise NotImplementedError

    def lookup(self, title: str, local_duration: Any) -> SiteOutcome:
        """Look up one video by its cleaned release title.

        The search runs on the title itself; a candidate earns
        a conclusion only when its DETAIL page proves both the
        exact title and the duration cross-check (a search
        snippet's title is a claim, the detail page is the
        record). Candidates whose search-result title already
        disproves the match are skipped without a fetch. An
        answered search with no candidate passing both proofs
        is a definite miss.
        """
        if not isinstance(title, str) or not title.strip():
            raise SiteProtocolError()
        if not _positive_number(local_duration):
            # Without a local duration there is nothing to
            # cross-check against: no conclusion is possible,
            # and the search traffic would be spent for nothing.
            return SiteOutcome(SiteOutcomeKind.NOT_FOUND)
        title = title.strip()
        search_html = self._get(self._search_path(title))
        for cand_title, path in \
                self._search_candidates(search_html)[:_MAX_CANDIDATES]:
            if cand_title is not None \
                    and not titles_match(cand_title, title):
                continue
            try:
                detail_html = self._get(path)
            except SiteProtocolError as exc:
                if exc.status == 404:
                    continue  # a dead result link, not the video
                raise
            meta = self._parse_detail(detail_html, path)
            if titles_match(meta.get("title"), title) \
                    and duration_matches(meta.get("duration"),
                                         local_duration):
                return SiteOutcome(SiteOutcomeKind.FOUND, meta)
        return SiteOutcome(SiteOutcomeKind.NOT_FOUND)


def _positive_number(value: Any) -> bool:
    try:
        return float(value or 0) > 0
    except (TypeError, ValueError):
        return False


class PornhubClient(_SiteClient):
    """Pornhub: search at /video/search?search=<title>, videos
    at /view_video.php?viewkey=<id>. The detail page carries
    the record in its JSON-LD block (name / uploadDate /
    duration / creator), the og:image cover, a flashvars
    duration, and the analytics ``categories_in_video`` list.
    Shapes verified against live pages 2026-12-04 (fixtures in
    tests/fixtures/sites)."""

    BASE_URL = PORNHUB_BASE_URL
    SITE = "pornhub"

    def _search_path(self, title: str) -> str:
        return "/video/search?search=" + quote(title, safe="")

    def _search_candidates(self, html_text: str):
        results: List[Tuple[Optional[str], str]] = []
        seen = set()
        anchor_re = re.compile(
            r'<a[^>]*href="/view_video\.php\?viewkey=([A-Za-z0-9]+)"'
            r'[^>]*title="([^"]*)"'
            r'|<a[^>]*title="([^"]*)"[^>]*'
            r'href="/view_video\.php\?viewkey=([A-Za-z0-9]+)"',
            re.IGNORECASE)
        for match in anchor_re.finditer(html_text or ""):
            key = match.group(1) or match.group(4)
            title = match.group(2) or match.group(3) or ""
            if not key or key in seen:
                continue
            seen.add(key)
            results.append(
                (unescape(title).strip(),
                 "/view_video.php?viewkey=" + key))
        return results

    def _parse_detail(self, html_text: str, path: str) -> Dict[str, Any]:
        if not html_text:
            raise SiteProtocolError()
        ld = {}
        ld_match = re.search(
            r'<script type="application/ld\+json">(.*?)</script>',
            html_text, re.DOTALL)
        if ld_match:
            try:
                parsed = json.loads(ld_match.group(1))
            except ValueError:
                parsed = None
            if isinstance(parsed, dict):
                ld = parsed
        title = _og(html_text, "og:title") \
            or str(ld.get("name") or "").strip()
        cover = _og(html_text, "og:image") \
            or str(ld.get("thumbnailUrl") or "").strip()
        duration = 0
        dur_match = re.search(r'"video_duration"\s*:\s*(\d+)',
                              html_text)
        if dur_match:
            duration = int(dur_match.group(1))
        if not duration:
            duration = _iso8601_duration_seconds(ld.get("duration"))
        date = _iso_date(ld.get("uploadDate"))
        if not date:
            date_match = re.search(r'"uploadDate"\s*:\s*"([^"]+)"',
                                   html_text)
            date = _iso_date(date_match.group(1)) if date_match else ""
        actors: List[str] = []
        for key in ("creator", "author"):
            node = ld.get(key)
            if isinstance(node, dict):
                name = str(node.get("name") or "").strip()
                if name and name not in actors:
                    actors.append(name)
        tags: List[str] = []
        cat_match = re.search(r"categories_in_video'\s*:\s*'([^']*)'",
                              html_text)
        if cat_match:
            for tag in cat_match.group(1).split(","):
                tag = tag.strip()
                if tag and tag not in tags:
                    tags.append(tag)
                if len(tags) >= 16:
                    break
        key_match = re.search(r"viewkey=([A-Za-z0-9]+)", path or "")
        normalized: Dict[str, Any] = {
            "title": title,
            "original_title": "",
            # The site's description is template boilerplate,
            # never a plot (see the module docstring).
            "plot": "",
            "date": date,
            # Pornhub names no studio for model uploads — the
            # JSON-LD creator IS the performer, already carried
            # under actors; the maker stays empty rather than
            # borrowing the platform's own name as a studio.
            "maker": "",
            "series": "",
            "cover": cover,
            "actors": actors,
            "tags": tags,
            "duration": duration,
            "score": "",
            "source": "pornhub",
            "site_id": key_match.group(1) if key_match else "",
        }
        if not normalized["title"]:
            raise SiteProtocolError()
        return normalized


class FapHouseClient(_SiteClient):
    """FapHouse: search at /search/videos?q=<title>, videos at
    /videos/<slug>-<id>. The detail page embeds a ``"video"``
    JSON object (studioName / pornstarNames / duration /
    publishedAt), the og:image cover, and the feature tags in
    the <title> suffix ("… by <Studio>: Tag, Tag Porn |
    Faphouse"). Shapes verified against live pages 2026-12-04
    (fixtures in tests/fixtures/sites)."""

    BASE_URL = FAPHOUSE_BASE_URL
    SITE = "faphouse"

    def _search_path(self, title: str) -> str:
        return "/search/videos?q=" + quote(title, safe="")

    def _search_candidates(self, html_text: str):
        results: List[Tuple[Optional[str], str]] = []
        seen = set()
        # Result cards link the video page (with a tracking
        # fragment); bare section links (/videos/vr) carry no
        # trailing video id and never match this shape.
        anchor_re = re.compile(
            r'href="(/videos/[a-z0-9\-]*-[A-Za-z0-9]{5,})(?:#[^"]*)?"',
            re.IGNORECASE)
        for match in anchor_re.finditer(html_text or ""):
            path = match.group(1)
            if path in seen:
                continue
            seen.add(path)
            results.append((None, path))
        return results

    @staticmethod
    def _video_json_window(html_text: str) -> str:
        """The slice of the page around the embedded "video"
        object, where this record's own fields live (the page
        carries many other JSON blobs — recommendations among
        them — whose lookalike fields must not be read)."""
        start = html_text.find('"video":{')
        if start < 0:
            return ""
        return html_text[start:start + 8000]

    def _parse_detail(self, html_text: str, path: str) -> Dict[str, Any]:
        if not html_text:
            raise SiteProtocolError()
        title = _og(html_text, "og:title")
        cover = _og(html_text, "og:image")
        window = self._video_json_window(html_text)

        def _field(pattern, source):
            match = re.search(pattern, source)
            return match.group(1) if match else ""

        studio = unescape(_field(r'"studioName"\s*:\s*"([^"]*)"',
                                 window)).strip()
        duration = 0
        dur_text = _field(r'"duration"\s*:\s*(\d+)', window)
        if dur_text:
            duration = int(dur_text)
        date = _iso_date(_field(r'"publishedAt"\s*:\s*"([^"]*)"',
                                window))
        actors: List[str] = []
        names_match = re.search(r'"pornstarNames"\s*:\s*\[([^\]]*)\]',
                                window)
        if names_match:
            for raw in re.findall(r'"([^"]*)"', names_match.group(1)):
                name = unescape(raw).strip()
                # The list leads with the studio's own name (the
                # uploader channel); that entry is the maker,
                # already carried, not a performer.
                if name and name.casefold() != studio.casefold() \
                        and name not in actors:
                    actors.append(name)
        tags: List[str] = []
        title_match = re.search(r"<title>(.*?)</title>", html_text,
                                re.IGNORECASE | re.DOTALL)
        if title_match:
            head = unescape(title_match.group(1)).strip()
            head = re.sub(r"\s*\|\s*Faphouse\s*$", "", head)
            tag_match = re.search(r":\s*([^:]+?)\s+Porn\s*$", head)
            if tag_match and " by " in head:
                for tag in tag_match.group(1).split(","):
                    tag = tag.strip()
                    if tag and tag not in tags:
                        tags.append(tag)
                    if len(tags) >= 16:
                        break
        id_match = re.search(r"-([A-Za-z0-9]{5,})$", (path or "")
                             .split("#")[0].rstrip("/"))
        normalized: Dict[str, Any] = {
            "title": title,
            "original_title": "",
            # Template boilerplate, never a plot (module docstring).
            "plot": "",
            "date": date,
            "maker": studio,
            "series": "",
            "cover": cover,
            "actors": actors,
            "tags": tags,
            "duration": duration,
            "score": "",
            "source": "faphouse",
            "site_id": id_match.group(1) if id_match else "",
        }
        if not normalized["title"]:
            raise SiteProtocolError()
        return normalized


SITE_CLIENTS = {"pornhub": PornhubClient, "faphouse": FapHouseClient}
