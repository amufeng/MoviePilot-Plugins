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

_STOP_CODES = frozenset({
    "H264", "H265", "X264", "X265", "HEVC", "AVC", "AAC", "DTS",
    "WEB", "BLURAY", "DDP", "MP4", "MKV",
})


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


def atomic_write_text(path, text):
    atomic_write_bytes(path, text.encode("utf-8"))


def adult_code_of(text):
    """Extract a normalized catalog number from a title or path component."""
    value = (text or "").upper()
    # Strip a leading site-watermark prefix ("HHD800.COM@ABC-123",
    # review S-14): the old (?!\.COM) lookahead sat after the digits
    # and could never exclude the watermark-glued form it was written
    # for, because there .COM appears BEFORE the code.
    value = re.sub(r"^[A-Z0-9.-]+\.(?:COM|NET|ORG|CC|XYZ|TV)@", "", value)
    match = re.search(r"FC2[- ]?PPV[- ]?(\d{5,7})(?!\d)", value)
    if match:
        return "FC2-PPV-" + match.group(1)
    match = re.search(r"(?<![A-Z0-9])([A-Z]{2,6})[-_](\d{2,5})(?![0-9])", value)
    if match and match.group(1) not in _STOP_CODES:
        return f"{match.group(1)}-{match.group(2)}"
    match = re.search(r"(?<![A-Z0-9])(\d{2,3})([A-Z]{3,5})[-_](\d{2,5})(?![0-9])", value)
    if match and match.group(2) not in _STOP_CODES:
        return f"{match.group(1)}{match.group(2)}-{match.group(3)}"
    match = re.search(r"(?<![A-Z0-9])([A-Z]{2,6})(\d{3,5})(?![0-9])(?!\.COM)", value)
    if match and match.group(1) not in _STOP_CODES:
        return f"{match.group(1)}-{match.group(2)}"
    return None


def _xml_safe(value):
    text = str(value or "")
    text = "".join(ch for ch in text if ch in "\t\n\r" or " " <= ch <= "\ud7ff" or "\ue000" <= ch <= "\ufffd")
    return escape(text)


_FALLBACK_TECH_TOKENS = frozenset({
    "原盘压制", "压制", "中字", "中文字幕", "字幕", "无码", "有码", "破解",
    "流出", "未删减", "高清", "HD", "FHD", "UHD", "4K", "8K",
    "2160P", "1080P", "720P", "480P", "XXX",
    "X264", "X265", "H264", "H265", "HEVC", "AVC", "WEB-DL", "WEBDL",
})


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
    return {"title": title, "actors": actors}


def serialize_nfo(meta, code, actor_thumbs=None):
    """Build a Kodi-style movie NFO document without touching the filesystem.

    ``actor_thumbs`` maps actor names to local image paths; when a name
    has one, the actor element carries a ``<thumb>`` with that path
    (飞牛 reads the local file into its own image store at ingest).
    """
    meta = meta or {}
    title_zh = str(meta.get("title_zh") or "").strip()
    title = _xml_safe(title_zh or meta.get("title") or code)
    parts = ['<?xml version="1.0" encoding="UTF-8"?>', "<movie>"]
    parts.append(f"<title>{title}</title>")
    original = str(meta.get("original_title") or "").strip()
    if not original and title_zh and meta.get("title"):
        original = str(meta["title"]).strip()
    if original:
        parts.append(f"<originaltitle>{_xml_safe(original)}</originaltitle>")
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
    if date_ok:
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
    parts.append("</movie>")
    return "\n".join(parts)
