"""Pure helpers for adult-title identification and metadata serialization."""

import datetime
import math
import os
import re
import tempfile
from xml.sax.saxutils import escape


try:
    from .common import MEDIA_EXTS
except ImportError:
    # Standalone import: the isolated unit tests load this module
    # top-level, where the package's common module (it needs the
    # host's app.sdk.logging) cannot be imported. This literal
    # mirrors common.MEDIA_EXTS; the derivation below is the
    # production path, and a guard test pins the two together.
    MEDIA_EXTS = frozenset({
        ".avi", ".flv", ".iso", ".m2ts", ".mkv", ".mov", ".mp4",
        ".rmvb", ".ts", ".webm", ".wmv",
    })

# 成人侧视频口径 = 通用媒体口径 + .mpeg/.mpg（评审 P2-3：单一
# 来源派生，不再两处各写一份全集；视频侧口径逐字不变）。
ADULT_VIDEO_EXTS = frozenset(MEDIA_EXTS | {".mpeg", ".mpg"})

# 只有字幕附属文件跟随视频改名（整理时改成与视频同 stem，播放器才
# 能自动加载）；图片、NFO 等其他附属文件一律保持原名——它们改成
# <番号> 名会与刮削预置的背景图/海报/NFO 产物撞名（审查 P0-2）。
ADULT_SUBTITLE_EXTS = frozenset({
    ".srt", ".ass", ".ssa", ".vtt", ".sub", ".idx", ".sup",
})

# Camera / phone generic numbering (feng 2026-12-22): a folder
# of IMG-0007 / VIDEO-20 style files is a creator pack, not 52
# catalogue numbers — these prefixes never extract as codes.
# Resolution tokens (HD1080) ride along: same misread class.
GENERIC_NUMBER_PREFIXES = frozenset({
    "IMG", "VIDEO", "DSC", "MOV", "VID", "GOPR", "DJI", "PXL",
    "CIMG", "DSCN", "DSCF", "IMGP", "PICT", "MVIMG", "CLIP",
})

_STOP_CODES = frozenset({
    "H264", "H265", "X264", "X265", "HEVC", "AVC", "AAC", "DTS",
    "WEB", "BLURAY", "DDP", "MP4", "MKV", "HD", "FHD", "UHD",
}) | GENERIC_NUMBER_PREFIXES


def atomic_write_bytes(path, content):
    """Atomically replace a metadata path using a fresh, independent inode."""
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".raccoon-meta-", dir=parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        # fsync the parent directory too (review S-9): without it a
        # power loss can roll back the rename even though the file
        # content itself was durable.
        try:
            dir_fd = os.open(parent, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass
    except Exception:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def _screen_value(text):
    r"""The string extraction works on: uppercased, with a leading
    site-watermark prefix ("HHD800.COM@ABC-123", review S-14)
    removed — the old (?!\.COM) lookahead sat after the digits
    and could never exclude the watermark-glued form it was
    written for, because there .COM appears BEFORE the code."""
    value = (text or "").upper()
    return re.sub(r"^[A-Z0-9.-]+\.(?:COM|NET|ORG|CC|XYZ|TV)@", "", value)


def _code_match(value):
    """The extraction cascade's first hit in a screened string:
    (code, start, end, rule) or None. ONE cascade, shared by
    adult_code_of (the answer), adult_code_conflict (the
    tripwire needs the hit's span) and adult_code_rule (the
    screening audit names the rule). Branch order and the
    stop-code fall-through are the historical behaviour,
    unchanged: FC2 first (its own digit gate), then the
    domestic 91-series (its prefix starts with digits, so it
    must precede the standard branch that would eat its tail),
    the standard letters-digits form, the numeric-led hybrid,
    and the glued form."""
    # FC2: JavDB and most release names carry the number WITHOUT the
    # PPV segment (FC2-4048938 / FC2 4048938); only some uploaders write
    # FC2-PPV-4048938. Accept all three spellings and normalize to the
    # internal canonical form FC2-PPV-<digits> (folders, ledger and NFO
    # keep that one shape). The digit gate stays 5–7: 4 or 8 digits are
    # not FC2 numbers and must not be captured.
    match = re.search(r"FC2[- ]?(?:PPV[- ]?)?(\d{5,7})(?!\d)(?![A-Z])", value)
    if match:
        return ("FC2-PPV-" + match.group(1),
                match.start(), match.end(), "fc2")
    # Domestic 91-series (91制片厂 / 果冻传媒, research
    # 2026-12-18): the maker prefix itself starts with digits
    # (91CM-173, 91MS-008, 91TV-…), so the standard branch
    # below would capture only the CM-173 tail and the entry
    # would classify as plain JAV. The whole 91xx segment is
    # the prefix; the UN sub-series keeps its segment too
    # (91CM-UN034). This branch must precede standard/hybrid.
    match = re.search(
        r"(?<![A-Z0-9])(91(?:KCM|BCM|YCM|XCM|CM|MS|TV))"
        r"[-_]?(UN\d{2,5}|\d{2,5})(?![0-9A-Z])", value)
    if match:
        return (f"{match.group(1)}-{match.group(2)}",
                match.start(), match.end(), "domestic-91")
    match = re.search(r"(?<![A-Z0-9])([A-Z]{2,6})[-_](\d{2,5})(?![0-9])", value)
    if match and match.group(1) not in _STOP_CODES:
        return (f"{match.group(1)}-{match.group(2)}",
                match.start(), match.end(), "standard")
    match = re.search(r"(?<![A-Z0-9])(\d{2,3})([A-Z]{3,5})[-_](\d{2,5})(?![0-9])", value)
    if match and match.group(2) not in _STOP_CODES:
        return (f"{match.group(1)}{match.group(2)}-{match.group(3)}",
                match.start(), match.end(), "hybrid")
    match = re.search(r"(?<![A-Z0-9])([A-Z]{2,6})(\d{3,5})(?![0-9])(?!\.COM)", value)
    if match and match.group(1) not in _STOP_CODES:
        return (f"{match.group(1)}-{match.group(2)}",
                match.start(), match.end(), "glued")
    return None


_ASCII_BRACKET_RE = re.compile(r"\[[^\]]*\]")


def _bracket_rescue_value(value):
    """The rescue-pass string: ASCII [...] segments dropped.
    Rescue ONLY (screening v2 rule #2): bracketed promo text
    can hide a code from the first pass, but brackets are also
    part of real names — a creator name's full-width
    parentheses are identity — so the hot path never strips;
    only a failed first pass earns one retry on the stripped
    string, and full-width brackets are never touched. The
    segment is dropped outright (not blanked): a code whose
    digit run the bracket interrupts is rejoined by the drop,
    which is the whole point of the rescue."""
    return _ASCII_BRACKET_RE.sub("", value)


def adult_code_of(text):
    """Extract a normalized catalog number from a title or path component."""
    value = _screen_value(text)
    hit = _code_match(value)
    if hit:
        return hit[0]
    rescued = _bracket_rescue_value(value)
    if rescued != value:
        hit = _code_match(rescued)
        if hit:
            return hit[0]
    return None


def adult_codes_of(text):
    """Extract every normalized catalog number from a title component."""
    value = _screen_value(text)
    codes = []
    while value:
        hit = _code_match(value)
        if hit is None:
            rescued = _bracket_rescue_value(value)
            if rescued == value:
                break
            value = rescued
            continue
        code, start, end, _rule = hit
        if code not in codes:
            codes.append(code)
        value = value[:start] + " " + value[end:]
    return tuple(codes)


def adult_code_rule(text):
    """Which extraction rule produced adult_code_of's answer
    ("fc2" / "standard" / "hybrid" / "glued" /
    "bracket-rescue"), or None when no rule fired — the
    screening audit's one-line provenance (v2 rule #15,
    reduced form: one summary line per title, never per-rule
    tracing)."""
    value = _screen_value(text)
    hit = _code_match(value)
    if hit:
        return hit[3]
    rescued = _bracket_rescue_value(value)
    if rescued != value and _code_match(rescued):
        return "bracket-rescue"
    return None


def adult_code_conflict(text):
    """The screening tripwire (v2 rule #8): the SECOND,
    different catalogue code a name carries besides its
    first-hit code, or None. Two codes in one name mean the
    first hit may name the wrong film — an expensive error, a
    formal record written for another title — so callers drop
    the title to the low-confidence exit instead of silently
    keeping the first hit. A name restating the SAME code is
    not a conflict. Deliberately ~10 lines: v1's candidate
    list + tiers + loser-trace machinery was cut by the v2
    error pricing — this blocks the same expensive error
    without a candidate data model."""
    value = _screen_value(text)
    hit = _code_match(value)
    if hit is None:
        rescued = _bracket_rescue_value(value)
        if rescued != value:
            hit = _code_match(rescued)
            value = rescued
    if hit is None:
        return None
    code, start, end, _rule = hit
    second = adult_code_of(value[:start] + " " + value[end:])
    if second and second != code:
        return second
    return None


_GENERIC_NUMBERED_RE = re.compile(
    r"^(?:%s)[-_ ]?\d+$" % "|".join(sorted(GENERIC_NUMBER_PREFIXES)),
    re.IGNORECASE)


def generic_numbered_name(name):
    """Whether one file name is camera generic numbering only
    (IMG-0007.mp4 / VIDEO-20 / DSC_0001): a generic prefix plus
    a pure digit sequence, nothing else in the stem."""
    return bool(_GENERIC_NUMBERED_RE.match(_stem_of(name).strip()))


def creator_pack_videos(entry_name, video_names):
    """Whether one entry is a creator pack (feng 2026-12-22):
    a folder whose name and videos carry NO real catalogue
    code, dominated by camera generic numbering — at least
    two generic-numbered videos and at least half the pack
    (the lyainevan specimen mixes a few code-less descriptive
    titles among 44 IMG_/video_ files; they ride along as
    episodes). A real code anywhere is not a pack — it
    decides through the original conflict / coded lines."""
    if adult_code_of(entry_name):
        return False
    names = list(video_names or ())
    if len(names) < 2:
        return False
    if any(adult_code_of(n) for n in names):
        return False
    generic = sum(1 for n in names if generic_numbered_name(n))
    return generic >= 2 and generic * 2 >= len(names)


# --- Category routing (backup-source plan, 2026-12-02) ---
# JavDB stays the primary source for the whole code-bearing
# family; the categories only decide where the ONE backup source
# (ThePornDB) fits: FC2 / amateur / domestic codes get one
# opportunistic TPDB lookup after a definite JavDB miss, and
# western releases — which carry no catalogue code at all and
# which JavDB never indexes — route to TPDB by filename.

# Maker-prefix base, expanded 2026-12-18 from the two research
# reports in hidden/research-{domestic,amateur}-prefixes-
# 20261218.md (feng: 把基座做大做深). Prefixes are tiered by
# how safely they decide alone:
# - unconditional: the bare prefix decides (long/unique enough,
#   or verified not used by the other side);
# - lead-limited (amateur): three-letter prefixes that only
#   decide with their numeric maker segment (420HOI, 348NTR —
#   NTR and DCV have verified collisions in bare form);
# - digit-length-limited (domestic): the same prefix exists on
#   the Japanese side with a shorter digit segment, so only
#   the 4-digit form is domestic (TM-0098 vs TM-001);
# - context/threshold (domestic): digit length cannot split
#   the two sides, so a Chinese-context filename or a digit
#   value beyond the Japanese range decides (MD-0293 is
#   domestic by value, MD-012 needs Chinese context).
# MK left the table in the same pass: unverified on the
# domestic side, in use on the Japanese side. User supplements
# (extra_domestic / extra_amateur) stay unconditional.
AMATEUR_CODE_PREFIXES = frozenset({
    # Verified original five.
    "SIRO", "GANA", "ARA", "MIUM", "LUXU",
    # High-confidence additions (research table B).
    "MAAN", "NTK", "SCUTE", "MFCS", "MFCW", "MFCL", "SIMM",
    "STCV", "ORECZ", "ORECO", "OREMO", "ORENA", "SPAY",
    "INSTC", "ESDX", "SABA", "SUPA", "HOIZ", "DOCS", "DOCD",
    "SUKE",
    # Medium-confidence sister lines with real code examples,
    # admitted with their families (research table D).
    "MFCC", "SIMW", "SIMO", "SIMP", "STCVS", "ORECS", "DSAM",
    "DOKVD", "DOKB",
})
# Amateur three-letter prefixes: prefix -> the numeric maker
# segment that must lead the code (420HOI-195 is amateur,
# HOI-441 alone is not decided amateur).
AMATEUR_LEAD_PREFIXES = {
    "HOI": 420, "JAC": 390, "NTR": 348, "DDH": 498,
    "MFC": 435, "POW": 420, "EVA": 326, "FCT": 326,
    "ERK": 420, "STH": 420, "HHL": 420, "HPT": 420,
    "INK": 326,
}
# DCV is the one lead-limited prefix whose bare form also
# decides, at exactly a 3-digit segment (DCV-055 amateur,
# DCV-07 is a 2007 cosplay IV on the other side).
AMATEUR_DCV_LEAD = 277

DOMESTIC_CODE_PREFIXES = frozenset({
    # Two-letter, verified absent from the Japanese tables.
    "XK", "XB", "KD", "TZ", "QD", "GX",
    # Long compound prefixes, multi-source verified.
    "RAS", "GDCM", "QQCM", "QQOG", "XJX", "JDSY", "XSJ",
    "HUL", "MMZ", "DYTM", "SATM", "TWAV", "KXG", "HPP",
    "WY", "MINI", "XBZ", "LBZ", "TZZ", "MAD",
    # Sub-series variants, each listed exactly (family
    # startswith matching would collide: MDYD is a Moodyz
    # line, not 麻豆).
    "MDWP", "MDSR", "MDCM", "MCY",
    "TMW", "TMG", "TMP", "TMY", "TMSG",
    "XKG", "XKQP", "XKTV", "XKTC", "XKVP", "XKGA", "XKKY",
    "PMX", "PMC", "PME", "PMS", "PMA", "PMD", "PMTC",
    "JDKR", "JDYP", "JDYA", "JDBC", "JDYG", "JDTY", "JDQP",
    "IDG",
    # 91-series: the prefix carries its digits (91CM-173);
    # extraction keeps the whole segment (see _code_match).
    "91CM", "91MS", "91KCM", "91BCM", "91YCM", "91XCM",
    "91TV",
})
# Domestic only at a 4-digit segment (the Japanese side of
# each prefix runs 3 digits). The raw digit length decides —
# leading zeros are evidence, never stripped first.
DOMESTIC_DIGIT_LENGTH_PREFIXES = frozenset({
    "TM", "ID", "MDS", "MDX",
})
# Domestic with Chinese filename context, or a digit value
# past the Japanese range: prefix -> minimum value that
# decides alone (None = context only, no value decides).
DOMESTIC_CONTEXT_PREFIXES = {
    "MD": 62,    # Japanese MD-001~061; MD-0293 decides alone
    "MSD": 100,  # Japanese MSD-001~006; MSD-117 decides alone
    "PM": None, "JD": None, "LB": None, "DX": None,
}
# Code-less domestic makers recognized by name keyword
# (research section four, distinctive entries only): a
# code-less, non-western, non-creator entry whose filename
# carries one of these is domestic and lands on the filename
# fallback. Latin keywords match case-insensitively; SWAG
# additionally needs Chinese context (the bare English word
# is too common to decide alone).
DOMESTIC_NAME_KEYWORDS = (
    "糖心Vlog", "糖心传媒", "优蜜传媒", "HongKongDoll",
    "JVID", "草莓视频", "西瓜影视", "肉肉传媒", "桃花源",
    "SWAG", "91茄子", "偶蜜国际", "叮叮映画", "哔哩传媒",
    "映秀传媒", "模密传媒", "爱污传媒", "爱神传媒",
    "狂点映像", "猛料原创", "维秘传媒", "萝莉社",
    "PsychoPorn", "REAL野性派", "豚豚创媒", "宫美娱乐",
    "爱妃传媒", "绝对领域", "麻麻传媒", "AV帝王", "微密圈",
    "千禧传媒",
)

_WESTERN_DATE_RE = re.compile(
    r"(?<![0-9])(?:20(\d{2})|(\d{2}))[.\-_ ](\d{2})[.\-_ ](\d{2})(?![0-9])")
_CJK_RE = re.compile(r"[぀-ヿ一-鿿]")

# A trailing " - Site.tld" watermark uploader sites glue onto
# descriptive release names ("... - Pornhub.com"). It is not part
# of the title; the site segment doubles as the maker when the
# name carries no canonical site/date anchor.
_SITE_SUFFIX_RE = re.compile(
    r"\s+-\s+([A-Za-z0-9-]+)\.(?:com|net|org|tv|cc|xyz|io)\s*$",
    re.IGNORECASE)


def _stem_of(name):
    text = str(name or "")
    stem, ext = os.path.splitext(text)
    return stem if ext.lower() in ADULT_VIDEO_EXTS else text


def strip_site_suffix(text):
    """Drop a trailing " - Site.tld" watermark from a name stem."""
    return _SITE_SUFFIX_RE.sub("", str(text or ""))


def western_parse_name(name):
    """The name handed to TPDB /scenes parse: the release name
    with a trailing site watermark removed (the extension stays —
    the parse endpoint is built for full release filenames)."""
    text = str(name or "")
    stem, ext = os.path.splitext(text)
    if ext.lower() in ADULT_VIDEO_EXTS:
        return strip_site_suffix(stem) + ext
    return strip_site_suffix(text)


def western_descriptive_parts(name):
    """Parse a code-less English descriptive title as western.

    Portal uploads carry no site/date anchor — just a sentence of
    English title words, sometimes with a " - Site.tld" watermark
    suffix. The bar stays conservative: no CJK anywhere, no
    catalogue code in the name, and the token stream must be
    overwhelmingly plain Latin words (at least four of them), so
    numeric or tech-token names stay unrecognized. Returns
    {"site", "date"} like western_release_parts — the site from
    the watermark suffix when present, the date always empty
    (the name carries none; nothing is invented).
    """
    text = _stem_of(name)
    if _CJK_RE.search(text):
        return None
    if adult_code_of(text):
        return None
    match = _SITE_SUFFIX_RE.search(text)
    site = match.group(1) if match else ""
    text = strip_site_suffix(text)
    tokens = [tok for tok in re.split(r"[._\s]+", text) if tok]
    alpha = [tok for tok in tokens
             if re.fullmatch(r"[A-Za-z][A-Za-z'&.-]*", tok)]
    if len(tokens) < 5 or len(alpha) < 4 or len(alpha) < len(tokens) * 0.8:
        return None
    return {"site": site, "date": ""}


def western_parts(name):
    """Either western filename shape: the canonical site/date
    release, or the descriptive portal title."""
    return western_release_parts(name) or western_descriptive_parts(name)


# RT23 (feng 2026-12-04): a western identity keeps only the
# title proper. Upload titles grow trailing descriptor tails —
# a comma fragment describing the performer (", Japanese Porn
# Star"), a period fragment that is an act tag (". Oral
# cumshot") — upload metadata, not name substance. The
# vocabulary below is what makes a tail a descriptor: person /
# role nouns, demonyms, and act / tag nouns. A tail containing
# none of these words is never cut, however short it is.
_DESCRIPTOR_TAIL_WORDS = frozenset("""
star pornstar actress actor model babe girl girls boy boys woman women
man men milf teen teens amateur wife husband mom mum mother dad father
sister brother daughter queen princess goddess slut whore escort
performer beauty cutie hottie blonde brunette redhead chick lady ladies
guy guys couple
japanese chinese korean thai asian ebony latina latino european american
russian french german british english italian spanish portuguese indian
arab african brazilian mexican canadian australian filipina filipino
vietnamese indonesian malaysian czech hungarian ukrainian polish swedish
norwegian danish dutch irish scottish welsh turkish persian pakistani
colombian cuban dominican
cumshot facial blowjob handjob footjob creampie anal oral deepthroat
threesome foursome gangbang orgy squirt squirting bukkake swallow
swallows cum jizz pissing fisting rimming hardcore bbc pov solo lesbian
""".split())

_TAIL_CONJUNCTIONS = frozenset(
    ("and", "but", "or", "nor", "yet", "so", "&"))


def _tail_word(token):
    """One tail token normalized for the descriptor lookup:
    lowercased, edge punctuation stripped."""
    return token.strip(".,;:!?\"'()[]").lower()


def _tail_is_descriptor(tail):
    """Whether a trailing fragment reads as a descriptor/tag
    rather than name substance: it must not open with a
    conjunction (a conjunction-led tail continues the name —
    "…, and Videotape"), and at least one of its words (or a
    hyphenated part of one) must be descriptor vocabulary."""
    words = tail.split()
    if not words:
        return False
    if _tail_word(words[0]) in _TAIL_CONJUNCTIONS:
        return False
    for token in words:
        for part in _tail_word(token).split("-"):
            if part in _DESCRIPTOR_TAIL_WORDS:
                return True
    return False


def _cut_descriptor_tail(text, separator, max_tail_words):
    """Cut one trailing descriptor tail at the LAST
    `separator`, or return the text unchanged. The guards are
    the conservative line: the head before the separator must
    carry at least four words of substance (a short title is
    never cut — there the tail is too close to the whole
    name), the tail must be a short fragment, and it must
    prove itself a descriptor (see _tail_is_descriptor)."""
    idx = text.rfind(separator)
    if idx < 0:
        return text
    head, tail = text[:idx], text[idx + len(separator):]
    if len(head.split()) < 4:
        return text
    if not 1 <= len(tail.split()) <= max_tail_words:
        return text
    if not _tail_is_descriptor(tail):
        return text
    return head


def _western_title_proper(title):
    """The title proper of a western conclusion: the recorded
    title minus its trailing descriptor tails (RT23). A period
    tail (". Oral cumshot", at most three words) is cut first,
    then a comma tail (", Japanese Porn Star", at most four) —
    at most one of each, and each cut is guarded against the
    text as it then stands, so a combined "Title Proper,
    Descriptor. Act tag" reduces in two steps only while the
    remaining head still carries its four words of substance;
    a shorter remainder stops the cutting there. Mid-title
    content is never touched: a performer name inside the
    title ("… Asuka Tenshi Has …") is not a trailing tail and
    stays exactly as recorded. Titles with no qualifying tail
    pass through unchanged."""
    text = str(title or "")
    text = _cut_descriptor_tail(text, ". ", 3)
    text = _cut_descriptor_tail(text, ",", 4)
    return text


def western_identity_name(title):
    """The library identity name of a western conclusion: the
    scraped title itself, and nothing else (feng 2026-12-04:
    只用刮到的标题） — no site prefix, no date, no performer
    segment, no release machinery. The title a conclusion
    records (the TPDB record's title, a source site's verified
    page title, or the filename fallback's cleaned title) is
    the one identity every western landing and rename aligns
    to, exactly as a catalogue code is the identity of a coded
    title.

    RT23: the identity is the title PROPER — trailing
    descriptor tails are cut first (see
    _western_title_proper); the recorded title itself stays
    verbatim in the ledger and the NFO.

    Filesystem rendering only — the recorded title itself is
    never altered. Illegal characters take the actor-pool
    sanitizer's treatment (the same character set, replaced
    with "_"), control characters likewise; surrounding
    whitespace and dots are stripped (a leading dot would hide
    the folder, a trailing one is not a legal name tail on
    every filesystem the library may sit on); an over-long
    title is cut on a character boundary under the component
    byte limit rather than failing the landing. Returns None
    when nothing usable remains — the caller then keeps the
    release name, the pre-RT22 behaviour."""
    text = re.sub(r"[\x00-\x1f\\/:*?\"<>|]", "_",
                  _western_title_proper(title))
    text = text.strip().strip(".").strip()
    if not text:
        return None
    encoded = text.encode("utf-8")
    if len(encoded) > 240:
        text = encoded[:240].decode("utf-8", "ignore") \
            .strip().strip(".").strip()
        if not text:
            return None
    return text


def adult_folder_name(name, code, identity=None):
    """The library folder for one entry: the catalogue code when
    it has one, else the entry's identity name when a scrape
    conclusion established one (western conclusions: the
    scraped title, see western_identity_name), else the entry
    name — with the video extension stripped when the entry is
    a bare video file, so a code-less file entry never lands
    in a folder named "<title>.mp4". This is the ONE place
    that mapping is decided; the organizer and the scrape
    apply both resolve through it."""
    if code:
        return str(code)
    if identity:
        return str(identity)
    return _stem_of(name)


# --- TV-form delivery for multi-part works (RT36, feng
# 2026-12-05: 多分片番号作品按剧集形出货） ---
# A concluded work whose sale is split over several video files
# (the FC2 pattern: main parts plus a _sp extra) cannot be
# presented by 飞牛 as one movie — its local-NFO model builds one
# Movie per file+NFO pair and has no merge path (RT34). The one
# shape that presents "one work, parts inside" on both media
# servers is the series shape: a flat folder (飞牛's own series
# are flat — 6,112 of 6,113 Episode rows in its live database
# sit directly in the series folder, no Season subfolders) with
# an SxxExx token in every file name (5,766 of 6,113 carry one),
# a tvshow.nfo at the folder root and a same-name episode NFO
# per file. Main parts take Season 1 in their numeric order;
# special/extra parts （特典） take Season 0, the specials
# season both servers understand.

_EPISODE_STEM_RE = re.compile(
    r"^(?P<base>.+?) S(?P<season>\d{1,2})E(?P<episode>\d{1,3})$")
_CD_STEM_RE = re.compile(r"^(?P<base>.+?)-CD(?P<index>\d{1,3})$",
                         re.IGNORECASE)
_SPECIAL_WORD_RE = re.compile(
    r"(?:^|[ ._\-])(sp|special|bonus|extra)"
    r"(?:[ ._\-]?(\d{1,2}))?(?=$|[ ._\-])", re.IGNORECASE)
_SPECIAL_CJK_TOKENS = ("特典", "番外")
_PART_NUM_RE = re.compile(
    r"(?:cd|disc|part|vol)[ ._\-]*(\d{1,3})$", re.IGNORECASE)
_TAIL_NUM_RE = re.compile(r"[ ._\-](\d{1,3})$")


def episode_stem_name(base, season, episode):
    """The library stem of one part of a TV-form work:
    ``<base> S01E02`` — the token shape 飞牛's own episode
    rows carry, with the work's identity as the prefix."""
    return f"{base} S{int(season):02d}E{int(episode):02d}"


def parse_episode_stem(stem):
    """(base, season, episode) for an episode-form stem, else
    None. The stem is the file name without directory or
    extension."""
    match = _EPISODE_STEM_RE.match(str(stem or ""))
    if not match:
        return None
    return (match.group("base"), int(match.group("season")),
            int(match.group("episode")))


def parse_cd_stem(stem):
    """(base, index) for a legacy ``<base>-CD<n>`` stem — the
    pre-RT36 multi-part naming — else None."""
    match = _CD_STEM_RE.match(str(stem or ""))
    if not match:
        return None
    return match.group("base"), int(match.group("index"))


def classify_part_name(stem):
    """Classify one part of a multi-part work from the name it
    is known by (its download-side file name where the ledger
    has one, else its library stem): ("special", num|None) for
    extra/bonus parts, ("main", num|None) for the work proper.

    Deliberately small rule set, driven by the real FC2 sale
    shapes: a trailing ``sp``/``special``/``bonus``/``extra``
    token or a 特典/番外 marker makes a special; a trailing
    part number (``-CD2``, ``part 2``, ``_1``) orders the main
    parts; anything else is a main part ordered by name. The
    number only ORDERS — episode numbers are assigned
    sequentially per season by episode_assignments, so a
    missing part never leaves a gap in the numbering."""
    text = str(stem or "")
    match = _SPECIAL_WORD_RE.search(text)
    if match:
        return "special", int(match.group(2)) if match.group(2) \
            else None
    if any(token in text for token in _SPECIAL_CJK_TOKENS):
        return "special", None
    match = _PART_NUM_RE.search(text)
    if match:
        return "main", int(match.group(1))
    match = _TAIL_NUM_RE.search(text)
    if match:
        return "main", int(match.group(1))
    return "main", None


def episode_assignments(names):
    """Assign (season, episode) to every part of a multi-part
    work. ``names`` are the parts' classification names in the
    caller's order (the organizer's sorted order); the result
    is a parallel list: main parts become Season 1 episodes
    1..N ordered by their part number when they carry one
    (name order otherwise), specials become Season 0 episodes
    1..N on the same ordering rule."""
    classified = [classify_part_name(name) for name in names]

    def order_key(item):
        index, (_kind, num) = item
        return (num is None, num or 0, index)

    result = [None] * len(names)
    mains = [(i, classified[i]) for i in range(len(names))
             if classified[i][0] == "main"]
    specials = [(i, classified[i]) for i in range(len(names))
                if classified[i][0] == "special"]
    for episode, (index, _c) in enumerate(
            sorted(mains, key=order_key), 1):
        result[index] = (1, episode)
    for episode, (index, _c) in enumerate(
            sorted(specials, key=order_key), 1):
        result[index] = (0, episode)
    return result


_DOMESTIC_91_PREFIX_RE = re.compile(
    r"^(91(?:KCM|BCM|YCM|XCM|CM|MS|TV))-")
_HAN_RE = re.compile(r"[㐀-䶿一-鿿]")
_KANA_ONLY_RE = re.compile(r"[぀-ヿ]")


def _code_alpha_prefix(code):
    """The maker prefix of a canonical code, skipping the
    numeric segment of amateur forms (200GANA-… → GANA). The
    domestic 91-series keeps its digits: the whole 91CM
    segment is the prefix, not the CM tail."""
    text = str(code or "").upper()
    match = _DOMESTIC_91_PREFIX_RE.match(text)
    if match:
        return match.group(1)
    match = re.match(r"^(?:\d{2,3})?([A-Z]{2,6})-", text)
    return match.group(1) if match else ""


def _code_shape(code):
    """The deciding shape of one canonical code: (lead, digits)
    where lead is the numeric maker segment of amateur forms
    (420HOI-195 → 420, None when the code opens with letters)
    and digits is the raw trailing digit segment, leading
    zeros kept (MD-0293 → "0293"; the 91CM-UN034 sub-series
    reports "034"). Digit length and value are category
    evidence (see the prefix tiers), so nothing is normalized
    away here."""
    text = str(code or "").upper()
    lead = None
    match = re.match(r"^(\d{2,3})[A-Z]{3,5}-", text)
    if match and not _DOMESTIC_91_PREFIX_RE.match(text):
        lead = int(match.group(1))
    match = re.search(r"-(?:UN)?(\d+)$", text)
    return lead, match.group(1) if match else ""


_HYBRID_CODE_RE = re.compile(r"^\d{2,3}([A-Z]{2,6}-\d+)$")


def hybrid_bare_code(code):
    """The bare form of a numeric-led amateur code
    (300MAAN-114 → MAAN-114), or None when the code is not
    numeric-led. The digit segment is the maker's MGStage
    label number; JavDB and ThePornDB often catalogue these
    titles WITHOUT it, so a definite miss on the full form
    earns one retry on the bare form (NAS isolation test
    2026-12-18: 300MAAN-114 missed on both sources while
    MAAN-114 is the stored number). Identity never changes —
    folder, ledger and NFO keep the entry's full code; this
    only names the second query spelling. The domestic
    91-series is excluded: there the digits are part of the
    maker prefix itself (91CM-173 is not CM-173)."""
    text = str(code or "").strip().upper()
    if _DOMESTIC_91_PREFIX_RE.match(text):
        return None
    match = _HYBRID_CODE_RE.match(text)
    return match.group(1) if match else None


def _code_identity_fold(text):
    """One code spelling folded for identity comparison:
    upper-case, and the FC2 PPV segment dropped (JavDB stores
    FC2-<digits> where the plugin's canonical form is
    FC2-PPV-<digits> — the same split javdb.search already
    translates at query time)."""
    folded = str(text or "").strip().upper()
    return re.sub(r"^FC2[- ]?PPV[- ]?", "FC2-", folded)


def returned_code_acceptable(returned, code):
    """Whether a scrape result's own code field may conclude
    the entry carrying ``code``: the full form, or — for a
    numeric-led code answered on its bare-form retry — the
    bare form. Anything else is another title's record and
    counts as a miss, never a conclusion. An absent code
    field is acceptable: both sources already exact-match
    the number inside their clients (javdb._search_host
    compares the stored number to the query, TPDB
    _code_matches likewise), and their normalized metadata
    carries no code field today — this guard pins the
    contract at the mixin boundary so a future field cannot
    silently reintroduce cross-title conclusions."""
    if not str(returned or "").strip():
        return True
    accepted = {_code_identity_fold(code)}
    bare = hybrid_bare_code(code)
    if bare:
        accepted.add(_code_identity_fold(bare))
    return _code_identity_fold(returned) in accepted


def _has_chinese_context(name):
    """Whether a filename carries Chinese context: Han
    characters without kana. A Japanese title's kanji always
    travel with kana, so kana presence vetoes the signal —
    MD-012 with a Japanese title stays Japanese, MD-012 with
    a Chinese title is 麻豆."""
    text = str(name or "")
    return bool(_HAN_RE.search(text)) \
        and not _KANA_ONLY_RE.search(text)


def adult_domestic_keyword(name):
    """The domestic maker keyword one filename carries, or
    None. Latin keywords match case-insensitively; SWAG
    additionally requires Chinese context. This only names
    the keyword — whether it decides the category (code-less,
    non-western, non-creator) is the category table's call."""
    text = str(name or "")
    lowered = text.lower()
    for keyword in DOMESTIC_NAME_KEYWORDS:
        if keyword.lower() not in lowered:
            continue
        if keyword == "SWAG" and not _has_chinese_context(text):
            continue
        return keyword
    return None


def western_release_parts(name):
    """Parse a western release filename's site and release date.

    The dominant release shape is ``Site.YY.MM.DD.Title.Words.…``
    (four-digit years also occur). Returns {"site", "date"} with
    the date normalized to YYYY-MM-DD, or None when the name does
    not carry that shape: no CJK titles, a real calendar date is
    required, and at least a site token plus two further latin
    tokens must surround it — anything weaker stays unrecognized
    rather than guessed at.
    """
    text = str(name or "")
    stem, ext = os.path.splitext(text)
    if ext.lower() in ADULT_VIDEO_EXTS:
        text = stem
    if _CJK_RE.search(text):
        return None
    match = _WESTERN_DATE_RE.search(text)
    if not match:
        return None
    year = 2000 + int(match.group(1) or match.group(2))
    try:
        date = datetime.date(year, int(match.group(3)),
                             int(match.group(4)))
    except ValueError:
        return None
    tokens = [tok for tok in re.split(r"[._\s]+", text) if tok]
    alpha = [tok for tok in tokens if re.fullmatch(r"[A-Za-z][A-Za-z'&.-]*", tok)]
    if len(alpha) < 3:
        return None
    site = alpha[0]
    if len(site) < 3:
        return None
    return {"site": site, "date": date.isoformat()}


_CREATOR_DATE8_RE = re.compile(r"(?<!\d)((?:19|20)\d{6})(?!\d)")


def creator_signature_of(name):
    """Parse a creator-platform filename signature:
    ``<creator><YYYYMMDD>_<title>`` (separators optional), the
    shape creator-platform downloads carry — the Runa name is
    the type specimen: るな組（Runa）20261010_初めての筆おろし解禁.

    Returns {"creator", "date", "title"} or None. The date must
    be a real calendar date (a random 8-digit run is not a
    signature), and both the creator and the title must be
    non-empty — a bare date or a bare name is not enough to
    identify a platform work."""
    text = _stem_of(name).strip()
    for match in _CREATOR_DATE8_RE.finditer(text):
        raw = match.group(1)
        try:
            date = datetime.date(
                int(raw[:4]), int(raw[4:6]), int(raw[6:8]))
        except ValueError:
            continue
        creator = text[:match.start()].strip(" _-　")
        title = text[match.end():].strip(" _-　")
        if creator and title:
            return {"creator": creator, "date": date.isoformat(),
                    "title": title}
    return None


# --- Category table: the ONE definition of every category ---
# feng 2026-12-18: categories may grow beyond the first list, so
# key, library folder name and the deciding rule live together
# in this single table, in display order. Scrape routing
# (adult_category_of), classify-by-category library folders,
# the locate fallback's folder set, stock re-sorting and the
# settings/README category list all derive from these rows —
# a new category is one new row here, and stock already in the
# library re-sorts itself through the classify migration.
#
# Each rule receives one context dict: name, code (uppercased,
# "" when code-less), prefix (the code's maker prefix), lead
# (the numeric maker segment of amateur forms, or None),
# digit_len / digit_value (the raw trailing digit segment's
# length and value — leading zeros are evidence), has_cjk
# (Chinese filename context), source (the scrape conclusion's
# source, or None) and the two settings-appendable prefix
# sets. Rules must stay mutually exclusive in table order:
# code-bearing entries are claimed by exactly one code row
# (the jav row excludes the FC2 / amateur / domestic shapes
# through the same predicates those rows use), a code-less
# western shape beats a creator signature, and a myfans
# conclusion beats the western shape. The domestic row also
# claims code-less entries by maker keyword — never against
# a code (the code decides), a western shape, a creator
# signature or a myfans conclusion. ``routing`` is the key
# scrape routing knows the row by; classify-only rows
# (creator / unknown) route as "unknown", so self-made and
# short-drama entries stay outside the scraping lines exactly
# as before. The unknown row's folder is 未知 (feng
# 2026-12-18): with classify-by-category on, an entry no
# source claims lands there on a filename fallback instead
# of staying out of the library; keyword-domestic entries
# land the same way in the 国产 folder.
def _amateur_match(ctx):
    """The amateur row's claim on one code, across the prefix
    tiers: unconditional, lead-limited, the DCV exception,
    and the settings supplement (unconditional)."""
    if not ctx["code"]:
        return False
    prefix = ctx["prefix"]
    if prefix in AMATEUR_CODE_PREFIXES \
            or prefix in ctx["extra_amateur"]:
        return True
    if AMATEUR_LEAD_PREFIXES.get(prefix) is not None:
        return ctx["lead"] == AMATEUR_LEAD_PREFIXES[prefix]
    if prefix == "DCV":
        return ctx["lead"] == AMATEUR_DCV_LEAD \
            or (ctx["lead"] is None and ctx["digit_len"] == 3)
    return False


def _domestic_code_match(ctx):
    """The domestic row's claim on one code, across the prefix
    tiers: unconditional, digit-length-limited,
    context/threshold, and the settings supplement
    (unconditional)."""
    if not ctx["code"]:
        return False
    prefix = ctx["prefix"]
    if prefix in DOMESTIC_CODE_PREFIXES \
            or prefix in ctx["extra_domestic"]:
        return True
    if prefix in DOMESTIC_DIGIT_LENGTH_PREFIXES:
        return ctx["digit_len"] == 4
    if prefix in DOMESTIC_CONTEXT_PREFIXES:
        threshold = DOMESTIC_CONTEXT_PREFIXES[prefix]
        return ctx["has_cjk"] or (
            threshold is not None
            and ctx["digit_value"] is not None
            and ctx["digit_value"] >= threshold)
    return False


def _domestic_match(ctx):
    """Domestic by code, or code-less by maker keyword. The
    keyword layer never overrides a code, a western shape, a
    creator signature or a myfans conclusion."""
    if _domestic_code_match(ctx):
        return True
    return not ctx["code"] \
        and ctx["source"] != "myfans" \
        and not western_parts(ctx["name"]) \
        and creator_signature_of(ctx["name"]) is None \
        and adult_domestic_keyword(ctx["name"]) is not None


ADULT_CATEGORY_TABLE = (
    {"key": "jav", "folder": "日系", "routing": "jav",
     "rule": lambda ctx: bool(ctx["code"])
     and not ctx["code"].startswith(("FC2-PPV-", "FC2-"))
     and not _amateur_match(ctx)
     and not _domestic_code_match(ctx)},
    {"key": "amateur", "folder": "素人", "routing": "amateur",
     "rule": _amateur_match},
    {"key": "fc2", "folder": "FC2", "routing": "fc2",
     "rule": lambda ctx: ctx["code"].startswith(
         ("FC2-PPV-", "FC2-"))},
    {"key": "domestic", "folder": "国产", "routing": "domestic",
     "rule": _domestic_match},
    {"key": "western", "folder": "欧美", "routing": "western",
     "rule": lambda ctx: not ctx["code"]
     and ctx["source"] != "myfans"
     and bool(western_parts(ctx["name"]))},
    {"key": "creator", "folder": "创作者", "routing": None,
     "rule": lambda ctx: ctx["source"] in ("myfans", "creator-pack")
     or (not ctx["code"]
         and creator_signature_of(ctx["name"]) is not None)},
    {"key": "other", "folder": "未知", "routing": None,
     "rule": lambda ctx: True},
)

# Derived views of the table — never restate the folder list.
ADULT_CATEGORY_FOLDER_NAMES = tuple(
    row["folder"] for row in ADULT_CATEGORY_TABLE)
ADULT_CATEGORY_FOLDERS = frozenset(ADULT_CATEGORY_FOLDER_NAMES)


def _adult_category_row(name, code, extra_domestic=(),
                        extra_amateur=(), source=None):
    code = str(code or "").upper()
    lead, digits = _code_shape(code)
    ctx = {"name": name, "code": code,
           "prefix": _code_alpha_prefix(code),
           "lead": lead,
           "digit_len": len(digits),
           "digit_value": int(digits) if digits else None,
           "has_cjk": _has_chinese_context(name),
           "source": source,
           "extra_domestic": extra_domestic or (),
           "extra_amateur": extra_amateur or ()}
    for row in ADULT_CATEGORY_TABLE:
        if row["rule"](ctx):
            return row
    return ADULT_CATEGORY_TABLE[-1]


def adult_category_of(name, code, extra_domestic=(), extra_amateur=()):
    """Classify one adult entry for scrape routing.

    Code-bearing entries classify by their code (FC2 / amateur /
    domestic / plain JAV) through the tiered maker-prefix base;
    a code-less entry is "domestic" when its filename carries a
    domestic maker keyword, "western" when it carries the
    western release shape, else "unknown" (self-made /
    short-drama entries stay outside the scraping lines
    entirely, as before). Keyword-domestic routing reads
    "domestic" like coded domestic — the gate still requires a
    code for the Javrate lookup, so keyword entries take the
    filename fallback and never spend a JavDB query.

    ``extra_domestic`` / ``extra_amateur`` are the
    settings-appendable classification prefixes (screening v2
    rule #9): extraction itself is prefix-agnostic, only
    classification eats prefix tables, so the appendable
    surface is exactly these two sets — a new domestic or
    amateur maker becomes a settings word instead of a code
    change. Pure prefix strings, never patterns, and they only
    ever ADD to the built-in sets.
    """
    row = _adult_category_row(name, code, extra_domestic,
                              extra_amateur)
    return row["routing"] or "unknown"


def adult_classify_category(name, code, extra_domestic=(),
                            extra_amateur=(), source=None):
    """The classify-by-category key for one entry: the routing
    categories plus creator (a myfans conclusion, or a code-less
    creator-signature name that is not western-shaped) and
    unknown (the 未知 folder) for everything no row claims. A
    code decides first; code-less, a domestic maker keyword,
    the western shape and the creator signature decide in
    table order."""
    return _adult_category_row(
        name, code, extra_domestic, extra_amateur, source)["key"]


def adult_category_folder(name, code, extra_domestic=(),
                          extra_amateur=(), source=None):
    """The library category folder for one entry, from the same
    table row adult_classify_category resolves."""
    return _adult_category_row(
        name, code, extra_domestic, extra_amateur, source)["folder"]


def frame_candidate_timestamps(duration):
    """Timestamps (seconds) to try for a domestic-fallback frame
    grab, most promising first. The first three keep the original
    15% / 30% / 8% picks — deep enough to skip intros, logos and
    black leaders, shallow enough to stay inside the programme;
    the rest spread out to 60% so the face-aware scan (feng
    2026-12-03: 抽帧也要用人脸把关) has enough of the programme
    to find a frame that actually shows the performer. Fixed
    offsets when the duration could not be probed (grabs past
    the end simply fail and are skipped). Pure arithmetic; the
    caller owns every side effect."""
    try:
        total = float(duration or 0)
    except (TypeError, ValueError):
        total = 0.0
    if total > 0:
        return [total * fraction for fraction in
                (0.15, 0.30, 0.08, 0.45, 0.22, 0.60, 0.05, 0.38)]
    return [120.0, 300.0, 60.0, 600.0, 900.0, 180.0, 1500.0, 45.0]


# The source sites the western line's third tier can read
# (2026-12-04): the release's own site, when the name says
# which one it is. Keys are the site tokens as they appear in
# release names; values are the provenance names the tier
# records (meta source / poster_source / NFO uniqueid type).
WESTERN_SITE_HINTS = {"pornhub": "pornhub", "faphouse": "faphouse"}


def western_site_hint(name):
    """The source-site hint a western release name carries, or
    None. Two name shapes carry one: the trailing watermark
    suffix of a descriptive portal title ("... - Pornhub.com")
    and the leading site token of a canonical release name
    ("FapHouse.26.05.22.…"). A name that names no known site
    gives the source-site tier nothing to query — the tier is
    skipped, never guessed at another site."""
    match = _SITE_SUFFIX_RE.search(_stem_of(name))
    if match:
        hint = WESTERN_SITE_HINTS.get(match.group(1).lower())
        if hint:
            return hint
    parts = western_release_parts(name)
    if parts:
        return WESTERN_SITE_HINTS.get(parts["site"].lower())
    return None


def western_performer_candidates(name):
    """Candidate lead-performer names from a canonical western
    release name, most likely first.

    Scene releases order the name Site.Date.Performer(s).Title…,
    so the performer segment leads the post-date token stream;
    where it ends and the title begins is NOT decidable from the
    name alone. These are therefore candidates only — a caller
    must confirm each against a source (TPDB /performers exact
    match) before using one. Descriptive date-less names get no
    candidates: their performer, if named at all, sits mid-title.
    """
    parts = western_release_parts(name)
    if not parts:
        return []
    text = _stem_of(name)
    text = _WESTERN_DATE_RE.sub(" ", text, count=1)
    text = re.sub(r"^[\s._-]*" + re.escape(parts["site"]) + r"(?=[\s._-])",
                  " ", text, count=1)
    tokens = []
    for tok in re.split(r"[._\s]+", text):
        if not tok:
            continue
        if re.fullmatch(r"[A-Za-z][A-Za-z'-]*", tok):
            tokens.append(tok)
        else:
            break
    out = []
    for count in (2, 3, 1):
        if len(tokens) >= count:
            candidate = " ".join(tokens[:count])
            if candidate not in out:
                out.append(candidate)
    return out


def western_fallback_meta(name):
    """Filename fallback for a western release no source indexes.

    Site and date come from the release name itself (see
    western_release_parts); the title is what remains after those
    are stripped, via the shared filename parser. Descriptive
    portal titles carry no date — only the watermark site, when
    present, becomes the maker. Actors are NOT guessed from
    western filenames — the names in them are not reliably
    delimited — and no score or plot is invented.
    """
    parts = western_release_parts(name)
    text = str(name or "")
    if parts:
        text = _WESTERN_DATE_RE.sub(" ", text, count=1)
        text = re.sub(r"^[\s._-]*" + re.escape(parts["site"]) + r"(?=[\s._-])",
                      " ", text, count=1)
    else:
        parts = western_descriptive_parts(name)
        text = strip_site_suffix(_stem_of(text))
    fb = fallback_meta_from_name(text, None)
    meta = {"title": fb["title"], "actors": [],
            "source": fb.get("source") or "filename"}
    if parts:
        if parts.get("site"):
            meta["maker"] = parts["site"]
        if parts.get("date"):
            meta["date"] = parts["date"]
    return meta


_UNKNOWN_EDGE_TOKENS = frozenset({
    "字幕版", "中字版", "完整版", "无删减版", "高清版",
    "珍藏版", "修复版",
})


def unknown_meta_from_name(name):
    """Filename fallback for an entry no category claims.

    Korean, self-shot and similar titles have no scrape source
    behind them; with classify-by-category on they land in the
    未知 folder on this record (feng 2026-12-18) instead of
    staying out of the library. The title is the entry name
    cleaned of release machinery only — extension, site
    watermarks at either edge, bracket punctuation (the text
    inside brackets is title substance here, so it is kept,
    unlike the coded fallback where brackets carry promo
    text), and the shared tech-token set — with the descriptive
    body kept whole. No actor is guessed from the name and no
    score, plot or date is invented; the record declares the
    filename namespace, exactly like the coded and western
    filename fallbacks.
    """
    text = _stem_of(name)
    text = re.sub(
        r"^[A-Za-z0-9.-]+\.(?:com|net|org|cc|xyz|tv)@",
        "", text, flags=re.IGNORECASE)
    text = strip_site_suffix(text)
    text = re.sub(r"[【】\[\]（）()]", " ", text)
    fb = fallback_meta_from_name(text, None)
    title = str(fb.get("title") or "").strip()
    tokens = title.split()
    while tokens and tokens[0] in _UNKNOWN_EDGE_TOKENS:
        tokens.pop(0)
    while tokens and tokens[-1] in _UNKNOWN_EDGE_TOKENS:
        tokens.pop()
    title = " ".join(tokens).strip() or _stem_of(name)
    return {"title": title, "actors": [], "source": "filename"}


def _xml_safe(value):
    text = str(value or "")
    text = "".join(ch for ch in text if ch in "\t\n\r" or " " <= ch <= "\ud7ff" or "\ue000" <= ch <= "\ufffd")
    return escape(text)


_FALLBACK_TECH_TOKENS = frozenset({
    "原盘压制", "压制", "中字", "中文字幕", "字幕", "无码", "有码", "破解",
    "流出", "未删减", "高清", "HD", "FHD", "UHD", "4K", "8K",
    "2160P", "1080P", "720P", "480P", "XXX",
    "X264", "X265", "H264", "H265", "HEVC", "AVC", "WEB-DL", "WEBDL",
    # Container formats are tech tokens too — the code extractor's
    # _STOP_CODES already treats them that way; a bare "MP4" left
    # in a fallback title is a leftover, never title text.
    "MP4", "MKV", "WMV", "AVI", "MOV", "M4V",
})

# A container token glued to its release group ("MP4-edsmith",
# "MP4-KTR"): the whole compound is release machinery, not title.
_TECH_GROUP_TOKEN_RE = re.compile(
    r"(?:MP4|MKV|WMV|AVI|MOV|M4V)-[A-Za-z0-9]+", re.IGNORECASE)


def fallback_meta_from_name(name, code):
    """Best-effort local metadata for a number no source indexes.

    Built ONLY from the download entry's own file name: the catalog
    number and release tech tokens are stripped, what remains is the
    title; when the remainder starts with a short CJK token (the
    uploader convention 番号 演员 标题…), that token is also listed
    as the actor. Nothing is invented — no score, no plot, no date;
    fields without a source stay absent so a later real scrape can
    replace this wholesale.
    """
    text = str(name or "")
    stem, ext = os.path.splitext(text)
    if ext.lower() in ADULT_VIDEO_EXTS:
        text = stem
    text = re.sub(r"【[^】]*】|\[[^\]]*\]|（[^）]*）|\([^)]*\)", " ", text)
    if code:
        # The -C/-U/-UC release suffix (Chinese-subtitled /
        # uncensored edition) glued to the code is release
        # machinery, not title text (screening v2 rule #5,
        # reduced form): trimmed here, inside fallback-title
        # cleaning ONLY — extraction never needed it (the
        # suffix sits after the digit run, outside every
        # pattern) and no suffix attribute is recorded in any
        # meta (D6 reversed: cn_sub has no consumer anywhere;
        # unread meta is dead weight).
        spellings = "|".join(
            re.escape(s) for s in sorted(
                {code, code.replace("-", "")}, key=len, reverse=True))
        text = re.sub("(" + spellings + r")[-_](?:UC|C|U)(?![A-Z0-9])",
                      r"\1", text, flags=re.IGNORECASE)
        text = re.sub(re.escape(code), " ", text, flags=re.IGNORECASE)
        text = re.sub(re.escape(code.replace("-", "")), " ",
                      text, flags=re.IGNORECASE)
    # Release names separate fields with dots as often as with
    # spaces ("LAFBD-41.大桥未久 - ラフォーレ ガール Vol.41 ...");
    # split on both, keeping "Vol.41"-style volume markers whole.
    text = re.sub(r"(?i)\bvol\.?\s*(\d+)", "Vol\x00\\1", text)
    tokens = [tok.replace("\x00", ".")
              for tok in re.split(r"[\s._·・]+", text) if tok]
    # The token set holds only caseless CJK entries and uppercase
    # ASCII, so the upper() check alone decides (review S-15).
    kept = [tok for tok in tokens
            if tok.upper() not in _FALLBACK_TECH_TOKENS
            and not _TECH_GROUP_TOKEN_RE.fullmatch(tok)
            and tok not in ("-", "—", "|")]
    # A trailing repeat of the leading token is the uploader's
    # actress credit line, not part of the title.
    if len(kept) >= 3 and kept[-1] == kept[0]:
        kept.pop()
    title = " ".join(kept).strip() or code
    actors = []
    if len(kept) >= 2:
        first = kept[0]
        if 2 <= len(first) <= 6 and re.fullmatch(r"[぀-ヿ一-鿿]+", first):
            actors = [first]
    # Provenance for the NFO uniqueid: a record concluded locally
    # from the file name declares the filename namespace instead
    # of borrowing the javdb one (see serialize_nfo; mirrors the
    # source marker TPDB normalization carries).
    return {"title": title, "actors": actors, "source": "filename"}


_KANA_RE = re.compile(r"[぀-ヿ]")
_RESIDUE_DIGIT_RE = re.compile(r"(?<!\d)(\d{5,}(?:[-_]\d{1,4})?)(?!\d)")


def residue_search_token(name):
    """The token the JavDB residue route searches for a
    code-less title no other route claims (feng 2026-12-04:
    残差走 JavDB). Two shapes only, both RAW — no
    transformation rules of any kind:
    - the name's first digit sequence as-is, separator
      included (the uncensored sites' date-form numbers —
      carib 123456-789 and kin — are the type case: screening
      deliberately carries NO dictionary for them after D7
      was rejected, so the digits go to the database exactly
      as written);
    - otherwise the cleaned filename title, when the name is
      Japanese-leaning (carries kana). A han-only name is not
      Japanese-leaning: pure-Chinese no-code titles (short
      dramas, self-made) stay outside the plugin's scraping
      scope by standing rule and earn no query.
    The conclusion gate is the JavDB client's own exact
    match — a search concludes only when a result's number
    EQUALS this token — so a token that matches nothing costs
    one paced query per ladder cycle and changes nothing."""
    text = _stem_of(name)
    match = _RESIDUE_DIGIT_RE.search(text)
    if match:
        return match.group(1)
    if not _KANA_RE.search(text):
        return None
    return fallback_meta_from_name(text, None).get("title") or None


def serialize_nfo(meta, code, actor_thumbs=None):
    """Build a Kodi-style movie NFO document without touching the filesystem.

    ``actor_thumbs`` maps actor names to local image paths; when a name
    has one, the actor element carries a ``<thumb>`` with that path
    (飞牛 reads the local file into its own image store at ingest).
    """
    return _serialize_nfo_doc(meta, code, actor_thumbs, "movie")


def serialize_tvshow_nfo(meta, code, actor_thumbs=None):
    """The series-level NFO for a multi-part work shipped in TV
    form (RT36): the same field set the movie NFO carries — the
    work's title, plot, date, studio, rating, actors and the
    concluding source's uniqueid — under a ``<tvshow>`` root, so
    the media server builds ONE series item for the folder."""
    return _serialize_nfo_doc(meta, code, actor_thumbs, "tvshow")


def serialize_episode_nfo(meta, code, season, episode,
                          actor_thumbs=None):
    """One episode's same-name NFO for a TV-form work (RT36):
    the work's identity fields plus this file's season/episode
    numbering, under an ``<episodedetails>`` root. The uniqueid
    stays off the episode documents — it names the WORK and
    lives on the tvshow NFO alone; repeating it per episode
    would hand every episode the same provider id."""
    return _serialize_nfo_doc(meta, code, actor_thumbs,
                              "episodedetails", (season, episode))


def _serialize_nfo_doc(meta, code, actor_thumbs, root, episode=None):
    meta = meta or {}
    title_zh = str(meta.get("title_zh") or "").strip()
    title = _xml_safe(title_zh or meta.get("title") or code)
    parts = ['<?xml version="1.0" encoding="UTF-8"?>', f"<{root}>"]
    parts.append(f"<title>{title}</title>")
    original = str(meta.get("original_title") or "").strip()
    if not original and title_zh and meta.get("title"):
        original = str(meta["title"]).strip()
    if original:
        parts.append(f"<originaltitle>{_xml_safe(original)}</originaltitle>")
    if episode is not None:
        parts.append(f"<season>{int(episode[0])}</season>")
        parts.append(f"<episode>{int(episode[1])}</episode>")
    plot = str(meta.get("plot") or "").strip()
    if plot:
        parts.append(f"<plot>{_xml_safe(plot)}</plot>")
        parts.append(f"<outline>{_xml_safe(plot)}</outline>")
    # Validate the date before it reaches the NFO (review S-7): this
    # function is the last gate before disk, and upstream fields come
    # from three external parsers. Anything that is not a real
    # calendar date in YYYY-MM-DD form is omitted, not passed through.
    date = str(meta.get("date") or "")
    date_ok = False
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
        try:
            datetime.date(int(date[0:4]), int(date[5:7]), int(date[8:10]))
            date_ok = True
        except ValueError:
            date_ok = False
    if date_ok and episode is not None:
        parts.append(f"<aired>{_xml_safe(date)}</aired>")
    elif date_ok:
        parts.append(f"<premiered>{_xml_safe(date)}</premiered>")
        parts.append(f"<year>{_xml_safe(date[:4])}</year>")
    for key, tag in (("maker", "studio"), ("series", "set")):
        if meta.get(key):
            parts.append(f"<{tag}>{_xml_safe(meta[key])}</{tag}>")
    try:
        score = float(meta.get("score") or 0)
    except (TypeError, ValueError):
        score = 0.0
    # Review S-7: reject non-finite and out-of-scale values instead of
    # writing them verbatim (float("inf") used to pass the > 0 check;
    # a stale 10-scale value would silently mix scales in one library).
    if not math.isfinite(score) or score > 5:
        score = 0.0
    if score > 0:
        # Write the raw JavDB score (0-5) verbatim — feng's choice
        # 2026-11-28: no rescaling to 飞牛's 0-10 convention, the number
        # in the library must be the number JavDB shows. 飞牛's NFO
        # parser copies the value into vote_average as-is (verified
        # 2026-11-28).
        rating = f"{score:.2f}".rstrip("0").rstrip(".")
        parts.append(f"<rating>{rating}</rating>")
        # Review S-6: the nested block must declare the same scale as
        # the value it carries — it still said max="10" from the
        # retired rescaling era while the value has been the raw
        # 5-point score since 2026-11-28, so any Kodi-style reader of
        # the nested block halved every score.
        parts.append(
            f'<ratings><rating name="javdb" max="5" default="true">'
            f"{rating}</rating></ratings>")
    if episode is None:
        # The uniqueid names the source that concluded this record:
        # a ThePornDB-concluded entry must not claim the javdb
        # namespace (its id is TPDB's own scene id when the record
        # carries one, else the catalogue code TPDB matched on), a
        # Javrate-concluded entry likewise declares its own
        # namespace with the record's GUID, and a filename-fallback
        # entry — concluded locally from the entry's own name, with
        # no source behind it — declares the filename namespace,
        # keeping the same identifier value.
        source = str(meta.get("source") or "")
        if source == "theporndb":
            tpdb_id = str(meta.get("tpdb_id") or "").strip()
            parts.append(
                f'<uniqueid type="theporndb">'
                f'{_xml_safe(tpdb_id or code)}</uniqueid>')
        elif source == "javrate":
            javrate_id = str(meta.get("javrate_id") or "").strip()
            parts.append(
                f'<uniqueid type="javrate">'
                f'{_xml_safe(javrate_id or code)}</uniqueid>')
        elif source in ("pornhub", "faphouse"):
            # A source-site completion (the western fallback tier
            # that reads the title's own video page on the site the
            # release came from): the uniqueid declares that site's
            # namespace with the site's own video id — never the
            # javdb/theporndb namespaces it did not come from.
            site_id = str(meta.get("site_id") or "").strip()
            parts.append(
                f'<uniqueid type="{source}">'
                f'{_xml_safe(site_id or code)}</uniqueid>')
        elif source == "myfans":
            # A creator-platform conclusion (the no-code entry):
            # the uniqueid declares the MyFans namespace with the
            # post UUID the official cover URL carries — the
            # platform's own identity for the work. Never the javdb
            # namespace: the entry has no catalogue code at all.
            myfans_id = str(meta.get("myfans_id") or "").strip()
            parts.append(
                f'<uniqueid type="myfans">'
                f'{_xml_safe(myfans_id or code)}</uniqueid>')
        elif source == "filename":
            parts.append(
                f'<uniqueid type="filename">{_xml_safe(code)}</uniqueid>')
        else:
            parts.append(f'<uniqueid type="javdb">{_xml_safe(code)}</uniqueid>')
    # Review S-8: coerce container types — a bare string used to be
    # iterated character by character into single-character actors.
    def _as_list(value):
        if isinstance(value, str):
            return [value] if value else []
        if isinstance(value, (list, tuple)):
            return list(value)
        return []

    for actor in _as_list(meta.get("actors")):
        thumb = (actor_thumbs or {}).get(actor)
        if thumb:
            parts.append(
                f"<actor><name>{_xml_safe(actor)}</name><type>Actor</type>"
                f"<thumb>{_xml_safe(thumb)}</thumb></actor>")
        else:
            parts.append(f"<actor><name>{_xml_safe(actor)}</name><type>Actor</type></actor>")
    for genre in _as_list(meta.get("tags")):
        parts.append(f"<genre>{_xml_safe(genre)}</genre>")
    parts.append(f"</{root}>")
    return "\n".join(parts)
