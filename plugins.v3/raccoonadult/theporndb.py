"""Small, dependency-free ThePornDB API client — the plugin's ONE
backup metadata source (backup-source plan, 2026-12-02).

JavDB stays the primary source for the whole JAV family; this
client is consulted only after a definite JavDB miss, and as the
primary route for western titles, which JavDB never indexes.
The requester is injected, mirroring javdb.py, so importing or
testing this module never makes a network connection.

Outcomes mirror the JavDB taxonomy: a lookup returns a typed
FOUND / NOT_FOUND outcome, and every failure raises — an error
is never a miss, so the caller's organize gate stays closed
until a source gives a definite answer.
"""
from dataclasses import dataclass
import datetime
from email.utils import parsedate_to_datetime
from enum import Enum
import re
import time
from typing import Any, Callable, Dict, Mapping, Optional
from urllib.parse import urlsplit


TPDB_BASE_URL = "https://api.theporndb.net"


class TpdbError(Exception):
    """Base class for sanitized client failures."""


class TpdbAuthError(TpdbError):
    """The API rejected the configured token (401/403).

    A configuration problem, not evidence about any title: the
    caller logs it once and treats the backup source as disabled
    for that lookup, so a bad token can never stall the JavDB
    main line or the filename fallback behind it.
    """

    def __init__(self) -> None:
        super().__init__("ThePornDB authentication failed")


class TpdbRateLimitError(TpdbError):
    """The API rate-limited the request after bounded retries."""

    def __init__(self, retry_after: Optional[float] = None) -> None:
        super().__init__("ThePornDB rate limit exceeded")
        self.retry_after = retry_after


class TpdbNetworkError(TpdbError):
    """A network timeout or server-side failure prevented a response."""

    def __init__(self) -> None:
        super().__init__("ThePornDB network or service failure")


class TpdbProtocolError(TpdbError):
    """The server returned a response outside the expected JSON protocol."""

    def __init__(self) -> None:
        super().__init__("ThePornDB returned an invalid response")


class TpdbOutcomeKind(str, Enum):
    FOUND = "found"
    NOT_FOUND = "not_found"


@dataclass(frozen=True)
class TpdbOutcome:
    """Typed lookup result, including a valid not-found outcome."""

    kind: TpdbOutcomeKind
    metadata: Optional[Dict[str, Any]] = None

    @property
    def found(self) -> bool:
        return self.kind is TpdbOutcomeKind.FOUND


_MAX_JSON_BYTES = 4 * 1024 * 1024


def _checked_json(response: Any) -> Any:
    """Parse a JSON body with a size ceiling (mirrors javdb.py)."""
    content = getattr(response, "content", None)
    if isinstance(content, (bytes, bytearray)) and len(content) > _MAX_JSON_BYTES:
        raise TpdbProtocolError()
    return response.json()


def _unpadded(segment: str) -> str:
    """One hyphen-separated code segment with numeric padding
    removed: a pure-digit segment loses its leading zeros (an
    all-zero segment keeps a single "0"); anything else — the
    label, mixed alphanumerics — is returned untouched."""
    if segment.isdigit():
        return segment.lstrip("0") or "0"
    return segment


def _code_key(value: Any) -> str:
    """Comparison key for catalogue codes: case/spelling folded,
    the FC2 PPV segment dropped, and numeric segments compared
    by value. TPDB-side FC2 records may carry FC2-<digits> where
    the plugin's canonical form is FC2-PPV-<digits> (the same
    split JavDB has), and TPDB stores some numbers zero-padded
    (jksr-00757) where the same release circulates unpadded
    (JKSR-757): padding is a storage spelling, not identity, so
    both sides are unpadded here — the match boundary — while
    stored codes and canonical forms elsewhere stay as they are.
    Unpadding is value-preserving: a different number still
    produces a different key, and the label must still match."""
    text = str(value or "").strip().upper()
    text = re.sub(r"^FC2[- ]?PPV[- ]?", "FC2-", text)
    text = re.sub(r"[\s_]", "-", text)
    return "-".join(_unpadded(segment) for segment in text.split("-"))


def _item_code(item: Mapping[str, Any]) -> str:
    for key in ("code", "dvd_id", "number", "external_id", "sku"):
        value = item.get(key)
        if isinstance(value, (str, int)) and str(value).strip():
            return str(value)
    return ""


def _code_matches(item: Mapping[str, Any], code: str) -> bool:
    candidate = _code_key(_item_code(item))
    wanted = _code_key(code)
    if not candidate or not wanted:
        return False
    if candidate == wanted:
        return True
    # A bare-digit FC2 record ("4048938") still answers an
    # FC2-<digits> query; nothing else gets the bare-form pass.
    return wanted.startswith("FC2-") and candidate == wanted[4:]


def _image_url(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        for key in ("large", "full", "medium", "small"):
            url = value.get(key)
            if isinstance(url, str) and url:
                return url
    return ""


def _tpdb_hosted(url: str) -> bool:
    host = (urlsplit(url).hostname or "").lower()
    return host == "theporndb.net" or host.endswith(".theporndb.net")


def _cover_url(item: Mapping[str, Any]) -> str:
    """The record's cover, but only on ThePornDB's own CDN.

    The cover pipeline fetches through a domain allowlist (SSRF
    guard); TPDB scene images also appear on arbitrary studio
    CDNs, which the allowlist rightly refuses. TPDB mirrors the
    poster/background onto its own CDN, so prefer those fields;
    when no TPDB-hosted image exists the cover stays empty and
    the title still resolves from its NFO instead of aborting
    the whole scrape on an unfetchable cover.
    """
    for key in ("posters", "poster", "background", "image",
                "poster_image", "back_image"):
        url = _image_url(item.get(key))
        if url and _tpdb_hosted(url):
            return url
    return ""


def _names(value: Any) -> list:
    """Performer/tag names from strings or resource objects; a
    performer's canonical name lives on its parent object when
    the entry itself carries only a scene-specific alias."""
    if not isinstance(value, list):
        return []
    names = []
    for entry in value:
        name = ""
        if isinstance(entry, str):
            name = entry
        elif isinstance(entry, dict):
            name = str(entry.get("name") or "")
            if not name and isinstance(entry.get("parent"), dict):
                name = str(entry["parent"].get("name") or "")
        if name and name not in names:
            names.append(name)
    return names


def _normalize_scene(item: Mapping[str, Any]) -> Dict[str, Any]:
    """Map one TPDB scene/JAV record onto the plugin's internal
    metadata shape (the same keys JavDB normalization produces).

    Deliberate omissions: TPDB's rating scale is not documented
    against the plugin's 0–5 NFO convention, so ``score`` stays
    empty rather than inventing a conversion; there is no
    separate original title, so ``original_title`` stays empty.
    """
    if not isinstance(item, dict):
        raise TpdbProtocolError()
    title = item.get("title")
    if title is not None and not isinstance(title, str):
        raise TpdbProtocolError()
    maker = ""
    site = item.get("site")
    if isinstance(site, dict):
        maker = str(site.get("name") or "")
    elif isinstance(site, str):
        maker = site
    if not maker:
        fallback = item.get("maker") or item.get("studio")
        if isinstance(fallback, dict):
            maker = str(fallback.get("name") or "")
        elif isinstance(fallback, str):
            maker = fallback
    date = str(item.get("date") or "")[:10]
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
        date = ""
    duration = item.get("duration")
    if isinstance(duration, bool) or not isinstance(duration, (int, float)):
        duration = 0
    avatars: Dict[str, str] = {}
    performers = item.get("performers")
    if isinstance(performers, list):
        for entry in performers:
            if not isinstance(entry, dict):
                continue
            name = str(entry.get("name") or "")
            image = entry.get("image") or entry.get("face")
            if not name and isinstance(entry.get("parent"), dict):
                name = str(entry["parent"].get("name") or "")
            if not image and isinstance(entry.get("parent"), dict):
                image = entry["parent"].get("image")
            if name and isinstance(image, str) and image:
                avatars[name] = image
    raw_id = item.get("id")
    if raw_id is None:
        raw_id = item.get("_id")
    normalized = {
        "title": title or "",
        "original_title": "",
        "plot": str(item.get("description") or ""),
        "date": date,
        "maker": maker,
        "series": "",
        "cover": _cover_url(item),
        "actors": _names(performers),
        "tags": _names(item.get("tags")),
        "duration": duration,
        "score": "",
        # Provenance for the NFO uniqueid: a TPDB-concluded record
        # declares its own namespace and id instead of borrowing
        # the javdb one (see serialize_nfo).
        "source": "theporndb",
        "tpdb_id": str(raw_id) if isinstance(raw_id, (str, int))
                   and str(raw_id).strip() else "",
    }
    if avatars:
        normalized["actor_avatars"] = avatars
    # A FOUND result must carry a record, not an empty shell
    # (mirrors javdb.py's identity guard).
    if not normalized["title"]:
        raise TpdbProtocolError()
    return normalized


class TpdbClient:
    """ThePornDB client with injected I/O, time, and sleep functions.

    ``requester`` must have a requests-like signature:
    ``(method, url, **kwargs)`` and return an object with
    ``status_code``, ``headers`` and ``json()``. No network
    implementation is imported or created by this class.
    """

    BASE_URL = TPDB_BASE_URL
    HARD_MAX_RETRIES = 5
    HARD_MAX_BACKOFF = 30.0

    def __init__(
        self,
        token: str,
        requester: Callable[..., Any],
        *,
        clock: Callable[[], float] = time.time,
        sleeper: Callable[[float], None] = time.sleep,
        proxies: Optional[Mapping[str, str]] = None,
        max_retries: int = 2,
        base_backoff: float = 1.0,
        max_backoff: float = 8.0,
    ) -> None:
        if not callable(requester):
            raise TypeError("requester must be callable")
        self.token = str(token or "").strip()
        self.requester = requester
        self.clock = clock
        self.sleeper = sleeper
        self.proxies = proxies
        self.max_retries = min(max(int(max_retries), 0), self.HARD_MAX_RETRIES)
        self.base_backoff = max(float(base_backoff), 0.0)
        self.max_backoff = min(max(float(max_backoff), 0.0), self.HARD_MAX_BACKOFF)

    @staticmethod
    def _header(headers: Any, name: str) -> Optional[str]:
        try:
            for key, value in headers.items():
                if str(key).lower() == name.lower():
                    return str(value)
        except Exception:
            return None
        return None

    def _retry_after_seconds(self, response: Any) -> Optional[float]:
        value = self._header(getattr(response, "headers", None), "Retry-After")
        if value is None:
            return None
        try:
            return max(float(value.strip()), 0.0)
        except (TypeError, ValueError):
            try:
                retry_at = parsedate_to_datetime(value)
                if retry_at.tzinfo is None:
                    retry_at = retry_at.replace(tzinfo=datetime.timezone.utc)
                return max(retry_at.timestamp() - float(self.clock()), 0.0)
            except Exception:
                return None

    def _get_once(self, path: str, params: Mapping[str, Any]) -> list:
        """One GET; returns the payload's data list or raises."""
        if not self.token:
            raise TpdbAuthError()
        headers = {
            "Authorization": "Bearer " + self.token,
            "Accept": "application/json",
            "User-Agent": "MoviePilot-RaccoonAdult",
        }
        try:
            response = self.requester(
                "GET", self.BASE_URL + path,
                params=dict(params), headers=headers,
                proxies=self.proxies, timeout=30,
            )
        except Exception:
            # Requester exceptions can contain credential-bearing URLs.
            raise TpdbNetworkError() from None
        try:
            status = int(response.status_code)
        except (AttributeError, TypeError, ValueError):
            raise TpdbProtocolError() from None
        if status in (401, 403):
            raise TpdbAuthError()
        if status == 429:
            raise TpdbRateLimitError(self._retry_after_seconds(response))
        if status == 408 or status >= 500:
            raise TpdbNetworkError()
        if not 200 <= status < 300:
            raise TpdbProtocolError()
        content_type = self._header(
            getattr(response, "headers", None), "Content-Type") or ""
        media_type = content_type.split(";", 1)[0].strip().lower()
        if media_type != "application/json" and not media_type.endswith("+json"):
            raise TpdbProtocolError()
        try:
            payload = _checked_json(response)
        except TpdbError:
            raise
        except Exception:
            raise TpdbProtocolError() from None
        if not isinstance(payload, dict):
            raise TpdbProtocolError()
        data = payload.get("data")
        if not isinstance(data, list):
            raise TpdbProtocolError()
        return data

    def _get(self, path: str, params: Mapping[str, Any]) -> list:
        """_get_once with bounded retries, mirroring javdb.py:
        rate-limit and network failures retry with backoff, auth
        and protocol failures propagate at once."""
        for attempt in range(self.max_retries + 1):
            try:
                return self._get_once(path, params)
            except TpdbRateLimitError as exc:
                if attempt >= self.max_retries or (
                    exc.retry_after is not None
                    and exc.retry_after > self.max_backoff
                ):
                    raise
                delay = min(
                    exc.retry_after if exc.retry_after is not None
                    else self.base_backoff * (2 ** attempt),
                    self.max_backoff)
            except TpdbNetworkError:
                if attempt >= self.max_retries:
                    raise
                delay = min(self.base_backoff * (2 ** attempt),
                            self.max_backoff)
            if delay:
                self.sleeper(delay)
        raise TpdbNetworkError()

    def lookup_jav(self, code: str) -> TpdbOutcome:
        """Look up one catalogue code on the /jav endpoint.

        The list search is fuzzy, so a hit requires a result whose
        own code field equals the query (FC2 spelling and numeric
        zero-padding folded — see _code_key); results that merely
        resemble the code are a definite miss
        as far as this backup lookup is concerned — a wrong hit
        would write wrong metadata, a miss only loses a bonus.
        """
        if not isinstance(code, str) or not code.strip():
            raise TpdbProtocolError()
        data = self._get("/jav", {"q": code.strip(), "per_page": "10"})
        for item in data:
            if isinstance(item, dict) and _code_matches(item, code):
                return TpdbOutcome(TpdbOutcomeKind.FOUND,
                                   _normalize_scene(item))
        return TpdbOutcome(TpdbOutcomeKind.NOT_FOUND)

    def lookup_performer(self, name: str) -> TpdbOutcome:
        """Look up one performer by name on /performers.

        The search resolves aliases to the canonical record, so
        a hit requires a result whose own name equals the query
        (case/whitespace folded): an alias-only answer is a
        miss — a poster borrowed on a near namesake would put
        the wrong person's photo in the library. The metadata
        carries the canonical name and the performer's image
        URL ("" when the record has none).
        """
        if not isinstance(name, str) or not name.strip():
            raise TpdbProtocolError()
        data = self._get("/performers", {"q": name.strip(),
                                         "per_page": "5"})
        wanted = " ".join(name.split()).lower()
        for item in data:
            if not isinstance(item, dict):
                continue
            found = str(item.get("name") or "")
            if " ".join(found.split()).lower() != wanted:
                continue
            image = item.get("image") or item.get("face")
            if not isinstance(image, str):
                image = ""
            return TpdbOutcome(TpdbOutcomeKind.FOUND,
                               {"name": found, "image": image})
        return TpdbOutcome(TpdbOutcomeKind.NOT_FOUND)

    def lookup_scene(self, filename: str) -> TpdbOutcome:
        """Look up a western release by filename via /scenes parse.

        The parse parameter exists precisely to match a release
        filename against the catalogue, so the first result is
        the match; an empty result list is a definite miss.
        """
        if not isinstance(filename, str) or not filename.strip():
            raise TpdbProtocolError()
        data = self._get("/scenes", {"parse": filename.strip(),
                                     "per_page": "5"})
        if not data:
            return TpdbOutcome(TpdbOutcomeKind.NOT_FOUND)
        return TpdbOutcome(TpdbOutcomeKind.FOUND,
                           _normalize_scene(data[0]))
