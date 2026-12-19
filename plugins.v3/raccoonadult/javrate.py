"""Small Javrate (javrate.com) HTML client — the domestic
category's ONLY external metadata source (feng 2026-12-03:
routing is by category, not a global waterfall).

Domestic codes (the tiered maker-prefix base in adult.py)
go DIRECTLY here: JavDB
essentially never indexes them and every pointless query spends
the rotation accounts' rate/ban budget, and ThePornDB's domestic
coverage is a verified near-zero (MD-0293 miss). A definite
Javrate miss falls back to the filename record + frame poster;
a Javrate error is unresolved, exactly like the other sources.

The site is a login-free, server-rendered catalogue behind
Cloudflare: plain HTTP clients get the Turnstile challenge
page, so the injected requester must present a real browser's
COMPLETE fingerprint — TLS, HTTP/2 and headers as one
consistent whole (the mixin wires curl_cffi with Chrome
impersonation and declares it in requirements.txt; the client
therefore sends no explicit headers of its own, see
_get_once). When that
dependency is missing, or the site refuses this client's
fingerprint, the lookup reports the source UNAVAILABLE — a
deployment fact, not evidence about any title — and the caller
treats Javrate as disabled for that lookup, mirroring the
rejected-TPDB-token discipline: neither the organize gate nor
the filename fallback may stall behind it.

Deliberate omissions, mirroring the TPDB precedents:
- The site's rating is NOT adopted (``score`` stays empty):
  its values cluster suspiciously uniformly (4.4–4.6 across the
  catalogue), the signature of an import-time placeholder.
- The cover IS the poster for a Javrate hit (feng 2026-12-03
  17:14, superseding the same morning's frame-first hybrid):
  the largest variant the site serves measures 700×394
  (MD-0293, measured 2026-12-03), and the cover hunt
  (hidden/domestic-cover-hunt.md) proved no larger official
  copy exists anywhere — the ~720px-wide master IS the
  official artwork, so the JAV cover pipeline's 1200px jacket
  bar simply does not apply to this line. The apply step
  places the cover as-is (poster and fanart are the same
  image); only a missing or failed cover falls back to the
  domestic frame-extraction poster. The parsed cover/still
  URLs also ride along under ``stills`` for the record.
"""
from dataclasses import dataclass
import datetime
from enum import Enum
from html import unescape
import re
import time
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import quote


JAVRATE_BASE_URL = "https://www.javrate.com"


class JavrateError(Exception):
    """Base class for sanitized client failures."""


class JavrateUnavailableError(JavrateError):
    """The source cannot be read from here at all: the
    impersonating transport is not installed, or the site
    answered with its bot challenge / a refusal. A deployment
    fact — the caller treats Javrate as disabled for the
    lookup instead of stalling the domestic line behind it."""

    def __init__(self) -> None:
        super().__init__("Javrate unavailable from this client")


class JavrateNetworkError(JavrateError):
    """A network timeout or server-side failure prevented a response."""

    def __init__(self) -> None:
        super().__init__("Javrate network or service failure")


class JavrateProtocolError(JavrateError):
    """The site returned a page outside the expected shape.
    ``status`` carries the HTTP status when the failure IS an
    origin response, so the caller can read a detail-page 404
    as the record being gone (mirrors CoverFetchError)."""

    def __init__(self, status: Optional[int] = None) -> None:
        super().__init__("Javrate returned an invalid response")
        self.status = status


class JavrateOutcomeKind(str, Enum):
    FOUND = "found"
    NOT_FOUND = "not_found"


@dataclass(frozen=True)
class JavrateOutcome:
    """Typed lookup result, including a valid not-found outcome."""

    kind: JavrateOutcomeKind
    metadata: Optional[Dict[str, Any]] = None

    @property
    def found(self) -> bool:
        return self.kind is JavrateOutcomeKind.FOUND


_MAX_HTML_BYTES = 4 * 1024 * 1024

# Markers of Cloudflare's challenge interstitial: a 200 carrying
# one of these is not catalogue content, whatever the status says.
# (The /cdn-cgi/challenge-platform/ telemetry script is NOT a
# marker — it ships on every normal Cloudflare-served page,
# verified on the recorded fixtures.)
_CHALLENGE_MARKERS = ("正在进行安全验证", "正在進行安全驗證",
                      "请验证您是真人", "請驗證您是真人",
                      "Just a moment", "cf-chl-")

_DETAIL_HREF_RE = re.compile(
    r'href="(/movie/detail/([0-9a-fA-F-]{36})\.html)"[^>]*>(.*?)</a>',
    re.DOTALL | re.IGNORECASE)
_TAG_RE = re.compile(r"<[^>]+>")
_SCRIPT_STYLE_RE = re.compile(
    r"<script.*?</script>|<style.*?</style>",
    re.IGNORECASE | re.DOTALL)


def _code_key(value: Any) -> str:
    """Comparison key for catalogue codes: case folded and
    space/underscore separators normalized to hyphens."""
    text = str(value or "").strip().upper()
    return re.sub(r"[\s_]", "-", text)


_COMPRESSED_COVER_RE = re.compile(
    r"^(https?://[^/]+)/compressed/(\d{8})/([0-9a-fA-F-]{36})"
    r"_[A-Za-z]+\.webp$",
    re.IGNORECASE)


def cover_url_candidates(url: Any) -> List[str]:
    """Download candidates for a Javrate cover URL, best first.

    The detail page's og:image points at the CDN's
    /compressed/<date>/<uuid>_m.webp variant; the same CDN
    keeps a near-lossless master of the same image under
    /original/<date>/<uuid>.jpg — identical 700×394 pixels at
    ~289KB instead of ~34KB (measured in
    hidden/domestic-cover-hunt.md, which also verified the
    /original/ family serves each image's native master, so a
    bigger cover would come down at full size). The master is
    preferred whenever the URL has the compressed shape; the
    og:image URL itself is always the final candidate, so a
    missing master costs one extra request, never the cover.
    Non-matching URLs yield just themselves; an empty URL
    yields no candidates."""
    text = str(url or "").strip()
    if not text:
        return []
    candidates: List[str] = []
    match = _COMPRESSED_COVER_RE.match(text)
    if match:
        candidates.append(
            f"{match.group(1)}/original/{match.group(2)}/"
            f"{match.group(3)}.jpg")
    if text not in candidates:
        candidates.append(text)
    return candidates


def _page_lines(html_text: str) -> List[str]:
    """Linearize a page into text lines the way
    metadata.parse_ave_detail does: scripts/styles dropped,
    tags become line breaks, entities decoded."""
    body = _SCRIPT_STYLE_RE.sub(" ", html_text)
    body = _TAG_RE.sub("\n", body)
    lines = [line.strip() for line in unescape(body).splitlines()]
    return [line for line in lines if line]


def _value_after(lines: List[str], label: str) -> str:
    for index, line in enumerate(lines):
        if line == label and index + 1 < len(lines):
            return lines[index + 1]
    return ""


def parse_search_results(html_text: str) -> List[Tuple[str, str]]:
    """(code, detail path) pairs from a /search/<code> page.

    Each result card links the detail page twice (thumbnail and
    title); the title anchor's text leads with the catalogue
    code. Pairs are deduplicated by path, first text wins.
    """
    results: List[Tuple[str, str]] = []
    seen = set()
    for match in _DETAIL_HREF_RE.finditer(html_text or ""):
        path = match.group(1)
        if path in seen:
            continue
        text = " ".join(unescape(_TAG_RE.sub(" ", match.group(3))).split())
        if not text:
            continue
        seen.add(path)
        results.append((text.split(" ", 1)[0], path))
    return results


def _parse_actors(html_text: str,
                  lines: List[str]) -> Tuple[List[str], Dict[str, str]]:
    """Actor names + avatar URLs from the actor cards.

    Each card anchor carries data-actress-name and wraps the
    avatar <img>; the block renders twice (desktop/mobile), so
    names dedupe. When the card markup is absent, the labelled
    出演女優 block still yields the names (without avatars)."""
    actors: List[str] = []
    avatars: Dict[str, str] = {}
    card_re = re.compile(
        r'<a[^>]*data-actress-name="([^"]+)"[^>]*>\s*'
        r'<img[^>]*src="([^"]+)"', re.IGNORECASE)
    for match in card_re.finditer(html_text or ""):
        name = unescape(match.group(1)).strip()
        url = unescape(match.group(2)).strip()
        if name and name not in actors:
            actors.append(name)
            if url:
                avatars[name] = url
    if actors:
        return actors, avatars
    in_block = False
    for line in lines:
        if line == "出演女優":
            in_block = True
            continue
        if in_block:
            if line == "本片劇照":
                break
            if line not in actors:
                actors.append(line)
            if len(actors) >= 12:
                break
    return actors, avatars


def parse_detail(html_text: str, detail_path: str) -> Dict[str, Any]:
    """Parse one Javrate detail page into the plugin's internal
    metadata shape (the same keys JavDB normalization produces).

    The page carries the record in one labelled block —
    番號 / 出品廠商 / 發片日期 / 影片劇情 / 出演女優 — with the
    tags as keyword anchors and the duration as a header badge.
    Returns the normalized dict; the caller verifies the parsed
    code against the requested one before trusting any of it.
    """
    if not html_text:
        raise JavrateProtocolError()
    lines = _page_lines(html_text)

    title = ""
    title_match = re.search(r"<title>(.*?)</title>", html_text,
                            re.IGNORECASE | re.DOTALL)
    if title_match:
        title = unescape(title_match.group(1)).strip()
        title = re.sub(r"\s*\|\s*Javrate\s*$", "", title).strip()

    code = _value_after(lines, "番號")
    if code and title.upper().startswith(code.upper()):
        title = title[len(code):].strip()
    maker = _value_after(lines, "出品廠商")

    date = ""
    date_match = re.search(r"(\d{4})年(\d{1,2})月(\d{1,2})日",
                           _value_after(lines, "發片日期"))
    if date_match:
        year, month, day = (int(part) for part in date_match.groups())
        try:
            datetime.date(year, month, day)
            date = f"{year:04d}-{month:02d}-{day:02d}"
        except ValueError:
            date = ""

    # Plot: the lines between the 影片劇情 label and the actor
    # block, minus the watch-online heading line that precedes
    # the synopsis; the longest remaining line is the synopsis.
    plot = ""
    for index, line in enumerate(lines):
        if line != "影片劇情":
            continue
        for item in lines[index + 1:]:
            if item == "出演女優":
                break
            if item.startswith("【在綫觀看】") \
                    or item.startswith("【在线观看】"):
                continue
            if len(item) > len(plot):
                plot = item
        break

    tags: List[str] = []
    for match in re.finditer(r'data-keyword-name="([^"]+)"', html_text):
        tag = unescape(match.group(1)).strip()
        if tag and tag not in tags:
            tags.append(tag)
        if len(tags) >= 16:
            break

    actors, avatars = _parse_actors(html_text, lines)

    duration = 0
    duration_match = re.search(
        r'<span class="badge bg-default[^>]*>\s*'
        r"(\d{1,3})\s*:\s*(\d{2})\s*:\s*(\d{2})\s*</span>", html_text)
    if duration_match:
        hours, minutes, seconds = (
            int(part) for part in duration_match.groups())
        duration = hours * 3600 + minutes * 60 + seconds

    cover = ""
    cover_match = re.search(
        r'property="og:image"\s+content="([^"]+)"', html_text)
    if cover_match:
        cover = unescape(cover_match.group(1)).strip()
    stills: List[str] = []
    for match in re.finditer(r'data-photo-url="([^"]+)"', html_text):
        url = unescape(match.group(1)).strip()
        if url and url not in stills:
            stills.append(url)
    if cover and cover not in stills:
        stills.insert(0, cover)

    guid_match = re.search(r"/movie/detail/([0-9a-fA-F-]{36})\.html",
                           detail_path or "")
    normalized: Dict[str, Any] = {
        "title": title,
        "original_title": "",
        "plot": plot,
        "date": date,
        "maker": maker,
        "series": "",
        # The og:image, promoted to the pipeline's ``cover``:
        # for a Javrate hit the official cover is the poster
        # (feng 2026-12-03 17:14; see the module docstring).
        # The apply step downloads it through
        # cover_url_candidates, which prefers the CDN's
        # near-lossless /original/ master over this compressed
        # variant. The URL also rides under "stills".
        "cover": cover,
        "actors": actors,
        "tags": tags,
        "duration": duration,
        # The site's rating is deliberately NOT adopted
        # (suspected import placeholder; see module docstring).
        "score": "",
        "stills": stills,
        # Provenance for the NFO uniqueid: a Javrate-concluded
        # record declares its own namespace and id instead of
        # borrowing the javdb one (see serialize_nfo).
        "source": "javrate",
        "javrate_id": guid_match.group(1) if guid_match else "",
        "_code": code,
    }
    if avatars:
        normalized["actor_avatars"] = avatars
    # A FOUND result must carry a record, not an empty shell
    # (mirrors the other clients' identity guard).
    if not normalized["title"]:
        raise JavrateProtocolError()
    return normalized


class JavrateClient:
    """Javrate client with an injected requester.

    ``requester`` must have a requests-like signature
    ``(method, url, **kwargs)`` and return an object with
    ``status_code`` and ``text`` — in production it is the
    mixin's curl_cffi wrapper (Chrome TLS impersonation); in
    tests it is a recording fake. No network implementation is
    imported or created by this class.
    """

    BASE_URL = JAVRATE_BASE_URL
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
        """One GET; returns the page text or raises.

        Deliberately sends NO explicit headers: the requester's
        impersonation profile owns the whole browser fingerprint
        (TLS, HTTP/2 and the header set as one consistent whole).
        Bolting a partial custom header set onto it breaks that
        consistency and the site's bot check refuses the request
        (measured live 2026-12-03: identical request, custom
        headers → 403, profile headers → 200)."""
        try:
            response = self.requester(
                "GET", self.BASE_URL + path, timeout=30)
        except ImportError:
            # The impersonating transport is not installed in
            # this environment (requirements not applied).
            raise JavrateUnavailableError() from None
        except Exception:
            raise JavrateNetworkError() from None
        try:
            status = int(response.status_code)
        except (AttributeError, TypeError, ValueError):
            raise JavrateProtocolError() from None
        if status in (401, 403):
            raise JavrateUnavailableError()
        if status == 408 or status >= 500:
            raise JavrateNetworkError()
        if not 200 <= status < 300:
            raise JavrateProtocolError(status)
        content = getattr(response, "content", None)
        if isinstance(content, (bytes, bytearray)) \
                and len(content) > _MAX_HTML_BYTES:
            raise JavrateProtocolError()
        text = getattr(response, "text", None)
        if not isinstance(text, str) or not text:
            raise JavrateProtocolError()
        if any(marker in text for marker in _CHALLENGE_MARKERS):
            raise JavrateUnavailableError()
        return text

    def _get(self, path: str) -> str:
        """_get_once with bounded retries on network failure,
        mirroring the other clients: unavailability and protocol
        failures propagate at once."""
        for attempt in range(self.max_retries + 1):
            try:
                return self._get_once(path)
            except JavrateNetworkError:
                if attempt >= self.max_retries:
                    raise
                delay = min(self.base_backoff * (2 ** attempt),
                            self.max_backoff)
                if delay:
                    self.sleeper(delay)
        raise JavrateNetworkError()

    def lookup(self, code: str) -> JavrateOutcome:
        """Look up one domestic catalogue code.

        Search is by the code itself (GET /search/<code>, the
        path the site's own search bundle navigates to); a hit
        requires a result whose own leading code equals the
        query, and the detail page's parsed 番號 must agree —
        a wrong hit would write wrong metadata, a miss only
        loses a bonus. An answered search with no exact match
        is a definite miss (verified live: an unindexed code
        returns 200 with zero result cards).
        """
        if not isinstance(code, str) or not code.strip():
            raise JavrateProtocolError()
        code = code.strip()
        search_html = self._get("/search/" + quote(code, safe=""))
        detail_path = None
        for found_code, path in parse_search_results(search_html):
            if _code_key(found_code) == _code_key(code):
                detail_path = path
                break
        if detail_path is None:
            return JavrateOutcome(JavrateOutcomeKind.NOT_FOUND)
        try:
            detail_html = self._get(detail_path)
        except JavrateProtocolError as exc:
            if exc.status == 404:
                # The search index linked a record the site no
                # longer serves: a definite miss, not a broken
                # page — concluding otherwise would defer this
                # title behind a stale index entry forever.
                return JavrateOutcome(JavrateOutcomeKind.NOT_FOUND)
            raise
        meta = parse_detail(detail_html, detail_path)
        if _code_key(meta.pop("_code", "")) != _code_key(code):
            # The detail page's own number disagrees with the
            # query: the search result was a false friend.
            return JavrateOutcome(JavrateOutcomeKind.NOT_FOUND)
        return JavrateOutcome(JavrateOutcomeKind.FOUND, meta)
