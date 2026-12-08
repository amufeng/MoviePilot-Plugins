"""Small, dependency-free JavDB App API client.

The requester is intentionally injected so importing or testing this module never
makes a network connection. The wire protocol defaults mirror the legacy client
in ``raccoon.__init__``.
"""
from dataclasses import dataclass
import datetime
from email.utils import parsedate_to_datetime
from enum import Enum
import hashlib
import logging
import re
import threading
import time
from typing import Any, Callable, Dict, Mapping, Optional, Sequence
from urllib.parse import quote, urlparse
import uuid


logger = logging.getLogger(__name__)


JAVDB_HOSTS = (
    "https://apidd.czssdgz.com",
    "https://apidd.spthgb.com",
    "https://jdforrepam.com",
    "https://javdb.com",
)
JAVDB_SIGNATURE_PREFIX = (
    "71cf27bb3c0bcdf207b64abecddc970098c7421ee7203b9cdae54478478a199e"
    "7d5a6e1a57691123c1a931c057842fb73ba3b3c83bcd69c17ccf174081e3d8aa"
)
JAVDB_SIGNATURE_SUFFIX = "lpw6vgqzsp"


class JavDBError(Exception):
    """Base class for sanitized client failures."""


class JavDBAuthError(JavDBError):
    """The API rejected credentials or an authorization token."""

    def __init__(self) -> None:
        super().__init__("JavDB authentication failed")


class JavDBRateLimitError(JavDBError):
    """The API kept rate-limiting the request after bounded retries."""

    def __init__(self, retry_after: Optional[float] = None) -> None:
        super().__init__("JavDB rate limit exceeded")
        self.retry_after = retry_after


class JavDBNetworkError(JavDBError):
    """A network timeout or server-side failure prevented a response."""

    def __init__(self) -> None:
        super().__init__("JavDB network or service failure")


class JavDBProtocolError(JavDBError):
    """The server returned a response outside the expected JSON protocol."""

    def __init__(self) -> None:
        super().__init__("JavDB returned an invalid response")


class JavDBRedirectError(JavDBProtocolError):
    """A session request redirected and must not be retried elsewhere."""

class JavDBOutcomeKind(str, Enum):
    FOUND = "found"
    NOT_FOUND = "not_found"


@dataclass(frozen=True)
class JavDBOutcome:
    """Typed successful lookup result, including a valid not-found outcome."""

    kind: JavDBOutcomeKind
    metadata: Optional[Dict[str, Any]] = None

    @property
    def found(self) -> bool:
        return self.kind is JavDBOutcomeKind.FOUND


_MAX_JSON_BYTES = 4 * 1024 * 1024


def _checked_json(response: Any) -> Any:
    """Parse a JSON body with a size ceiling (review J-23).

    Both clients read whole JSON bodies from not-fully-trusted
    endpoints; the cover path already caps bytes, the JSON paths
    had no cap at all.
    """
    content = getattr(response, "content", None)
    if isinstance(content, (bytes, bytearray)) and len(content) > _MAX_JSON_BYTES:
        raise JavDBProtocolError()
    return response.json()


class JavDBClient:
    """JavDB client with injected I/O, time, and sleep functions.

    ``requester`` must have a requests-like signature: ``(method, url, **kwargs)``
    and return an object with ``status_code``, ``headers`` and ``json()``. No
    network implementation is imported or created by this class.
    """

    HOSTS = JAVDB_HOSTS
    SIGNATURE_PREFIX = JAVDB_SIGNATURE_PREFIX
    SIGNATURE_SUFFIX = JAVDB_SIGNATURE_SUFFIX
    HOST_CACHE_SECONDS = 24 * 60 * 60
    HARD_MAX_RETRIES = 5
    HARD_MAX_BACKOFF = 30.0
    # Review J-8: every layer is locally bounded (per-request
    # timeout, per-host retries) but a search could still chain
    # host probes x logins x paged searches for tens of minutes
    # against a half-dead mirror. One search gets one total budget.
    SEARCH_DEADLINE_SECONDS = 240.0
    SEARCH_MAX_PAGES = 3

    def __init__(
        self,
        username: str,
        password: str,
        requester: Callable[..., Any],
        *,
        clock: Callable[[], float] = time.time,
        sleeper: Callable[[float], None] = time.sleep,
        proxies: Optional[Mapping[str, str]] = None,
        device_uuid: Optional[str] = None,
        log: Optional[Callable[[str], None]] = None,
        max_retries: int = 2,
        base_backoff: float = 1.0,
        max_backoff: float = 8.0,
    ) -> None:
        if not callable(requester):
            raise TypeError("requester must be callable")
        self.requester = requester
        # Optional diagnostics sink (RT27): the host injects its
        # own logger so failure lines land in the host's log —
        # a bare stdlib logger is not routed there. The callable
        # receives one preformatted line; None keeps the stdlib
        # fallback.
        self._log = log
        self.clock = clock
        self.sleeper = sleeper
        self.proxies = proxies
        self.device_uuid = device_uuid or str(uuid.uuid4())
        self.max_retries = min(max(int(max_retries), 0), self.HARD_MAX_RETRIES)
        self.base_backoff = max(float(base_backoff), 0.0)
        self.max_backoff = min(max(float(max_backoff), 0.0), self.HARD_MAX_BACKOFF)
        self._cached_host: Optional[str] = None
        self._cached_host_at = 0.0
        self._token_cache: Dict[str, tuple] = {}
        self._login_flights: Dict[str, threading.Event] = {}
        # Review J-9: token/host caches were unsynchronized; two
        # threads logging in concurrently would kick each other's
        # single-session login out. All cache mutations take this lock.
        self._lock = threading.Lock()
        self.username = ""
        self.password = ""
        self._credential_fingerprint = b""
        self.set_credentials(username, password)

    def set_credentials(self, username: str, password: str) -> None:
        """Update credentials and discard a cached token when they change."""
        username = str(username or "").strip()
        password = str(password or "")
        fingerprint = self._fingerprint(username, password)
        old_username = getattr(self, "username", "")
        old_fingerprint = getattr(self, "_credential_fingerprint", b"")
        if old_username and old_fingerprint and old_username == username and (
            old_fingerprint != fingerprint
        ):
            # A changed password must never keep using that account's old token.
            self._token_cache.pop(old_username, None)
        if username and username in self._token_cache:
            cached_fingerprint, _token = self._token_cache[username]
            if cached_fingerprint != fingerprint:
                self._token_cache.pop(username, None)
        self.username = username
        self.password = password
        self._credential_fingerprint = fingerprint

    @staticmethod
    def _fingerprint(username: str, password: str) -> bytes:
        return hashlib.sha256((username + "\0" + password).encode("utf-8")).digest()

    def _public_params(self) -> Dict[str, str]:
        return {
            "app_channel": "official",
            "app_version": "1.9.28",
            "app_version_number": "10928",
            "platform": "android",
            "system_version": "13",
            "device_model": "Pixel 6",
            "device_name": "Pixel",
            "device_uuid": self.device_uuid,
        }

    @staticmethod
    def _header(headers: Any, name: str) -> Optional[str]:
        try:
            for key, value in headers.items():
                if str(key).lower() == name.lower():
                    return str(value)
        except Exception:
            return None
        return None

    @staticmethod
    def _is_json_content_type(value: Optional[str]) -> bool:
        if not value:
            return False
        media_type = value.split(";", 1)[0].strip().lower()
        return media_type == "application/json" or (
            media_type.startswith("application/") and media_type.endswith("+json")
        )

    @staticmethod
    def _auth_failure_hint(payload: Mapping[str, Any]) -> bool:
        hint = " ".join(
            str(payload.get(key) or "") for key in ("message", "action", "error")
        ).lower()
        # Specific phrases only (review J-15): bare words like
        # "authentication" / "令牌" appear in unrelated error texts,
        # and a false positive here is expensive — AuthError aborts
        # host rotation entirely (see J-1).
        return any(
            marker in hint
            for marker in (
                "unauthorized", "unauthorised", "invalid token", "token expired",
                "token invalid", "not logged in", "please log in", "login required",
                "未登录", "请登录", "登录失效", "登录已过期", "认证失败",
                "令牌无效", "令牌过期", "令牌失效",
            )
        )

    @classmethod
    def _auth_failure_payload(cls, payload: Mapping[str, Any]) -> bool:
        code = payload.get("code")
        if str(code).strip().lower() in {"401", "403", "unauthorized", "unauthorised"}:
            return True
        return cls._auth_failure_hint(payload)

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
                # parsedate_to_datetime can raise IndexError and other
                # non-ValueError failures on malformed input (review
                # J-20); a bad header must never escape the taxonomy.
                return None

    # --- Bounded failure diagnostics (RT27, 2026-12-05) ---
    # A protocol failure used to surface as a bare exception class
    # name; when every in-service query failed from 2026-12-04
    # 20:24 on, there was no record of WHAT had actually been
    # answered, so the failure could not be classified after the
    # fact. Every raise that follows a received response now logs
    # one bounded line — account, host, path, proxy (host:port
    # only), status, content type, the check that failed and the
    # first bytes of the body. No credentials, no tokens and no
    # request data are ever logged, and the helper cannot raise.
    @staticmethod
    def _diag_proxy_text(proxies) -> str:
        if not proxies:
            return "direct"
        try:
            parts = []
            if isinstance(proxies, Mapping):
                for scheme in ("https", "http"):
                    value = proxies.get(scheme)
                    if value:
                        parsed = urlparse(str(value))
                        host = parsed.hostname or "?"
                        port = f":{parsed.port}" if parsed.port else ""
                        parts.append(f"{scheme}={parsed.scheme}://{host}{port}")
            return ",".join(parts) or "set"
        except Exception:
            return "set"

    @staticmethod
    def _diag_body_head(response, payload=None) -> str:
        try:
            content = getattr(response, "content", None)
            if isinstance(content, (bytes, bytearray)) and content:
                text = bytes(content[:240]).decode("utf-8", errors="replace")
                return " ".join(text.split())[:240]
            text = getattr(response, "text", None)
            if isinstance(text, str) and text:
                return " ".join(text.split())[:240]
        except Exception:
            pass
        if isinstance(payload, Mapping):
            try:
                bits = []
                for key in ("success", "code", "message", "action"):
                    if key in payload:
                        bits.append(f"{key}={payload.get(key)!r}")
                return " ".join(bits)[:240]
            except Exception:
                return ""
        return ""

    def _diag_raise(self, exc, host, path, check,
                    response=None, payload=None):
        """Log one bounded diagnostic line, then return ``exc``
        for the caller to raise. Never raises itself."""
        try:
            status = None
            content_type = None
            if response is not None:
                try:
                    status = int(response.status_code)
                except Exception:
                    status = getattr(response, "status_code", None)
                content_type = self._header(
                    getattr(response, "headers", None), "Content-Type")
            message = (
                "JavDB 请求失败诊断: user=%s host=%s path=%s proxy=%s "
                "error=%s check=%s status=%s ctype=%s body=%s" % (
                    self.username, host, path,
                    self._diag_proxy_text(self.proxies),
                    type(exc).__name__, check, status, content_type,
                    self._diag_body_head(response, payload)))
            if self._log is not None:
                self._log(message)
            else:
                logger.warning(message)
        except Exception:
            pass
        return exc

    def _jdb_req(
        self,
        host: str,
        method: str,
        path: str,
        token: str = "",
        params: Optional[Mapping[str, Any]] = None,
        form: Optional[Mapping[str, Any]] = None,
        timeout: float = 30,
    ) -> Dict[str, Any]:
        """Issue one protocol request and validate the complete response envelope."""
        if host not in self.HOSTS:
            raise JavDBProtocolError()
        timestamp = int(self.clock())
        signature = hashlib.md5(
            f"{timestamp}{self.SIGNATURE_PREFIX}".encode("utf-8")
        ).hexdigest()
        headers = {
            "jdsignature": f"{timestamp}.{self.SIGNATURE_SUFFIX}.{signature}",
            "user-agent": "Dart/3.4 (dart:io)",
            "accept-language": "zh-CN",
            "connection": "keep-alive",
        }
        if token:
            headers["authorization"] = "Bearer " + token
        query = self._public_params()
        if params:
            query.update(params)
        try:
            request_kwargs = {
                "params": query,
                "data": form,
                "headers": headers,
                "proxies": self.proxies,
                "timeout": timeout,
            }
            if path == "/api/v1/sessions":
                request_kwargs["allow_redirects"] = False
            response = self.requester(method, host + path, **request_kwargs)
        except Exception as exc:
            # Requester exceptions can contain request bodies or credential-bearing URLs.
            raise self._diag_raise(
                JavDBNetworkError(), host, path,
                f"requester:{type(exc).__name__}") from None

        try:
            status = int(response.status_code)
        except (AttributeError, TypeError, ValueError):
            raise self._diag_raise(
                JavDBProtocolError(), host, path, "status_parse",
                response) from None
        if path == "/api/v1/sessions" and 300 <= status < 400:
            raise self._diag_raise(
                JavDBRedirectError(), host, path, "redirect", response)
        if status == 401:
            raise self._diag_raise(JavDBAuthError(), host, path,
                                   "status", response)
        if status == 429:
            raise self._diag_raise(
                JavDBRateLimitError(self._retry_after_seconds(response)),
                host, path, "status", response)
        if status == 408 or status >= 500:
            raise self._diag_raise(JavDBNetworkError(), host, path,
                                   "status", response)
        if status != 403 and not 200 <= status < 300:
            raise self._diag_raise(JavDBProtocolError(), host, path,
                                   "status", response)

        content_type = self._header(getattr(response, "headers", None), "Content-Type")
        if not self._is_json_content_type(content_type):
            raise self._diag_raise(JavDBProtocolError(), host, path,
                                   "content_type", response)
        try:
            payload = _checked_json(response)
        except JavDBError:
            raise self._diag_raise(JavDBProtocolError(), host, path,
                                   "body_size", response)
        except Exception:
            raise self._diag_raise(JavDBProtocolError(), host, path,
                                   "json_parse", response) from None
        if not isinstance(payload, dict):
            raise self._diag_raise(JavDBProtocolError(), host, path,
                                   "payload_type", response)
        # HTML/WAF 403s are protocol failures, not evidence of invalid
        # credentials — and a JSON 403 is not either: gateways answer
        # 403 with JSON error bodies for plain WAF blocks. Only an
        # explicit auth hint in the payload counts as an auth failure;
        # anything else stays a protocol failure so host rotation and
        # retries still apply (review 2026-11-30 J-1).
        if status == 403:
            if self._auth_failure_hint(payload):
                raise self._diag_raise(JavDBAuthError(), host, path,
                                       "status_403_auth", response, payload)
            raise self._diag_raise(JavDBProtocolError(), host, path,
                                   "status_403", response, payload)
        # JavDB 官方接口的 success 是整数 1（2026-11-30 直登实测：
        # startup 返回 {"success": 1}），不是 JSON 布尔 true；
        # 只认 True 会把每个正常回应都误判成协议错误（直登全败的
        # 根因之二，第一层是没走 MP 代理）。True 与 1 都接受，
        # 其余（0/False/缺失）仍按失败处理。
        success = payload.get("success")
        # Exactly True or the integer 1 (review J-15): a plain
        # ``== 1`` comparison also admits the float 1.0, which the
        # API never sends and the comment above never promised.
        if not (success is True or (type(success) is int and success == 1)):
            if self._auth_failure_payload(payload):
                raise self._diag_raise(JavDBAuthError(), host, path,
                                       "success_auth", response, payload)
            raise self._diag_raise(JavDBProtocolError(), host, path,
                                   "success_flag", response, payload)
        data = payload.get("data")
        if not isinstance(data, dict):
            raise self._diag_raise(JavDBProtocolError(), host, path,
                                   "data_type", response, payload)
        return data

    def _retry_delay(self, retry_index: int, server_delay: Optional[float] = None) -> float:
        if server_delay is None:
            delay = self.base_backoff * (2 ** retry_index)
        else:
            delay = server_delay
        return min(max(float(delay), 0.0), self.max_backoff)

    def _request_with_retry(
        self,
        host: str,
        method: str,
        path: str,
        token: str = "",
        params: Optional[Mapping[str, Any]] = None,
        form: Optional[Mapping[str, Any]] = None,
        timeout: float = 30,
        deadline: Optional[float] = None,
    ) -> Dict[str, Any]:
        for attempt in range(self.max_retries + 1):
            # The search deadline is a hard budget (review ban-7):
            # check it before every attempt and cap the per-request
            # timeout at the remaining budget, so one half-dead host
            # attempt can no longer run minutes past the budget.
            attempt_timeout = timeout
            if deadline is not None:
                remaining = deadline - float(self.clock())
                if remaining <= 0:
                    raise JavDBNetworkError()
                attempt_timeout = min(timeout, max(remaining, 1.0))
            try:
                return self._jdb_req(
                    host, method, path, token=token, params=params,
                    form=form, timeout=attempt_timeout,
                )
            except JavDBRateLimitError as exc:
                if attempt >= self.max_retries or (
                    exc.retry_after is not None and exc.retry_after > self.max_backoff
                ):
                    # Preserve the full server wait rather than retrying too early.
                    raise
                delay = self._retry_delay(attempt, exc.retry_after)
            except JavDBNetworkError:
                if attempt >= self.max_retries:
                    raise
                delay = self._retry_delay(attempt)
            if delay:
                self.sleeper(delay)
        # The loop either returns or raises; this is unreachable by construction.
        raise JavDBNetworkError()

    def _set_host(self, host: str) -> None:
        with self._lock:
            self._cached_host = host
            self._cached_host_at = float(self.clock())

    def _invalidate_host(self, host: str) -> None:
        with self._lock:
            if self._cached_host == host:
                self._cached_host = None
                self._cached_host_at = 0.0

    def _jdb_host(self, deadline=None) -> str:
        now = float(self.clock())
        if (
            self._cached_host in self.HOSTS
            and now - self._cached_host_at < self.HOST_CACHE_SECONDS
        ):
            return self._cached_host
        last_error: Optional[JavDBError] = None
        for host in self.HOSTS:
            try:
                # The probe respects the caller's deadline like
                # every other request (review P1-7): _request_with_
                # retry caps each attempt at the remaining budget
                # and raises JavDBNetworkError once it is spent,
                # so host discovery can no longer run past the
                # search budget it serves.
                self._request_with_retry(
                    host, "GET", "/api/v1/startup", timeout=12,
                    deadline=deadline,
                )
            except (JavDBAuthError, JavDBRateLimitError):
                # Host rotation must not bypass a server-directed rate-limit wait.
                raise
            except (JavDBNetworkError, JavDBProtocolError) as exc:
                last_error = exc
                continue
            self._set_host(host)
            return host
        if last_error is not None:
            raise last_error
        raise JavDBNetworkError()

    def _jdb_token(self, force: bool = False, deadline=None) -> str:
        """Get or log in for the active account; cache is scoped by username."""
        return self._get_token(self._jdb_host(deadline=deadline),
                               force=force, deadline=deadline)

    def _get_token(self, host: str, force: bool = False, deadline=None) -> str:
        if not self.username or not self.password:
            raise JavDBAuthError()
        # Cache check-and-store runs under the lock (review J-9),
        # but the login REQUEST runs outside it (review jian-2): a
        # slow login no longer queues every other call for this
        # account behind the lock. A per-account flight event keeps
        # the login single-flight — JavDB allows one session per
        # account, so racing logins would invalidate each other;
        # followers wait for the leader, then read the cache.
        for _round in range(2):
            with self._lock:
                cached = self._token_cache.get(self.username)
                if (
                    not force
                    and cached is not None
                    and cached[0] == self._credential_fingerprint
                    and cached[1]
                ):
                    return cached[1]
                flight = self._login_flights.get(self.username)
                if flight is None:
                    flight = threading.Event()
                    self._login_flights[self.username] = flight
                    leader = True
                else:
                    leader = False
            if not leader:
                # Followers wait for the leader's login — bounded
                # by the same deadline as every other step (review
                # P1-7): an unbounded wait could park a follower
                # thread long past the search budget it serves.
                # Expiry takes the ordinary network-error path.
                if deadline is not None:
                    remaining = deadline - float(self.clock())
                    if remaining <= 0 or not flight.wait(timeout=remaining):
                        raise JavDBNetworkError()
                else:
                    flight.wait()
                force = False
                continue
            try:
                data = self._request_with_retry(
                    host,
                    "POST",
                    "/api/v1/sessions",
                    form={"username": self.username,
                          "password": self.password},
                    deadline=deadline,
                )
                token = data.get("token")
                if not isinstance(token, str) or not token.strip():
                    raise JavDBProtocolError()
                token = token.strip()
                with self._lock:
                    self._token_cache[self.username] = (
                        self._credential_fingerprint, token)
                return token
            finally:
                with self._lock:
                    if self._login_flights.get(self.username) is flight:
                        self._login_flights.pop(self.username, None)
                flight.set()
        raise JavDBAuthError()

    @staticmethod
    def _normalize_movie(movie: Mapping[str, Any]) -> Dict[str, Any]:
        def names(key: str) -> list:
            values = movie.get(key)
            if values is None:
                return []
            if not isinstance(values, list):
                raise JavDBProtocolError()
            output = []
            for value in values:
                if isinstance(value, str):
                    name = value
                elif isinstance(value, dict) and isinstance(value.get("name"), str):
                    name = value["name"]
                else:
                    raise JavDBProtocolError()
                if name:
                    output.append(name)
            return output

        text_fields = (
            ("title", "title"),
            ("original_title", "origin_title"),
            ("date", "release_date"),
            ("maker", "maker_name"),
            ("series", "series_name"),
            ("cover", "cover_url"),
        )
        normalized: Dict[str, Any] = {}
        for target, source in text_fields:
            value = movie.get(source)
            if value is not None and not isinstance(value, str):
                raise JavDBProtocolError()
            normalized[target] = value or ""
        duration = movie.get("duration")
        if isinstance(duration, bool) or (
            duration is not None and not isinstance(duration, (int, float, str))
        ):
            raise JavDBProtocolError()
        score = movie.get("score")
        if isinstance(score, bool) or (
            score is not None and not isinstance(score, (int, float, str))
        ):
            raise JavDBProtocolError()
        # ``or`` defaults would swallow legitimate zeros (review
        # J-16): a score of numeric 0 is data, not absence.
        normalized.update({
            "actors": names("actors"),
            "tags": names("tags"),
            "duration": duration if duration is not None else 0,
            "score": score if score is not None else "",
        })
        avatars: Dict[str, str] = {}
        raw_actors = movie.get("actors")
        if isinstance(raw_actors, list):
            for value in raw_actors:
                if isinstance(value, dict):
                    actor_name = value.get("name")
                    avatar_url = value.get("avatar_url")
                    if (isinstance(actor_name, str) and actor_name
                            and isinstance(avatar_url, str) and avatar_url):
                        avatars[actor_name] = avatar_url
        if avatars:
            normalized["actor_avatars"] = avatars
        # Preview stills (the seller's sample images): kept as
        # poster alternates for the cover pipeline — when the
        # cover itself shows no detectable face (seller covers
        # with the face mosaic-censored are the known case), a
        # preview that does show a face is the better poster
        # source. Lenient by design: a malformed preview entry
        # is garnish missing, never a protocol failure.
        previews: list = []
        raw_previews = movie.get("preview_images")
        if isinstance(raw_previews, list):
            for item in raw_previews:
                if isinstance(item, dict):
                    url = item.get("large_url") or item.get("thumb_url")
                    if isinstance(url, str) and url:
                        previews.append(url)
        if previews:
            normalized["previews"] = previews[:10]
        return normalized

    @staticmethod
    def _require_movie_identity(normalized: Mapping[str, Any]) -> Dict[str, Any]:
        """A FOUND result must carry a movie, not an empty shell.

        When the detail payload lacks its movie object (upstream
        shape change, degraded endpoint), normalization otherwise
        succeeds with every field empty and the caller writes a
        blank NFO as if the scrape worked (review 2026-11-30 J-2).
        A real record always has at least a title.
        """
        if not (normalized.get("title") or normalized.get("original_title")):
            raise JavDBProtocolError()
        return normalized

    def _search_host(self, host: str, code: str, deadline=None) -> JavDBOutcome:
        token = self._get_token(host, deadline=deadline)
        for auth_attempt in range(2):
            try:
                # Review J-5: the exact number is not always on page 1;
                # page 1 alone used to produce a false NOT_FOUND (a
                # strong outcome — it triggers the filename fallback
                # for 30 days). Page a few pages deep, stopping at the
                # first empty page or the total search budget.
                hit = None
                for page in range(1, self.SEARCH_MAX_PAGES + 1):
                    data = self._request_with_retry(
                        host,
                        "GET",
                        "/api/v2/search",
                        token=token,
                        params={"q": code, "page": str(page)},
                        deadline=deadline,
                    )
                    movies = data.get("movies")
                    if not isinstance(movies, list):
                        raise JavDBProtocolError()
                    for movie in movies:
                        if not isinstance(movie, dict) or not isinstance(movie.get("number"), str):
                            raise JavDBProtocolError()
                        if movie["number"].upper() == code.upper():
                            hit = movie
                            break
                    if hit is not None or not movies:
                        break
                if hit is None:
                    return JavDBOutcome(JavDBOutcomeKind.NOT_FOUND)
                movie_id = hit.get("id")
                if isinstance(movie_id, bool) or not isinstance(movie_id, (int, str)):
                    raise JavDBProtocolError()
                movie_id = str(movie_id).strip()
                if not movie_id:
                    raise JavDBProtocolError()
                detail = self._request_with_retry(
                    host,
                    "GET",
                    "/api/v4/movies/" + quote(movie_id, safe=""),
                    token=token,
                    deadline=deadline,
                )
                if "movie" in detail:
                    detail_movie = detail.get("movie")
                    if not isinstance(detail_movie, dict):
                        raise JavDBProtocolError()
                else:
                    detail_movie = detail
                return JavDBOutcome(
                    JavDBOutcomeKind.FOUND,
                    self._require_movie_identity(
                        self._normalize_movie(detail_movie)),
                )
            except JavDBAuthError:
                if auth_attempt:
                    raise
                token = self._get_token(host, force=True, deadline=deadline)
        raise JavDBAuthError()

    def search(self, code: str) -> JavDBOutcome:
        """Search an exact catalogue number; empty valid results are NOT_FOUND.

        The plugin's canonical FC2 form is FC2-PPV-<digits>, but JavDB
        stores those numbers WITHOUT the PPV segment (FC2-<digits>):
        querying the canonical form returns zero results and the exact
        match below never fires, so every FC2 title was misjudged as
        NOT_FOUND. The translation happens here and only here — the
        search parameter and the result comparison share the same
        ``query`` string — while folders, the ledger and the NFO keep
        the plugin's canonical shape."""
        if not isinstance(code, str) or not code.strip():
            raise JavDBProtocolError()
        code = code.strip()
        query = re.sub(r"(?i)^FC2[- ]?PPV[- ]?(\d{5,7})$", r"FC2-\1", code)
        deadline = float(self.clock()) + self.SEARCH_DEADLINE_SECONDS
        preferred = self._jdb_host(deadline=deadline)
        start = self.HOSTS.index(preferred)
        candidates: Sequence[str] = self.HOSTS[start:] + self.HOSTS[:start]
        last_error: Optional[JavDBError] = None
        for host in candidates:
            if float(self.clock()) > deadline:
                raise JavDBNetworkError()
            try:
                outcome = self._search_host(host, query, deadline=deadline)
            except JavDBRedirectError:
                raise
            except JavDBAuthError:
                # A bad/expired token is the only condition that triggers login refresh.
                raise
            except JavDBRateLimitError:
                raise
            except (JavDBNetworkError, JavDBProtocolError) as exc:
                self._invalidate_host(host)
                last_error = exc
                continue
            self._set_host(host)
            return outcome
        if last_error is not None:
            raise last_error
        raise JavDBNetworkError()

    def _rotate(self, call):
        """Run ``call(host)`` with search()'s host discipline:
        deadline-bounded, network/protocol failures rotate to the
        next host, auth and rate-limit failures propagate at once."""
        deadline = float(self.clock()) + self.SEARCH_DEADLINE_SECONDS
        preferred = self._jdb_host(deadline=deadline)
        start = self.HOSTS.index(preferred)
        candidates: Sequence[str] = self.HOSTS[start:] + self.HOSTS[:start]
        last_error: Optional[JavDBError] = None
        for host in candidates:
            if float(self.clock()) > deadline:
                raise JavDBNetworkError()
            try:
                result = call(host, deadline)
            except JavDBRedirectError:
                raise
            except (JavDBAuthError, JavDBRateLimitError):
                raise
            except (JavDBNetworkError, JavDBProtocolError) as exc:
                self._invalidate_host(host)
                last_error = exc
                continue
            self._set_host(host)
            return result
        if last_error is not None:
            raise last_error
        raise JavDBNetworkError()

    def _authed_get(self, host: str, path: str,
                    params: Mapping[str, Any], deadline=None) -> Dict[str, Any]:
        """One authenticated GET; a stale token earns exactly one
        forced re-login, mirroring _search_host's auth discipline."""
        token = self._get_token(host, deadline=deadline)
        for auth_attempt in range(2):
            try:
                return self._request_with_retry(
                    host, "GET", path, token=token, params=params,
                    deadline=deadline)
            except JavDBAuthError:
                if auth_attempt:
                    raise
                token = self._get_token(host, force=True, deadline=deadline)
        raise JavDBAuthError()

    def search_actors(self, name: str) -> list:
        """Actor search (GET /api/v2/search?type=actor); returns the
        raw actor entries, the same shape the service route passes
        through from javdb-cli. Direct-route parity for the actor
        avatar / filmography lookups (v0.9.85)."""
        if not isinstance(name, str) or not name.strip():
            raise JavDBProtocolError()
        name = name.strip()

        def call(host: str, deadline=None) -> list:
            data = self._authed_get(
                host, "/api/v2/search",
                {"q": name, "type": "actor", "page": "1"}, deadline=deadline)
            actors = data.get("actors")
            if not isinstance(actors, list):
                raise JavDBProtocolError()
            return [a for a in actors if isinstance(a, dict)]

        return self._rotate(call)

    def actor_movies(self, actor_id: Any, limit: int = 8) -> list:
        """An actor's hit-sorted filmography (GET /api/v1/movies/tags
        with the entity filter ``0:a:<id>`` — zone censored, entity
        letter a, the encoding javdb-cli's actor command uses).
        Returns the raw movie entries."""
        actor_id = str(actor_id or "").strip()
        if not actor_id:
            raise JavDBProtocolError()
        params = {"filter_by": "0:a:" + actor_id, "filter_by_tags": "",
                  "sort_by": "hit", "order_by": "desc",
                  "page": "1", "limit": str(max(1, int(limit)))}

        def call(host: str, deadline=None) -> list:
            data = self._authed_get(host, "/api/v1/movies/tags", params,
                                    deadline=deadline)
            movies = data.get("movies")
            if not isinstance(movies, list):
                raise JavDBProtocolError()
            return [m for m in movies if isinstance(m, dict)]

        return self._rotate(call)
def _videos_count(entry) -> int:
    """Best-effort non-negative video count (review J-7).

    The raw field has arrived as ints, numeric strings and float
    strings; an unparseable value counts as 0 instead of crashing
    the whole avatar flow with a bare ValueError.
    """
    value = entry.get("videos_count")
    if isinstance(value, bool) or value is None:
        return 0
    try:
        return max(int(value), 0)
    except (TypeError, ValueError):
        pass
    try:
        return max(int(float(str(value))), 0)
    except (TypeError, ValueError):
        return 0


def _actor_name_fields(entry):
    return (str(entry.get("name") or "").strip(),
            str(entry.get("name_zht") or "").strip(),
            str(entry.get("other_name") or "").strip())


def _actor_pool(entries, name):
    """Pool rule shared by the actor pickers: exact-name entries
    first; with no exact hit, only entries carrying at least a
    weak name relation (the wanted name inside a name field, or a
    name field inside the wanted name) may pool. The whole fuzzy
    result set used to be eligible, so the most prolific
    near-namesake could win and put the wrong face on a poster
    (review jian-1); no relation at all now returns an empty pool
    and the pickers give up with None."""
    wanted = str(name or "").strip()
    if not wanted:
        return []
    named = [a for a in entries if wanted in _actor_name_fields(a)]
    if named:
        return named
    # Weak evidence: substring relation, or a strong character
    # overlap — the common case is a simplified/traditional
    # variant of the same name (大桥未久 vs 大橋未久 shares 3 of
    # 4 characters), which no substring test can see.
    from collections import Counter
    wanted_chars = Counter(wanted)
    threshold = max(2, -(-len(wanted) * 3 // 5))

    def weak(field):
        if not field:
            return False
        if wanted in field or field in wanted:
            return True
        shared = sum((wanted_chars & Counter(field)).values())
        return shared >= threshold

    return [a for a in entries
            if any(weak(field) for field in _actor_name_fields(a))]


def pick_actor_avatar(actors, name):
    """Pick an actor's avatar URL from a service actor-search result.

    The service's actor search is itself name-scoped, and one person
    comes back as several entries (simplified/traditional name
    variants, sub-entries). The pool comes from _actor_pool (exact
    name first, weak name relation second, unrelated entries
    never); the entry with the most videos is the person's main
    entry. Returns None when no entry carries an avatar.
    """
    candidates = [a for a in (actors or [])
                  if isinstance(a, dict) and a.get("avatar_url")]
    if not candidates:
        return None
    pool = _actor_pool(candidates, name)
    if not pool:
        return None
    best = max(pool, key=_videos_count)
    return best["avatar_url"]


def pick_actor_id(actors, name):
    """Resolve an actor-search result to the person's entity id.

    Same pool rule as pick_actor_avatar (see _actor_pool):
    exact-name entries first, weak-evidence entries second,
    unrelated entries never; the entry with the most videos is
    the main entry.
    Returns None when no entry carries an id.
    """
    entries = [a for a in (actors or [])
               if isinstance(a, dict)
               and a.get("id") is not None and str(a.get("id")).strip()]
    if not entries:
        return None
    pool = _actor_pool(entries, name)
    if not pool:
        return None
    best = max(pool, key=_videos_count)
    return str(best["id"]).strip()
