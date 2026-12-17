"""Bounded cover fetching and a recoverable movie.nfo/folder.jpg transaction.

Integration deliberately permits only javdb.com, jdbstatic.com, javdbstatic.com,
spfcas.com (the JavDB App image CDN), dmm.co.jp (DMM/FANZA's image hosts, for
the ready-made poster and jacket fetches), aventertainments.com (the US
retailer's image CDN, for export-line jackets DMM never carried),
theporndb.net (the backup source's own CDN), avking.xyz (Javrate's image
CDN, for the domestic source's actor avatars), phncdn.com (Pornhub's
image CDN) and flixcdn.com (FapHouse's image CDN) — the last two serve
the western source-site tier's official covers — and mgstage.com
(MGStage's image CDN, for the amateur labels' official posters DMM
never carried; RT17, 2026-12-04) — and their dot-delimited
subdomains,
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
import math
import re
import socket
from urllib.parse import urljoin, urlsplit, urlunsplit


COVER_DOMAINS = ("javdb.com", "jdbstatic.com", "javdbstatic.com", "spfcas.com",
                 "mllsh.com", "dmm.co.jp", "aventertainments.com", "theporndb.net",
                 "avking.xyz", "phncdn.com", "flixcdn.com", "mfcdn.jp",
                 "mgstage.com")
# The JavDB App image CDN's domains. JavDB rotated the CDN from
# spfcas.com to mllsh.com on 2026-12-04 and every cover fetch
# failed the COVER_DOMAINS allowlist for a day before the cause
# was visible (RT27): a new App CDN domain belongs in BOTH lists
# (fetchable at all, and treated as an App CDN body — no/odd
# Content-Type, XOR-wrapped bytes).
APP_CDN_DOMAINS = ("spfcas.com", "mllsh.com")


def _is_app_cdn(host):
    return any(host == base or host.endswith("." + base)
               for base in APP_CDN_DOMAINS)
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
    except CoverFetchError:
        raise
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
    """Unwrap a JavDB App image-CDN body (APP_CDN_DOMAINS), or return None.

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
            app_cdn = _is_app_cdn(host)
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


# MGStage (Prestige's direct-sales platform) is the official
# source for the amateur labels FANZA's catalogue does not carry
# under the plain code forms — SIRO above all (RT17, 2026-12-04:
# every DMM cid candidate for SIRO-1736 answered 404 while the
# official portrait sat on MGStage's CDN). The image URL is a
# pure function of the number: /images/<maker>/<slug>/<num>/
# pf_e_<slug>-<num>.jpg, where <slug> carries the label's numeric
# MGStage prefix (200gana, 259luxu, 261ara; siro has none).
# Maker folders measured from live MGStage URLs (shirouto and
# ara from the platform's own URL scheme, nanpatv from a live
# 200gana-2581 gallery URL, luxutv likewise); labels not in the
# map have no MGStage route and simply fall through.
_MGSTAGE_LABELS = {
    "SIRO": ("shirouto", "siro"),
    "GANA": ("nanpatv", "200gana"),
    "LUXU": ("luxutv", "259luxu"),
    "ARA": ("ara", "261ara"),
}

_MGS_CODE_RE = re.compile(r"^(?:\d+)?([A-Z]+)-(\d+)$")


def mgstage_poster_urls(code):
    """Candidate MGStage official-portrait (pf_e_) URLs for a
    catalogue number, or [] when the label has no MGStage route.

    Accepts both the bare label form (SIRO-1736, GANA-2731) and
    the MGStage-prefixed form (200GANA-2581, 259LUXU-1234): the
    letter part selects the label, the digits address the title.
    The slug goes into a URL path, so anything outside the
    catalogue-number alphabet yields no candidates (review J-18).
    """
    text = str(code or "").strip().upper()
    match = _MGS_CODE_RE.match(text)
    if not match:
        return []
    entry = _MGSTAGE_LABELS.get(match.group(1))
    if not entry:
        return []
    maker, slug = entry
    num = str(int(match.group(2)))
    return [(f"https://image.mgstage.com/images/{maker}/{slug}/"
             f"{num}/pf_e_{slug}-{num}.jpg")]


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


PROPORTION_DVD_RATIO = (1.45, 1.52)
PROPORTION_BLURAY_RATIO = (1.75, 1.85)
PROPORTION_SPINE_CONFIDENCE_MIN = 0.4


def proportion_family(ratio):
    try:
        value = float(ratio)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(value):
        return None
    if PROPORTION_DVD_RATIO[0] <= value <= PROPORTION_DVD_RATIO[1]:
        return "dvd"
    if PROPORTION_BLURAY_RATIO[0] <= value <= PROPORTION_BLURAY_RATIO[1]:
        return "bluray"
    return None


def proportion_spine_confirmed(ratio, confidence):
    if proportion_family(ratio) is None:
        return False
    try:
        value = float(confidence)
    except (TypeError, ValueError):
        return False
    return math.isfinite(value) and value >= PROPORTION_SPINE_CONFIDENCE_MIN


def _decode_size(data):
    try:
        with _open_image(data) as image:
            image.load()
            return image.size
    except Exception:
        return None


def portrait_acceptable(data):
    """Gate for a ready-made portrait poster: decodable, portrait
    with a plausible front-cover ratio, and big enough to be the
    real official asset rather than a thumbnail.

    The size floor was recalibrated from measured stock (RT18,
    2026-12-04): the original javinizer-go floor (600x800) matches
    DMM's full-size ps, but MGStage's official portraits for the
    amateur labels are 479x600 (SIRO-1736, verified) — the old gate
    rejected genuine official posters for exactly the labels that
    have no DMM route. The new floor (400x500) admits the measured
    official class while DMM's 147x200 placeholder thumbnail still
    fails on both axes. The ratio band is unchanged."""
    size = _decode_size(data)
    if not size:
        return False
    width, height = size
    return (width >= 400 and height >= 500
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
# --- RT18 gate-2/3 measurements (2026-12-04, on the RT17 evidence
# corpus: 13 measured DVD-class jackets + both libraries' posters).
PANEL_BS_CONT_MIN = 0.45     # back|spine edge: fraction of rows with
                             # |gx|>15 at the edge column (measured
                             # 0.48-0.95 on wraps; 0.13 on a non-wrap
                             # still, SIRO-1736)
PANEL_BS_EDGE_MIN = 25       # ... and its mean |gx| (measured >=29
                             # on wraps; 6.6 on the still, 20.5 on a
                             # photo cover, MD-0293)
PANEL_CREASE_CONT_MIN = 0.45  # spine|front crease near the 0.70
                             # prior (measured 0.49-0.98 where a
                             # crease prints; the two Attackers
                             # jackets sit at 0.32-0.38 and fall to
                             # the quiet-zone test instead)
PANEL_QUIET_MAX = 0.70       # front-zone / spine-zone column-std
                             # ratio ceiling for the quiet-zone
                             # corroboration (ADN-127: 0.64,
                             # ADN-091: 0.65 measured)


def face_window(width, height, faces, zone=True):
    """Choose a poster crop window (x0, x1) that keeps faces whole.

    The window keeps the jacket's full height and is H*0.70 wide (the
    physical front cover's ratio). With ``zone`` (the jacket path),
    faces are first restricted to the front panel's zone — centres
    left of it belong to back-cover stills and must not drag the
    window. A still (no wrap signature) has no front panel, so its
    faces qualify wherever they sit (``zone=False``): restricting
    them to the right zone discarded left-side performers and the
    right-anchored fallback cropped empty scenery (SMBD-115,
    2026-12-14). When the qualifying faces' union fits the window,
    the window centres on the union; when it does not fit but the
    faces reach the right edge, the window widens to that edge (the
    front panel at its native ratio, faces complete, at the cost of
    a wider-than-standard poster); otherwise the window centres on
    the largest qualifying face. Returns None when no face qualifies.
    """
    target = round(height * POSTER_WINDOW_RATIO)
    if target >= width:
        return (0, width)
    if zone:
        zone_left = max(0.45 * width, width - target - 0.10 * width)
        candidates = [f for f in faces
                      if f[0] + f[2] / 2 >= zone_left]
    else:
        candidates = list(faces)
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


def _strip_step_left(image):
    """The strip-step panel estimator, unchanged since v0.9.x: a
    strong brightness step in the top or bottom strip. The spine
    is a designed band, and its boundary with the front panel is a
    hard printed edge in at least one strip on every AVE wrap
    measured (LAFBD-41's top step lands within 4px of the true
    edge). Returns the edge column or None (abstention included:
    two strong steps within a spine's width of each other are a
    BAND, as on SMBD-115's bottom strip, and the strip abstains).
    """
    width, height = image.size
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
            return edge
    return None


def _column_profiles(image, x0, x1):
    """Per-column edge/continuity/std profiles over [x0, x1).

    Returns (edge, cont, std) as dicts keyed by absolute column:
    edge[x] is the mean |gx| at column x, cont[x] the fraction of
    rows whose |gx| there exceeds 15, std[x] the column's gray
    standard deviation. Pure-python accumulation over the gray
    bytes — the zone is a third of the width, so even a 2184px
    jacket costs about a second.
    """
    width, height = image.size
    gray = image.convert("L").tobytes()
    esum = [0.0] * width
    ecount = [0] * width
    vsum = [0.0] * width
    vsq = [0.0] * width
    for y in range(height):
        base = y * width
        for x in range(x0, x1):
            value = gray[base + x]
            vsum[x] += value
            vsq[x] += value * value
            if x + 1 < width:
                nxt = gray[base + x + 1]
                diff = nxt - value if nxt >= value else value - nxt
                esum[x] += diff
                if diff > 15:
                    ecount[x] += 1
    edge = {}
    cont = {}
    std = {}
    for x in range(x0, x1):
        edge[x] = esum[x] / height
        cont[x] = ecount[x] / height
        mean = vsum[x] / height
        var = vsq[x] / height - mean * mean
        std[x] = var ** 0.5 if var > 0 else 0.0
    return edge, cont, std


def jacket_layout(image):
    """Classify a landscape cover's jacket layout (RT18 gate 2).

    Returns None when the image shows no wrap signature (legacy
    windowing applies), else a dict:

    - ``front_left``: the front panel's left edge, positively
      established, safety margin already included; ``confident``
      is True for every positively established edge.
    - ``floor``: a lower bound for any crop window's left edge
      (BD-class wraps whose panel edge itself was not measured:
      the panel cannot start right of width - 0.87*height).
    - ``suspect``: a back|spine signature IS present but the
      front panel could not be positively located — the image
      must not be cropped at all (abstention is not a pass).

    The classes, from the RT17/RT18 measurements: DVD wraps
    (ratio 1.35-1.65, the 800px JavDB/DMM class) carry a strong
    back|spine edge inside [0.40W, 0.52W] and a front edge within
    a few px of the physical prior width - 0.70*height, proven by
    a crease line near the prior, by the mirror symmetry of the
    two panels (front = width - back width, with a real edge at
    the mirrored position), or by the front zone's quietness
    against the spine zone. The strip-step estimator is NOT used
    in this class: measured on these jackets it lands on the
    back|spine edge (~0.47W) as often as on the front edge. In
    the BD/AVE class (ratio > 1.65) the strip step leads, checked
    against the spine signature so a step sitting on the spine's
    own left edge is distrusted into the floor.
    """
    width, height = image.size
    if width < 240 or width <= height:
        return None
    ratio = width / height
    if ratio < 1.35:
        return None
    x0, x1 = int(0.36 * width), int(0.72 * width)
    edge, cont, std = _column_profiles(image, x0, x1)
    zlo, zhi = int(0.40 * width), int(0.52 * width)
    bs = max(range(zlo, zhi), key=lambda x: cont[x])
    bs_ok = (cont[bs] >= PANEL_BS_CONT_MIN
             and edge[bs] >= PANEL_BS_EDGE_MIN)
    if ratio <= 1.65:
        if not bs_ok:
            return None
        prior = width - round(POSTER_WINDOW_RATIO * height)
        margin = max(SPINE_MARGIN_MIN,
                     round(SPINE_MARGIN_RATIO * width))
        front = None
        clo = max(x0, prior - int(0.03 * width))
        chi = min(x1 - 1, prior + int(0.03 * width))
        crease = max(range(clo, chi + 1), key=lambda x: cont[x])
        if cont[crease] >= PANEL_CREASE_CONT_MIN:
            front = crease + margin
        if front is None:
            # Mirror corroboration: a wrap's two panels are printed
            # equal, so the front edge mirrors the measured back
            # width (front = width - bs) up to scan asymmetry; a
            # real edge must still show at the mirrored position.
            mirror = width - bs
            if abs(mirror - prior) <= int(0.08 * width):
                mlo = max(x0, mirror - 3)
                mhi = min(x1 - 1, mirror + 3)
                medge = max(range(mlo, mhi + 1), key=lambda x: cont[x])
                if cont[medge] >= PANEL_CREASE_CONT_MIN:
                    front = medge + margin
        if front is None:
            # Quiet-zone corroboration: the front's left margin is
            # calmer than the spine zone. Meaningful only when
            # both zones carry texture — two flat zones (a plain
            # two-tone graphic) prove nothing either way.
            qzone = [std[x] for x in range(
                prior, min(x1, prior + int(0.05 * width)))]
            szone = [std[x] for x in range(
                bs + 6, max(bs + 7, prior - int(0.03 * width)))]
            if qzone and szone:
                qmean = sum(qzone) / len(qzone)
                smean = sum(szone) / len(szone)
                if smean >= 3.0 and qmean >= 3.0 \
                        and qmean <= PANEL_QUIET_MAX * smean:
                    front = prior + margin
        if front is None or not (0.05 * height <= front - bs
                                 <= 0.16 * height):
            return {"front_left": None, "confident": False,
                    "spine": (bs, None), "floor": None,
                    "suspect": True}
        return {"front_left": front, "confident": True,
                "spine": (bs, front), "floor": None,
                "suspect": False}
    # BD / AVE class: the strip step leads, spine-checked.
    step = _strip_step_left(image)
    if step is not None and not (
            bs_ok and step < bs + 0.05 * height):
        return {"front_left": step, "confident": True,
                "spine": (bs, step) if bs_ok else None,
                "floor": None, "suspect": False}
    if bs_ok:
        return {"front_left": None, "confident": False,
                "spine": (bs, None),
                "floor": width - round(0.87 * height),
                "suspect": False}
    return None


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
    any windowing (see jacket_layout for the measured layers).

    Returns (left, confident), or None when no panel was located
    (non-wrap images, and — since RT18 — sub-1000px images whose
    layout jacket_layout could not positively establish), where
    legacy windowing stays untouched. The physical-prior fallback
    (panel starts at width - 0.86*height, clamped to the wrap
    zone; a bound, never proof) still applies to big images only,
    exactly as before RT18.
    """
    layout = jacket_layout(image)
    if layout and layout.get("front_left") is not None:
        return layout["front_left"], layout["confident"]
    width, height = image.size
    if width < 1000 or width / height < 1.4:
        return None
    prior = width - round(PANEL_PRIOR_RATIO * height)
    return min(max(prior, int(0.44 * width)),
               int(0.60 * width)), False


def poster_spine_veto(image):
    """Gate 3 (RT18): does this finished poster contain a spine?

    Two designed-band signatures, either of which vetoes the
    poster (the caller then falls to the next branch):

    - "band": a 26-60px-wide (5-11.5% of height) designed band in
      the poster's left third whose left edge is a continuous
      seam (the back|spine boundary), whose interior carries
      text-stroke activity in every one of six horizontal slices,
      which is preceded by a photographic sliver (the back
      cover's cut edge), and whose interior is flat-printed —
      one 16-level gray bin covers at least 22% of it (measured
      0.31-0.41 on the three spine bands; 0.11-0.15 on the two
      front-cover design strips it must not fire on: IPX-305's
      vertical title banner and START-471's collage strip).
      This is the ADN-127 / ADN-091 / SSNI-497 shape.
    - "sliver": a 10-26px strip at the poster's very left edge
      carrying activity in every slice, the spine's dark
      price/logo block in its bottom strip, and one isolated
      crease line (a column far darker than both flanks, unlike
      anything in its neighbourhood, and present as a dip in at
      least 30% of rows — a printed line runs the height, a
      diagonal photo border, START-471's false fire, crosses a
      given column in under a quarter of rows). This is the
      SSIS-430 shape, where only the spine's right sliver
      survived the window.

    Calibrated on the RT17 corpus: over all 130 posters in both
    libraries the check fires on exactly the four contaminated
    titles and nothing else (the front covers' own vertical
    title text fails the conjunction — it has no preceding
    photographic sliver bounded by a seam, and no crease line).
    Returns ("band", a, b) / ("sliver", 0, w) / None.
    """
    width, height = image.size
    if width < 120 or height < 200:
        return None
    gray = image.convert("L").tobytes()
    # Per-column accumulators over six horizontal slices.
    slices = 6
    slice_h = height // slices
    esum = [[0.0] * width for _ in range(slices)]
    ecount = [0] * width
    esum_all = [0.0] * width
    top_dark = [0] * width
    bot_dark = [0] * width
    top_h = int(0.13 * height)
    bot_y0 = int(0.87 * height)
    darkline = [0.0] * width
    for y in range(height):
        base = y * width
        si = min(slices - 1, y // slice_h)
        prev = gray[base]
        for x in range(1, width):
            value = gray[base + x]
            diff = value - prev if value >= prev else prev - value
            esum[si][x] += diff
            esum_all[x] += diff
            if diff > 15:
                ecount[x] += 1
            prev = value
        if y < top_h or y >= bot_y0:
            target = top_dark if y < top_h else bot_dark
            for x in range(width):
                if gray[base + x] < 100:
                    target[x] += 1
    dip_rows = [0] * width
    for y in range(height):
        base = y * width
        for x in range(1, width - 1):
            left = gray[base + x - 1]
            right = gray[base + x + 1]
            mid = gray[base + x]
            flank = left if left < right else right
            if flank > mid:
                darkline[x] += flank - mid
                if flank - mid >= 4:
                    dip_rows[x] += 1
    cont = [c / height for c in ecount]
    edge = [s / height for s in esum_all]
    # Prefix sums for band queries.
    def _prefix(values):
        out = [0.0]
        for v in values:
            out.append(out[-1] + v)
        return out
    edge_pre = _prefix(edge)
    slice_pre = [_prefix([esum[s][x] / slice_h
                          for x in range(width)])
                 for s in range(slices)]

    def band_edge_mean(a, b):
        return (edge_pre[b] - edge_pre[a]) / (b - a)

    def band_min_slice(a, b):
        return min((slice_pre[s][b] - slice_pre[s][a]) / (b - a)
                   for s in range(slices))

    def band_flat_share(a, b):
        hist = [0] * 16
        for y in range(height):
            base = y * width
            for x in range(a, b):
                hist[gray[base + x] >> 4] += 1
        return max(hist) / (height * (b - a))

    for b in range(26, int(0.32 * width)):
        for wdt in range(26, 61):
            a = b - wdt
            if a < 8 or not (0.05 <= wdt / height <= 0.115):
                continue
            seam = max(cont[max(0, a - 2):a + 3])
            if seam < 0.45:
                continue
            if band_edge_mean(a, b) < 12:
                continue
            if band_min_slice(a, b) < 6:
                continue
            if band_edge_mean(0, a) < 8:
                continue
            if band_flat_share(a, b) < 0.22:
                continue
            return ("band", a, b)
    darkline_mean = [d / height for d in darkline]
    for wdt in range(10, 27):
        if not (0.018 <= wdt / height <= 0.05):
            continue
        if band_min_slice(0, wdt) < 8:
            continue
        bot = sum(bot_dark[:wdt]) / (wdt * (height - bot_y0))
        top = sum(top_dark[:wdt]) / (wdt * top_h)
        if bot < 0.35 or top < 0.08:
            continue
        for x in range(2, wdt + 1):
            neigh = sorted(darkline_mean[max(0, x - 3):x + 4])
            median = neigh[len(neigh) // 2]
            if darkline_mean[x] >= 3.2 and darkline_mean[x] \
                    >= 2.0 * max(median, 0.8) \
                    and dip_rows[x] / height >= 0.30:
                return ("sliver", 0, wdt)
    return None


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


def _window_poster(rgb, data, code, faces, min_left=0):
    """The classic poster windowing sequence on an image whose left
    edge is a safe origin (a whole jacket, or a located front
    panel): face window, then the FC2/amateur centre crop, then
    the right-anchored panel crop with the fold shadow lifted.
    Every crop is verified before it ships; any failure returns
    the untouched bytes. Shared by build_poster and
    _build_poster_inside (review ban-6) — the sequence exists
    exactly once.

    ``min_left`` (RT18 gate 2) bounds every window's left edge —
    the BD-class floor: a face window that would cross it is
    skipped for the anchored windows, and the anchored windows
    themselves shift right to honour it. Returns (poster, kind,
    window) with window the (x0, x1) actually shipped, or None.
    """
    import io

    width, height = rgb.size
    target = round(height * POSTER_WINDOW_RATIO)
    if faces:
        window = face_window(width, height, faces)
        if window is not None and window[0] >= min_left:
            x0, x1 = window
            out = io.BytesIO()
            rgb.crop((x0, 0, x1, height)).save(out, "JPEG", quality=88)
            poster = out.getvalue()
            kind = "face" if x1 - x0 == target else "face-wide"
            if _poster_verified(poster, kind):
                return poster, kind, (x0, x1)
    if poster_anchor(code) == "center":
        left = max(0, (width - target) // 2)
        if left < min_left:
            left = min_left if min_left + target <= width \
                else width - target
        out = io.BytesIO()
        rgb.crop((left, 0, left + target, height)).save(
            out, "JPEG", quality=88)
        poster = out.getvalue()
        return ((poster, "center", (left, left + target))
                if _poster_verified(poster)
                else (data, "original", None))
    left = max(width - target, min_left)
    if left <= 0 and min_left <= 0:
        return data, "original", None
    if left + target > width:
        left = width - target
    if left < min_left:
        return data, "original", None
    out = io.BytesIO()
    _front_panel(rgb, left).save(out, "JPEG", quality=88)
    poster = out.getvalue()
    return ((poster, "panel", (left, width))
            if _poster_verified(poster)
            else (data, "original", None))


def _build_poster_inside(rgb, data, code, faces, panel_left=0):
    """Legacy poster windowing confined to a located front panel.

    Same choices as build_poster's wide-image path (the shared
    _window_poster sequence), but every coordinate is
    panel-relative, so no window can slide off the panel onto the
    spine or the back cover. A panel no wider than the classic
    window ships whole (kind "wrap"). The returned window is in
    the caller's (full-image) coordinates.
    """
    import io

    width, height = rgb.size
    target = round(height * POSTER_WINDOW_RATIO)
    if target >= width:
        out = io.BytesIO()
        rgb.save(out, "JPEG", quality=88)
        poster = out.getvalue()
        return ((poster, "wrap", (panel_left, panel_left + width))
                if _poster_verified(poster, "wrap")
                else (data, "original", None))
    poster, kind, window = _window_poster(rgb, data, code, faces)
    if window is not None:
        window = (window[0] + panel_left, window[1] + panel_left)
    return poster, kind, window


_CROP_KINDS = ("face", "face-wide", "panel", "center", "wrap")


def _veto_checked(poster, kind, window, detail):
    """Gate 3 (RT18) applied to one built poster: returns
    (poster, kind, window) unchanged when the poster passes, or
    None when the spine veto fires — the caller then falls to
    the next branch. The veto record lands in ``detail`` either
    way, so the provenance log shows the check ran."""
    if kind not in _CROP_KINDS:
        return poster, kind, window
    try:
        import io

        from PIL import Image
        with Image.open(io.BytesIO(poster)) as image:
            image.load()
            hit = poster_spine_veto(image.convert("RGB"))
    except Exception:
        hit = None
    detail["veto"] = list(hit) if hit else None
    if hit is None:
        return poster, kind, window
    return None


def _still_poster(rgb, data, code, faces, detail):
    """Poster from a still: a landscape image with no wrap signature.

    Seller covers are not all jackets — export-line titles get a
    wide promotional still from JavDB, and preview stills are
    photographs, not printed panels. Jacket geometry (front-panel
    zone, right-anchored panel crop) applied to a still crops
    whatever scenery sits on the right when the performer stands
    on the left (SMBD-115, 2026-12-14). A still is therefore
    cropped around its faces wherever they are; the FC2/amateur
    centre composition keeps its centre crop; a still with no
    detectable face is not cropped at all — the caller falls to
    the preview rescue or a video frame instead of shipping a
    guessed window.
    """
    import io

    width, height = rgb.size
    target = round(height * POSTER_WINDOW_RATIO)
    if faces:
        window = face_window(width, height, faces, zone=False)
        if window is not None:
            x0, x1 = window
            out = io.BytesIO()
            rgb.crop((x0, 0, x1, height)).save(
                out, "JPEG", quality=88)
            poster = out.getvalue()
            kind = "face" if x1 - x0 == target else "face-wide"
            if _poster_verified(poster, kind):
                detail["window"] = [x0, x1]
                return poster, kind, detail
            return data, "original", detail
    if poster_anchor(code) == "center":
        left = max(0, (width - target) // 2)
        out = io.BytesIO()
        rgb.crop((left, 0, left + target, height)).save(
            out, "JPEG", quality=88)
        poster = out.getvalue()
        if _poster_verified(poster):
            detail["window"] = [left, left + target]
            return poster, "center", detail
    return data, "original", detail


def build_poster_detail(data, code=None, faces=None):
    """build_poster with its geometry recorded (RT18 gate 4).

    Returns ``(poster_bytes, kind, detail)``; detail carries the
    crop source size, the shipped window (source coordinates),
    the located panel edge and the gate-3 veto outcome — the
    caller files it in the entry meta, so a poster's provenance
    never again has to be reverse-engineered from pixels.

    Kind "nocrop" is new with gate 2: the source carries a wrap
    signature whose front panel could not be positively located,
    so no crop was attempted — the caller falls through to the
    next source in the chain instead of shipping a guess.
    """
    detail = {"source_size": None, "window": None,
              "panel_left": None, "panel_confident": None,
              "layout": None, "veto": None, "image_class": None}
    try:
        import io

        with _open_image(data) as image:
            image.load()
            width, height = image.size
            detail["source_size"] = [width, height]
            if width <= height:
                return data, "asis", detail
            rgb = image.convert("RGB")
            ratio = width / height
            target = round(height * POSTER_WINDOW_RATIO)
            if ratio <= 1.2:
                if ratio <= 0.74:
                    return data, "asis", detail
                left = max(0, (width - target) // 2)
                out = io.BytesIO()
                rgb.crop((left, 0, left + target, height)).save(
                    out, "JPEG", quality=88)
                poster = out.getvalue()
                if not _poster_verified(poster):
                    return data, "original", detail
                detail["window"] = [left, left + target]
                checked = _veto_checked(poster, "center",
                                         (left, left + target),
                                         detail)
                if checked is None:
                    return data, "original", detail
                return poster, "center", detail
            layout = jacket_layout(rgb)
            panel = front_panel_left(rgb)
            # Classification first (2026-12-14): positive jacket
            # evidence — a wrap signature or a confidently located
            # front panel — keeps the panel geometry below. With
            # no such evidence, faces that jacket windowing would
            # discard wholesale (every face left of the front
            # zone) prove this is a still, not a jacket: crop
            # around the faces instead. A faceless image keeps
            # legacy windowing either way — a real jacket's panel
            # crop is right, and a faceless still cover is the
            # caller's preview-rescue case, not a guessed window
            # here.
            jacket_evidence = layout is not None or (
                panel is not None and panel[1])
            detail["image_class"] = "jacket"
            if not jacket_evidence and faces and face_window(
                    width, height, faces) is None:
                detail["image_class"] = "still"
            if layout is not None:
                detail["layout"] = {
                    "suspect": bool(layout["suspect"]),
                    "spine": list(layout["spine"])
                    if layout["spine"] else None,
                    "floor": layout["floor"]}
                if layout["suspect"]:
                    return data, "nocrop", detail
            if detail["image_class"] == "still":
                return _still_poster(rgb, data, code, faces, detail)
            floor = layout["floor"] if layout else None
            if panel is not None:
                panel_left, confident = panel
                detail["panel_left"] = panel_left
                detail["panel_confident"] = confident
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
                        detail["window"] = [panel_left, width]
                        checked = _veto_checked(
                            poster, "wrap", (panel_left, width),
                            detail)
                        if checked is not None:
                            return poster, "wrap", detail
                        return data, "original", detail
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
                poster, kind, window = _build_poster_inside(
                    panel_rgb, data, code, sub_faces, panel_left)
                if window is not None:
                    detail["window"] = list(window)
                checked = _veto_checked(poster, kind, window, detail)
                if checked is not None:
                    return poster, kind, detail
                return data, "original", detail
            poster, kind, window = _window_poster(
                rgb, data, code, faces, min_left=floor or 0)
            if window is not None:
                detail["window"] = list(window)
            checked = _veto_checked(poster, kind, window, detail)
            if checked is not None:
                return poster, kind, detail
            first_veto = detail.get("veto")
            # Gate 3 vetoed the windowed poster: the last branch
            # is the fixed right-anchored window (the anchor the
            # veto corpus never fired on), itself veto-checked.
            left = max(width - target, floor or 0)
            if left > 0:
                out = io.BytesIO()
                _front_panel(rgb, left).save(out, "JPEG", quality=88)
                poster = out.getvalue()
                if _poster_verified(poster):
                    detail["window"] = [left, width]
                    checked = _veto_checked(
                        poster, "panel", (left, width), detail)
                    if checked is not None:
                        detail["first_veto"] = first_veto
                        return poster, "panel-veto", detail
            detail["first_veto"] = first_veto
            return data, "original", detail
    except Exception:
        return data, "original", detail


def build_poster(data, code=None, faces=None):
    """Build the portrait poster for a cover image.

    Returns ``(poster_bytes, kind)`` where kind records how the
    poster was made: "asis" (input already portrait/narrow — kept
    untouched), "face" / "face-wide" (face-positioned window, see
    face_window), "panel" (right-anchored front panel with the fold
    shadow lifted), "center" (centre crop for FC2/amateur covers),
    "wrap" (a wrap-style jacket whose front panel was located first
    — see front_panel_left — and shipped at its native ratio),
    "panel-veto" (the gate-3 spine veto rejected the first window
    and the fixed anchor shipped instead), "nocrop" (gate 2: a
    wrap signature whose panel could not be positively located —
    no crop attempted), or "original" (every crop failed
    verification — the untouched bytes, so a bad crop never
    ships). Callers try the ready-made DMM portrait before ever
    calling this. build_poster_detail is the same build with the
    geometry recorded.
    """
    poster, kind, _detail = build_poster_detail(data, code, faces)
    return poster, kind
