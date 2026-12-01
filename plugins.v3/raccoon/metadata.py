"""Bounded cover fetching and a recoverable movie.nfo/folder.jpg transaction.

Integration deliberately permits only javdb.com, jdbstatic.com, javdbstatic.com,
spfcas.com (the JavDB App image CDN), dmm.co.jp (DMM/FANZA's image hosts, for
the ready-made poster and jacket fetches), aventertainments.com (the US
retailer's image CDN, for export-line jackets DMM never carried) and their
dot-delimited subdomains,
not the unrelated JavDB API mirror hosts. App-CDN bodies arrive XOR-wrapped and are
unwrapped by _decode_app_image before the usual signature check.
The requester must be a trusted requests.request-like callable, respecting TLS,
streaming and allow_redirects=False. DNS is checked before each hop. On the
direct path (no proxy), callers should pass transport="pinned": the connection
is then made to a DNS answer validated in this module, with TLS still verified
against the real host name, so a rebinding between check and connect cannot
redirect the fetch. On the proxied path the proxy resolves DNS itself; only
caller-trusted proxies may be used there.

Filesystem callers must validate ancestor components and serialize writers in
an existing, caller-controlled directory. Files and journals are fsynced, and
so are directory entries on POSIX. Python has no portable directory fsync on
Windows, so power-loss durability there is limited by the filesystem. No file
is ever opened for in-place rewriting. Pre-journal crashes can leave harmless,
unreferenced staging files; these are not guessed at or automatically removed.
"""

import ipaddress
import re
import socket
from urllib.parse import urljoin, urlsplit, urlunsplit


COVER_DOMAINS = ("javdb.com", "jdbstatic.com", "javdbstatic.com", "spfcas.com",
                 "dmm.co.jp", "aventertainments.com")
MAX_IMAGE_PIXELS = 50_000_000


def _open_image(data):
    """Open and decode an image under a hard pixel budget.

    Downloaded bytes are capped (8MB), but a small file can declare
    — and decode to — hundreds of megapixels; without a budget a
    crafted cover from an untrusted image host can OOM the host
    process (review 2026-11-30 J-4). The declared size is checked
    before load() so oversized images are refused before the memory
    is allocated. The budget is enforced by that local check alone:
    this module deliberately does NOT write PIL's process-global
    MAX_IMAGE_PIXELS (review P1-7) — a plugin must not retune the
    host process for every other consumer; a stricter host-side
    setting still applies on top, as it always did.
    """
    import io

    from PIL import Image

    image = Image.open(io.BytesIO(data))
    width, height = image.size
    if width * height > MAX_IMAGE_PIXELS:
        image.close()
        raise ValueError("image exceeds the pixel budget")
    image.load()
    return image


class CoverFetchError(ValueError):
    """A cover URL, DNS answer, or HTTP response was not safe to consume.

    ``status`` carries the HTTP status code when the failure *is*
    an origin response (a non-200 status). Callers may treat a
    404 as the origin's deterministic "does not exist" — measured
    2026-12-01: the proxy route's 404s carry the origin's own
    signature (DMM's openresty placeholder JPEG, AVE's IIS 404
    page), so re-asking the same URL over the other route cannot
    change the answer. Transport failures (reset/timeout/DNS) and
    local validation failures leave ``status`` None: those say
    nothing about the URL, and the other route may still reach
    the origin (AVE's direct route fails at transport level where
    the proxy route returns the definitive 404).
    """

    def __init__(self, message="", status=None):
        super().__init__(message)
        self.status = status


class MetadataError(RuntimeError):
    """Metadata state could not be proven safe; retain the journal for review."""


def _public_ip(address):
    ip = ipaddress.ip_address(address)
    if not ip.is_global or any((
        ip.is_loopback, ip.is_private, ip.is_link_local, ip.is_multicast,
        ip.is_reserved, ip.is_unspecified, getattr(ip, "is_site_local", False),
    )):
        return False
    # Transition tunnels can conceal a non-public IPv4 destination.
    if getattr(ip, "sixtofour", None) is not None or getattr(ip, "teredo", None) is not None:
        return False
    mapped = getattr(ip, "ipv4_mapped", None)
    return mapped is None or _public_ip(str(mapped))


def _validated_cover_url(url, resolver):
    """Validate a cover URL and its DNS answers.

    Returns ``(normalized_url, host, addresses)`` — the addresses are
    the exact IPs that passed the public-IP check, so a pinned
    transport can connect to one of them without re-resolving.
    """
    if not isinstance(url, str) or not url or "\\" in url or "#" in url or any(
        ord(ch) <= 32 or ord(ch) == 127 for ch in url
    ):
        raise CoverFetchError("Invalid cover URL")
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        if (
            parts.scheme != "https" or parts.username is not None
            or parts.password is not None or parts.port not in (None, 443)
            or parts.netloc.lower() not in (host, host + ":443")
            or len(host) > 253
            or not all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
                       for label in host.split("."))
            or not any(host == base or host.endswith("." + base) for base in COVER_DOMAINS)
        ):
            raise CoverFetchError("Cover host or scheme is not allowed")
    except ValueError:
        raise CoverFetchError("Invalid or disallowed cover URL") from None

    try:
        answers = list(resolver(host, 443, type=socket.SOCK_STREAM))
        if not answers:
            raise ValueError("No addresses")
        for family, _kind, _protocol, _canonical, address in answers:
            if family not in (socket.AF_INET, socket.AF_INET6):
                raise ValueError("Unknown address family")
            if not isinstance(address[0], str) or "%" in address[0] or address[1] != 443:
                raise ValueError("Invalid address")
            if family == socket.AF_INET6 and len(address) > 3 and address[3]:
                raise ValueError("Scoped address")
            ip = ipaddress.ip_address(address[0])
            if ip.version != (4 if family == socket.AF_INET else 6) or not _public_ip(str(ip)):
                raise ValueError("Non-public address")
    except Exception:
        raise CoverFetchError("Cover DNS did not resolve exclusively to public IPs") from None
    addresses = [answer[4][0] for answer in answers]
    return (urlunsplit(("https", host, parts.path or "/", parts.query, "")),
            host, addresses)


def _cover_url(url, resolver):
    return _validated_cover_url(url, resolver)[0]


class _PinnedResponse:
    """The requests-like surface safe_fetch_cover consumes, backed by
    a body buffered under the caller's byte cap."""

    history = ()

    def __init__(self, status, headers, body, connection):
        self.status_code = status
        self.headers = headers
        self._body = body
        self._connection = connection

    def iter_content(self, chunk_size=8192):
        for index in range(0, len(self._body), chunk_size):
            yield self._body[index:index + chunk_size]

    def close(self):
        try:
            self._connection.close()
        except Exception:
            pass


def _open_tls_connection(address, host, connect_timeout, read_timeout):
    """Connect to ``address`` and wrap TLS for ``host`` (SNI + cert
    verification use the host name, never the IP). Split out so tests
    can substitute the transport."""
    import http.client
    import ssl

    raw = socket.create_connection((address, 443), timeout=connect_timeout)
    context = ssl.create_default_context()
    try:
        sock = context.wrap_socket(raw, server_hostname=host)
    except Exception:
        # A failed handshake must not leak the raw socket (review
        # P1-7): close it before the error propagates to the
        # caller's per-address retry.
        try:
            raw.close()
        except Exception:
            pass
        raise
    sock.settimeout(read_timeout)
    connection = http.client.HTTPSConnection(host, timeout=read_timeout)
    connection.sock = sock
    return connection


def _pinned_get(url, host, addresses, timeout, max_bytes):
    """One HTTPS GET pinned to a pre-validated DNS answer.

    Closes the check/connect rebinding window on the direct path
    (review 2026-11-30 J-3): the socket connects to an IP this
    module already approved, while TLS still authenticates the real
    host name. The body is read under the byte cap before the
    response shim is handed to the caller's usual checks.
    """
    parts = urlsplit(url)
    path = parts.path or "/"
    if parts.query:
        path += "?" + parts.query
    connect_timeout, read_timeout = timeout
    for address in addresses:
        connection = None
        try:
            connection = _open_tls_connection(
                address, host, connect_timeout, read_timeout)
            connection.request("GET", path, headers={
                "User-Agent": "Mozilla/5.0",
                "Accept": "image/jpeg,image/png,image/gif,image/webp",
                "Host": host,
            })
            response = connection.getresponse()
            body = response.read(max_bytes + 1)
            return _PinnedResponse(
                response.status, dict(response.getheaders()), body,
                connection)
        except Exception:
            if connection is not None:
                try:
                    connection.close()
                except Exception:
                    pass
    raise CoverFetchError("Cover request failed")


def _header(response, name):
    for key, value in response.headers.items():
        if str(key).lower() == name.lower():
            return str(value)
    return None


def _image_matches(content, media_type):
    return (
        media_type == "image/jpeg" and content.startswith(b"\xff\xd8\xff")
        or media_type == "image/png" and content.startswith(b"\x89PNG\r\n\x1a\n")
        or media_type == "image/gif" and content[:6] in (b"GIF87a", b"GIF89a")
        or media_type == "image/webp" and content[:4] == b"RIFF" and content[8:12] == b"WEBP"
    )


def _sniff_media_type(content):
    for media_type in ("image/jpeg", "image/png", "image/gif", "image/webp"):
        if _image_matches(content, media_type):
            return media_type
    return None


def _xor_bytes(data, key):
    """XOR a whole buffer with one byte, via a single big-int pass."""
    if not data:
        return b""
    stream = bytes([key]) * len(data)
    return (int.from_bytes(data, "little")
            ^ int.from_bytes(stream, "little")).to_bytes(len(data), "little")


def _fully_decodable(content):
    """True when PIL can decode the whole image, not just its header."""
    try:
        with _open_image(content) as image:
            image.load()
        return True
    except Exception:
        return False


def _decode_app_image(content):
    """Unwrap a JavDB App image-CDN body (tp.spfcas.com), or return None.

    The App CDN serves images XOR-wrapped: either the first byte is the XOR
    key for the remaining bytes, or the stream is XORed with 0x7f (possibly
    after a short prefix). A candidate wins only when its signature sniffs
    as an image AND the whole body actually decodes (review J-10: magic
    bytes alone used to let truncated, undecodable bodies through).
    Candidates are produced lazily so at most one unwrapped copy exists
    at a time. Wrapping scheme as implemented by open-source JavDB App
    clients (Peach, MDCx) and verified against a live cover on 2026-11-26.
    """
    if not content:
        return None

    def candidates():
        yield _xor_bytes(content[1:], content[0])
        for skip in (0, 1, 2):
            yield _xor_bytes(content[skip:], 0x7F)

    for candidate in candidates():
        if _sniff_media_type(candidate) is not None \
                and _fully_decodable(candidate):
            return candidate
    return None


def safe_fetch_cover(url, requester, proxies=None, resolver=socket.getaddrinfo,
                     max_bytes=8 * 1024 * 1024, transport=None) -> bytes:
    """GET an allowlisted HTTPS image with at most three validated redirects.

    ``requester(method, url, **kwargs)`` returns a requests-like response with
    status_code, headers, iter_content(chunk_size=...), and close(). JPEG, PNG,
    GIF and WebP require matching MIME and magic (not a full image decode).
    All responses are closed; decoded streamed bytes are capped even without a
    Content-Length. Failures raise CoverFetchError without including the URL;
    a failure that is an origin non-200 response carries its status code on
    the error (see CoverFetchError), on both the requester and pinned paths.
    No I/O occurs until this function is called; tests can inject DNS and HTTP.

    ``transport="pinned"`` (direct path only, no proxies) connects to the
    DNS answer validated for each hop instead of letting the requester
    re-resolve the host name — see _pinned_get.
    """
    if type(max_bytes) is not int or max_bytes <= 0:
        raise ValueError("max_bytes must be a positive integer")
    if transport not in (None, "pinned"):
        raise ValueError("unknown cover transport")
    if transport == "pinned" and proxies:
        raise ValueError("pinned transport cannot be combined with proxies")
    for redirects in range(4):
        url, host, addresses = _validated_cover_url(url, resolver)
        try:
            if transport == "pinned":
                response = _pinned_get(url, host, addresses, (5, 20), max_bytes)
            else:
                response = requester(
                    "GET", url, proxies=proxies, timeout=(5, 20), stream=True,
                    allow_redirects=False,
                    headers={"User-Agent": "Mozilla/5.0", "Accept": "image/jpeg,image/png,image/gif,image/webp"},
                )
        except CoverFetchError:
            raise
        except Exception:
            raise CoverFetchError("Cover request failed") from None
        try:
            if getattr(response, "history", ()):
                raise CoverFetchError("Requester followed redirects unexpectedly")
            status = int(response.status_code)
            if status in (301, 302, 303, 307, 308):
                location = _header(response, "Location")
                if redirects == 3 or not location:
                    raise CoverFetchError("Cover redirect limit or missing location")
                # Validate Location itself: urljoin can discard whitespace/controls.
                if "\\" in location or "#" in location or any(
                    ord(ch) <= 32 or ord(ch) == 127 for ch in location
                ):
                    raise CoverFetchError("Invalid cover redirect")
                url = urljoin(url, location)
                continue
            if status != 200:
                raise CoverFetchError("Unexpected cover HTTP status",
                                      status=status)
            media_type = (_header(response, "Content-Type") or "").split(";", 1)[0].strip().lower()
            host = urlsplit(url).hostname or ""
            app_cdn = host == "spfcas.com" or host.endswith(".spfcas.com")
            # The app CDN serves some covers with no Content-Type header at
            # all; treat that like octet-stream for its hosts only. The body
            # still has to pass the decode + signature validation below.
            if media_type not in ("image/jpeg", "image/png", "image/gif", "image/webp") and not (
                app_cdn and media_type in ("", "binary/octet-stream", "application/octet-stream")
            ):
                raise CoverFetchError("Unsupported cover content type")
            length = _header(response, "Content-Length")
            if length is not None and (not re.fullmatch(r"[0-9]+", length) or int(length) > max_bytes):
                raise CoverFetchError("Invalid or oversized cover Content-Length")
            body = bytearray()
            for chunk in response.iter_content(chunk_size=min(64 * 1024, max_bytes + 1)):
                if not isinstance(chunk, bytes):
                    raise CoverFetchError("Invalid cover stream")
                if len(body) + len(chunk) > max_bytes:
                    raise CoverFetchError("Cover exceeds size limit")
                body.extend(chunk)
            content = bytes(body)
            if app_cdn and _sniff_media_type(content) is None:
                decoded = _decode_app_image(content)
                if decoded is None:
                    raise CoverFetchError("Cover signature does not match its content type")
                content = decoded
            elif not app_cdn and not _image_matches(content, media_type):
                raise CoverFetchError("Cover signature does not match its content type")
            elif app_cdn and media_type in ("image/jpeg", "image/png", "image/gif", "image/webp") \
                    and not _image_matches(content, media_type):
                raise CoverFetchError("Cover signature does not match its content type")
            return content
        except CoverFetchError:
            raise
        except Exception:
            raise CoverFetchError("Invalid or interrupted cover response") from None
        finally:
            # A close() failure must never mask a body already read
            # successfully (review J-17).
            try:
                response.close()
            except Exception:
                pass
    raise CoverFetchError("Cover redirect limit exceeded")


def _front_panel(image, left):
    """Crop the front panel at `left`, removing any fold shadow.

    A scanned jacket bends at the fold, so the front panel's first
    columns are often darkened by a smooth shadow that sits on top of
    the artwork. Cropping deeper would cut artwork; instead the shadow
    is lifted back out. It counts as shadow only when the edge columns
    are depressed at both the median and the 80th percentile — localised
    dark artwork (hair, furniture) depresses low percentiles only and
    is left untouched. The first 3 columns (the crease line itself,
    which carries no print) are dropped when a shadow is present, and
    the next 12 are brightened by their measured deficit, fading out.
    """
    from PIL import Image

    # The gain loop below writes 3 bytes per pixel; never let a
    # non-RGB input silently corrupt that arithmetic (review J-19).
    if image.mode != "RGB":
        image = image.convert("RGB")
    width, height = image.size
    gray = image.convert("L").tobytes()
    # Sort each needed column once (review J-19): col_pct used to
    # re-sort the whole column on every call.
    _sorted_columns = {}

    def col_pct(x, q):
        column = _sorted_columns.get(x)
        if column is None:
            column = sorted(gray[y * width + x] for y in range(height))
            _sorted_columns[x] = column
        return column[min(height - 1, int(q * height))]

    def median(values):
        ordered = sorted(values)
        return ordered[len(ordered) // 2]

    settled_range = range(left + 14, min(width, left + 28))
    if len(settled_range) < 4 or left + 3 >= width:
        return image.crop((left, 0, width, height))
    settled50 = median([col_pct(x, 0.5) for x in settled_range])
    settled80 = median([col_pct(x, 0.8) for x in settled_range])
    edge50 = sum(col_pct(x, 0.5) for x in range(left, left + 3)) / 3
    edge80 = sum(col_pct(x, 0.8) for x in range(left, left + 3)) / 3
    shadow = (edge50 > 0 and edge80 > 0
              and min(settled50 / edge50, settled80 / edge80) >= 1.25)
    if not shadow:
        return image.crop((left, 0, width, height))

    start = left + 3
    front = image.crop((start, 0, width, height))
    front_width = front.size[0]
    raw = bytearray(front.tobytes())
    for x in range(min(12, front_width)):
        p50 = col_pct(start + x, 0.5)
        if p50 <= 0:
            continue
        factor = min(max(settled50 / p50, 1.0), 1.7)
        gain = 1.0 + (factor - 1.0) * (1.0 - (x / 12) ** 2)
        if gain <= 1.0:
            continue
        for y in range(height):
            base = (y * front_width + x) * 3
            for ch in range(3):
                raw[base + ch] = min(255, int(raw[base + ch] * gain))
    return Image.frombytes("RGB", (front_width, height), bytes(raw))


_AMATEUR_LABELS = {"SIRO", "GANA", "ARA", "MIUM", "LUXU"}


def poster_anchor(code):
    """Crop anchor for a catalogue number: "right" or "center".

    Standard label jackets carry the front cover on the right of a
    back+spine+front layout, so the fixed crop anchors right. FC2 and
    amateur-label covers (SIRO/GANA/ARA/MIUM/LUXU, incl. the 259LUXU
    and 200GANA forms) are centre-composed with no spine structure —
    AVHelper's cropper centre-crops those, and so does this one.
    """
    text = str(code or "").strip().upper()
    if text.startswith("FC2"):
        return "center"
    match = re.match(r"^\d*([A-Z]+)", text)
    if match and match.group(1) in _AMATEUR_LABELS:
        return "center"
    return "right"


_DMM_CODE_RE = re.compile(r"^([A-Z]{2,})-(\d{1,5})$")
_DMM_EXCLUDED_LABELS = {"HEYZO", "FC2"}


def dmm_cid(code):
    """Map a catalogue number to its DMM content id, or None.

    DMM/FANZA addresses every title by a lowercase, hyphen-less,
    zero-padded id (SONE-560 -> sone00560, MIDA-039 -> mida00039).
    Only plain LETTERS-NUMBERS codes map this way; FC2, HEYZO and the
    digit-prefixed amateur forms (259LUXU-…) live under different
    schemes and return None, so callers simply skip the DMM route.
    """
    text = str(code or "").strip().upper()
    match = _DMM_CODE_RE.match(text)
    if not match or match.group(1) in _DMM_EXCLUDED_LABELS:
        return None
    return match.group(1).lower() + match.group(2).zfill(5)


def dmm_cid_candidates(code):
    """All DMM content ids worth trying for a catalogue number, in
    order: the canonical padded id, SOD's digital-line "1"-prefixed
    id (1start00471, 1stars00979 — SOD labels publish their FANZA
    versions under it), and the depadded variant some screenshot
    assets use. Empty when the code has no DMM mapping."""
    cid = dmm_cid(code)
    if not cid:
        return []
    letters = "".join(ch for ch in cid if ch.isalpha())
    digits = cid[len(letters):]
    candidates = [cid, "1" + cid]
    depadded = letters + str(int(digits))
    if depadded != cid:
        candidates.append(depadded)
    return candidates


def dmm_image_url(cid, kind):
    """awsimgsrc URL of a DMM image; kind is "ps" (portrait poster)
    or "pl" (full landscape jacket). The pics.dmm.co.jp host serves
    only a 147x200 thumbnail for ps, while awsimgsrc serves the same
    assets at full resolution (posters up to ~1500x2184)."""
    # Review J-18: never interpolate an unvalidated slug into a URL
    # path — a cid containing /, .., ? or # would rewrite the request.
    if kind not in ("ps", "pl") or not isinstance(cid, str) \
            or not re.fullmatch(r"[a-z0-9_]+", cid):
        raise ValueError("invalid DMM cid or image kind")
    return (f"https://awsimgsrc.dmm.co.jp/pics_dig/digital/video/"
            f"{cid}/{cid}{kind}.jpg")


AVE_IMAGE_HOSTS = ("imgs02", "imgs01")


def ave_bigcover_urls(code):
    """Candidate AVEntertainments 'bigcover' jacket URLs for a number.

    AVEntertainments is the US retailer for the uncensored export
    lines (S Model, LaForet, Catwalk Poison, KIRARI …) that FANZA
    never carried, so its catalogue holds full jackets for older
    titles no Japanese source indexes. The bigcover URL is a pure
    function of the catalogue number — 'dvd1' + the lowercased
    number — verified against SMBD-115 and LAFBD-41 (1280px-wide
    jackets, 2026-11-29). Wrong guesses answer 404 and simply fall
    through to the next source.
    """
    if not code:
        return []
    slug = str(code).strip().lower()
    # Review J-18: the slug goes straight into a URL path; anything
    # outside the catalogue-number alphabet is not a number at all.
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", slug):
        return []
    return [f"https://{host}.aventertainments.com/new/bigcover/"
            f"dvd1{slug}.webp" for host in AVE_IMAGE_HOSTS]


def parse_ave_detail(html_text):
    """Parse an AVEntertainments DVD detail page into a meta dict.

    The page carries the whole record in one labelled block —
    商品番号 / 主演女優 / スタジオ / シリーズ / カテゴリ / 発売日 /
    収録時間 — with the synopsis paragraph right before it and the
    product title in <title>. Returns None when no product code is
    present (bot wall, error page). The caller must check the
    parsed code against the requested number: other pages can carry
    other titles' blocks.
    """
    if not html_text:
        return None
    from html import unescape

    title = ""
    title_match = re.search(r"<title>(.*?)</title>", html_text,
                            re.IGNORECASE | re.DOTALL)
    if title_match:
        title = unescape(title_match.group(1)).split("|")[0].strip()
        title = re.sub(r"\s*[（(][^（）()]*版[）)]\s*$", "", title).strip()
    body = re.sub(r"<script.*?</script>|<style.*?</style>", " ",
                  html_text, flags=re.IGNORECASE | re.DOTALL)
    body = re.sub(r"<[^>]+>", "\n", body)
    lines = [line.strip() for line in unescape(body).splitlines()]
    lines = [line for line in lines if line]

    def value_after(label):
        for index, line in enumerate(lines):
            if line == label and index + 1 < len(lines):
                return lines[index + 1]
        return ""

    code = value_after("商品番号")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*", code or ""):
        return None
    meta = {"code": code.upper(), "title": title}
    actors = value_after("主演女優")
    if actors:
        meta["actors"] = [name.strip() for name in
                          re.split(r"[、,，/]", actors) if name.strip()]
    maker = value_after("スタジオ")
    if maker:
        meta["maker"] = maker
    series = value_after("シリーズ")
    if series:
        meta["series"] = series
    date_match = re.search(r"(\d{1,2})/(\d{1,2})/(\d{4})",
                           value_after("発売日") or "")
    if date_match:
        month, day, year = (int(part) for part in date_match.groups())
        # Review J-13: validate the calendar date — the page's
        # 13/40/2024 used to flow straight into the NFO as 2024-13-40.
        try:
            import datetime

            datetime.date(year, month, day)
            meta["date"] = f"{year:04d}-{month:02d}-{day:02d}"
        except ValueError:
            pass
    duration_match = re.search(r"(\d+)\s*Min",
                               value_after("収録時間") or "")
    if duration_match:
        meta["duration"] = int(duration_match.group(1))
    # Tags: the lines between the カテゴリ label and the next field
    # label, minus the retailer's badge lines sharing the block.
    badges = ("サンプル動画", "店長推薦", "ブルーレイ", "DVD", "PPV")
    labels = ("発売日", "収録時間", "主演女優", "スタジオ", "シリーズ",
              "商品番号")
    for index, line in enumerate(lines):
        if line == "カテゴリ":
            tags = []
            for item in lines[index + 1:]:
                if item in labels:
                    break
                if item.startswith("★") or item.startswith(badges):
                    continue
                if "セール" in item or "%OFF" in item.upper():
                    continue  # rotating sale banners, not categories
                tags.append(item)
                if len(tags) >= 16:
                    break
            if tags:
                meta["tags"] = tags
            break
    # Synopsis: the long Japanese paragraph right before the block.
    code_index = next((i for i, line in enumerate(lines)
                       if line == "商品番号"), 0)
    plot = ""
    for line in lines[:code_index]:
        if len(line) >= 80 and any("\u3040" <= ch <= "\u30ff"
                                   for ch in line):
            if len(line) > len(plot):
                plot = line
    if plot:
        meta["plot"] = plot
    return meta


def _decode_size(data):
    try:
        with _open_image(data) as image:
            image.load()
            return image.size
    except Exception:
        return None


def portrait_acceptable(data):
    """Gate for a ready-made portrait poster (javinizer-go's rule):
    decodable, at least 600x800, and portrait with a plausible front
    cover ratio. Placeholder images fail the size gate."""
    size = _decode_size(data)
    if not size:
        return False
    width, height = size
    return (width >= 600 and height >= 800
            and 0.60 <= width / height <= 0.80)


def jacket_acceptable(data):
    """Gate for using a fetched jacket as the crop/backdrop source:
    decodable, landscape, and clearly higher resolution than the
    800px-class covers JavDB serves."""
    size = _decode_size(data)
    if not size:
        return False
    width, height = size
    return width >= 1200 and width > height


# ------------------------------------------------------------------
# Poster geometry parameters (review ban-6). Every value here was
# MEASURED on real covers, not derived from theory — the sample is
# named so a future change re-measures instead of guessing. The
# regression guard is tests/fixtures/posters/ (11 real bigcovers).
POSTER_WINDOW_RATIO = 0.70   # classic poster window width / height
                             # (the DVD front cover's own ratio)
PANEL_STEP_MIN = 120         # min brightness step of a printed panel
                             # edge (LAFBD-41 top strip, 2026-11-29)
PANEL_STEP_TOLERANCE = 35    # post-step level drift still counted as
                             # "held" (LAFBD-41, 2026-11-29)
PANEL_BAND_RATIO = 0.12      # two steps closer than this fraction of
                             # the width are ONE spine band and the
                             # strip abstains (SMBD-115 bottom strip)
PANEL_PRIOR_RATIO = 0.86     # Blu-ray front width/height (148x172mm):
                             # panel-start prior when no step measures
PANEL_RATIO_MIN = 0.66       # whole-panel shippable ratio band
PANEL_RATIO_MAX = 0.97       # (measured wraps, 2026-11-29)
PANEL_LEFT_MIN = 0.48        # whole-panel left edge must sit within
PANEL_LEFT_MAX = 0.56        # this fraction-of-width band
SPINE_MARGIN_MIN = 4         # px of panel margin traded to keep the
                             # spine out at the prior (SMBD-115: 4px)
SPINE_MARGIN_RATIO = 0.008


def face_window(width, height, faces):
    """Choose a poster crop window (x0, x1) that keeps faces whole.

    The window keeps the jacket's full height and is H*0.70 wide (the
    physical front cover's ratio). Faces are first restricted to the
    front panel's zone — centres left of it belong to back-cover
    stills and must not drag the window. When the qualifying faces'
    union fits the window, the window centres on the union; when it
    does not fit but the faces reach the right edge, the window
    widens to that edge (the front panel at its native ratio, faces
    complete, at the cost of a wider-than-standard poster); otherwise
    the window centres on the largest qualifying face. Returns None
    when no face qualifies.
    """
    target = round(height * POSTER_WINDOW_RATIO)
    if target >= width:
        return (0, width)
    zone_left = max(0.45 * width, width - target - 0.10 * width)
    candidates = [f for f in faces if f[0] + f[2] / 2 >= zone_left]
    if not candidates:
        return None
    union_left = min(f[0] for f in candidates)
    union_right = max(f[0] + f[2] for f in candidates)
    if union_right - union_left <= target:
        centre = (union_left + union_right) / 2
        x0 = min(max(round(centre - target / 2), 0), width - target)
        return (x0, x0 + target)
    if union_right >= width - 0.05 * width:
        return (max(0, round(union_left - 0.06 * width)), width)
    largest = max(candidates, key=lambda f: f[2] * f[3])
    centre = largest[0] + largest[2] / 2
    x0 = min(max(round(centre - target / 2), 0), width - target)
    return (x0, x0 + target)


def front_panel_left(image):
    """Locate the front panel's left edge on a wrap-style jacket.

    US/export wraps (the AVEntertainments bigcovers are the known
    case) lay out back cover | spine | front cover, and the front
    panel is WIDER than the classic 0.70 poster window: a Blu-ray
    front is 148x172mm (ratio 0.86) against a DVD front's 0.70.
    Any fixed window centred on the face slides off the panel and
    clips the cover's own artwork — LAFBD-41 lost its logo's left
    edge and half the cast name; SMBD-115 kept a spine sliver and
    lost the front's right side. So the panel is located BEFORE
    any windowing, in two layers:

    1. A strong brightness step in the top or bottom strip. The
       spine is a designed band, and its boundary with the front
       panel is a hard printed edge in at least one strip on every
       wrap measured (LAFBD-41's top step lands within 4px of the
       true edge). A step found this way is *confident*: callers
       may ship the panel at its native ratio.
    2. Otherwise the physical prior: panel starts at
       width - 0.86*height, clamped to the wrap zone. Not proof,
       only a bound — callers use it to keep windows from sliding
       off the panel, never to ship the panel itself (a DVD wrap's
       narrower front would make the prior include its spine).

    Returns (left, confident), or None for non-wrap images
    (narrower than 1000px or ratio below 1.4), where legacy
    windowing stays untouched.
    """
    width, height = image.size
    if width < 1000 or width / height < 1.4:
        return None
    gray = image.convert("L").tobytes()

    def strip_profile(top):
        strip_h = max(24, height // 14)
        y0 = 4 if top else height - 4 - strip_h
        rows = list(range(y0, min(height, y0 + strip_h), 2))
        return [sum(gray[y * width + x] for y in rows) / len(rows)
                for x in range(width)]

    def strongest_step(profile):
        hold = max(16, int(0.05 * width))
        candidates = []
        for x in range(int(0.44 * width), int(0.60 * width)):
            before = sum(profile[x - 10:x - 2]) / 8
            after = sum(profile[x + 2:x + 10]) / 8
            step = abs(after - before)
            if step < PANEL_STEP_MIN:
                continue
            held = sum(profile[x + 2:x + 2 + hold]) / hold
            if abs(held - after) > PANEL_STEP_TOLERANCE:
                continue
            candidates.append((x, step))
        if not candidates:
            return None
        groups = [[candidates[0]]]
        for cand in candidates[1:]:
            if cand[0] - groups[-1][-1][0] <= 6:
                groups[-1].append(cand)
            else:
                groups.append([cand])
        reps = [max(group, key=lambda c: c[1]) for group in groups]
        # A lone step is a panel edge. Two strong steps within a
        # spine's width of each other are a BAND (the back|spine
        # step and the spine|front step seen together, as on
        # SMBD-115's bottom strip): neither side can be trusted,
        # so the strip abstains and the prior decides.
        isolated = [rep for rep in reps
                    if all(other is rep
                           or abs(other[0] - rep[0]) > int(PANEL_BAND_RATIO * width)
                           for other in reps)]
        if not isolated:
            return None
        return max(isolated, key=lambda c: c[1])[0]

    for top in (True, False):
        edge = strongest_step(strip_profile(top))
        if edge is not None:
            return edge, True
    prior = width - round(PANEL_PRIOR_RATIO * height)
    return min(max(prior, int(0.44 * width)),
               int(0.60 * width)), False


def _poster_verified(data, kind="panel"):
    """Cheap post-crop checks (the report's Step 6): the output must
    decode and land in the accepted ratio band. The widened face
    escape is allowed up to 0.95 — faces complete beats ratio."""
    size = _decode_size(data)
    if not size:
        return False
    width, height = size
    ratio = width / height
    if kind == "face-wide":
        return 0.50 <= ratio <= 0.95
    if kind == "wrap":
        return 0.64 <= ratio <= 0.99
    return 0.66 <= ratio <= 0.75


def _window_poster(rgb, data, code, faces):
    """The classic poster windowing sequence on an image whose left
    edge is a safe origin (a whole jacket, or a located front
    panel): face window, then the FC2/amateur centre crop, then
    the right-anchored panel crop with the fold shadow lifted.
    Every crop is verified before it ships; any failure returns
    the untouched bytes. Shared by build_poster and
    _build_poster_inside (review ban-6) — the sequence exists
    exactly once."""
    import io

    width, height = rgb.size
    target = round(height * POSTER_WINDOW_RATIO)
    if faces:
        window = face_window(width, height, faces)
        if window is not None:
            x0, x1 = window
            out = io.BytesIO()
            rgb.crop((x0, 0, x1, height)).save(out, "JPEG", quality=88)
            poster = out.getvalue()
            kind = "face" if x1 - x0 == target else "face-wide"
            if _poster_verified(poster, kind):
                return poster, kind
    if poster_anchor(code) == "center":
        left = max(0, (width - target) // 2)
        out = io.BytesIO()
        rgb.crop((left, 0, left + target, height)).save(
            out, "JPEG", quality=88)
        poster = out.getvalue()
        return (poster, "center") if _poster_verified(poster) \
            else (data, "original")
    left = width - target
    if left <= 0:
        return data, "original"
    out = io.BytesIO()
    _front_panel(rgb, left).save(out, "JPEG", quality=88)
    poster = out.getvalue()
    return (poster, "panel") if _poster_verified(poster) \
        else (data, "original")


def _build_poster_inside(rgb, data, code, faces):
    """Legacy poster windowing confined to a located front panel.

    Same choices as build_poster's wide-image path (the shared
    _window_poster sequence), but every coordinate is
    panel-relative, so no window can slide off the panel onto the
    spine or the back cover. A panel no wider than the classic
    window ships whole (kind "wrap").
    """
    import io

    width, height = rgb.size
    target = round(height * POSTER_WINDOW_RATIO)
    if target >= width:
        out = io.BytesIO()
        rgb.save(out, "JPEG", quality=88)
        poster = out.getvalue()
        return (poster, "wrap") if _poster_verified(poster, "wrap") \
            else (data, "original")
    return _window_poster(rgb, data, code, faces)


def build_poster(data, code=None, faces=None):
    """Build the portrait poster for a cover image.

    Returns ``(poster_bytes, kind)`` where kind records how the
    poster was made: "asis" (input already portrait/narrow — kept
    untouched), "face" / "face-wide" (face-positioned window, see
    face_window), "panel" (right-anchored front panel with the fold
    shadow lifted), "center" (centre crop for FC2/amateur covers),
    "wrap" (a wrap-style jacket whose front panel was located first
    — see front_panel_left — and shipped at its native ratio), or
    "original" (every crop failed verification — the untouched
    bytes, so a bad crop never ships). Callers try the ready-made
    DMM portrait before ever calling this.
    """
    try:
        import io

        with _open_image(data) as image:
            image.load()
            width, height = image.size
            if width <= height:
                return data, "asis"
            rgb = image.convert("RGB")
            ratio = width / height
            target = round(height * POSTER_WINDOW_RATIO)
            if ratio <= 1.2:
                if ratio <= 0.74:
                    return data, "asis"
                left = max(0, (width - target) // 2)
                out = io.BytesIO()
                rgb.crop((left, 0, left + target, height)).save(
                    out, "JPEG", quality=88)
                poster = out.getvalue()
                return (poster, "center") if _poster_verified(poster) \
                    else (data, "original")
            panel = front_panel_left(rgb)
            if panel is not None:
                panel_left, confident = panel
                if not confident:
                    # The prior is a lower bound for the panel's
                    # edge — the spine can run a few pixels past
                    # it (SMBD-115: 4px of spine at the prior).
                    # Trade a sliver of the panel's blank margin
                    # to keep the spine out.
                    panel_left += max(SPINE_MARGIN_MIN,
                                      round(SPINE_MARGIN_RATIO * width))
                panel_width = width - panel_left
                panel_ratio = panel_width / height
                # Ship the panel whole when it is a plausible cover
                # in the measured wrap zone: either the edge was
                # measured (confident step), or the panel is barely
                # wider than the classic window, so any window would
                # only cut designed artwork (logo, cast name) off
                # one side or the other.
                if (PANEL_RATIO_MIN <= panel_ratio <= PANEL_RATIO_MAX
                        and int(PANEL_LEFT_MIN * width) <= panel_left
                        <= int(PANEL_LEFT_MAX * width)
                        and (confident
                             or panel_width <= target * 1.30)):
                    out = io.BytesIO()
                    _front_panel(rgb, panel_left).save(
                        out, "JPEG", quality=88)
                    poster = out.getvalue()
                    if _poster_verified(poster, "wrap"):
                        return poster, "wrap"
                # Not shippable as a whole panel: run the legacy
                # windowing inside the panel only, so no window can
                # slide off it onto the spine or the back cover.
                sub_faces = None
                if faces:
                    sub_faces = [
                        tuple([f[0] - panel_left] + list(f[1:]))
                        for f in faces
                        if f[0] + f[2] / 2 >= panel_left] or None
                panel_rgb = rgb.crop((panel_left, 0, width, height))
                return _build_poster_inside(
                    panel_rgb, data, code, sub_faces)
            return _window_poster(rgb, data, code, faces)
    except Exception:
        return data, "original"
