# -*- coding: utf-8 -*-
"""发布名解析（v0.9.105）：洗版换代确认时，新旧两版的信息
只从文件名/文件夹名（种子发布名）里认标记——制作组、源、
分辨率、编码、码率、字幕是核心项，另有一组开放的特性标记
（HDR/杜比视界/全景声/DTS:X/TrueHD、PROPER/REPACK/完整版
等音画规格与发布标记）：文件名里实际解析出什么就显示什么，
没有的项直接缺席。绝不编、绝不拿媒体探测去补（feng
2026-12-01 定：信息在文件名上解析，不要摊开；标签不做成
固定字段表，按文件名实际解析）。纯函数，无副作用。

v0.9.106：字幕不再单独成列展示（feng 2026-12-01 定）——
解析照常保留 subtitles 数据，但展示层不出普通字幕标记；
只有「特效字幕」作为特性标记进特性列。
"""
import os
import re

# 文件名分辨率标记：只认明确写法，不猜。裸数字（1920/3840）
# 会与年份撞车，只认带 p 的档位、4K/UHD 与完整尺寸串。
RESOLUTION_MARKERS = (
    (2160, ("2160p", "3840x2160", "3840×2160", "4k", "uhd")),
    (1440, ("1440p",)),
    (1080, ("1080p", "1920x1080", "1920×1080", "fhd")),
    (720, ("720p", "1280x720", "1280×720")),
    (576, ("576p",)),
    (480, ("480p",)),
)


def parse_resolution(name):
    """从文件名解析分辨率档位，返回档位数值（如 2160），
    解析不出返回 None。"""
    text = os.path.basename(name or "").lower()
    if not text:
        return None
    for rank, markers in RESOLUTION_MARKERS:
        if any(marker in text for marker in markers):
            return rank
    return None


# 源：顺序即优先级——Remux 的发布名里通常也带 BluRay，
# 必须先认 Remux；WEB-DL 先于 WEBRip 无关紧要（标记不互含）。
_SOURCE_MARKERS = (
    ("Remux", ("remux",)),
    ("BluRay", ("blu-ray", "bluray", "bdrip", "bd-rip", "bdmv")),
    ("WEB-DL", ("web-dl", "webdl")),
    ("WEBRip", ("webrip", "web-rip")),
    ("HDTV", ("hdtv",)),
    ("DVDRip", ("dvdrip", "dvd-rip")),
    ("HD-DVD", ("hddvd", "hd-dvd")),
)

_CODEC_MARKERS = (
    ("x265", ("x265",)),
    ("x264", ("x264",)),
    ("HEVC", ("hevc", "h.265", "h265")),
    ("AVC", ("avc", "h.264", "h264")),
    ("AV1", ("av1",)),
    ("VC-1", ("vc-1", "vc1")),
    ("MPEG-2", ("mpeg2", "mpeg-2")),
)

# 码率数字不能紧贴字母/数字：否则「x264.20Mbps」会被吃成
# 「264.20Mbps」。点号分隔的「.20Mbps」是正经写法，放行。
_BITRATE_RE = re.compile(
    r"(?<![A-Za-z0-9])(\d+(?:\.\d+)?)\s*(mbps|mb/s|mbit/s|kbps|kb/s)",
    re.IGNORECASE)


def _tokens(text):
    return [t for t in re.split(r"[^a-z0-9]+", (text or "").lower()) if t]


def _parse_codec(text):
    lower = (text or "").lower()
    base = None
    for label, markers in _CODEC_MARKERS:
        if any(marker in lower for marker in markers):
            base = label
            break
    bits = []
    if base:
        bits.append(base)
    depth = re.search(r"(12|10|8)\s?-?bit", lower)
    if depth:
        bits.append(f"{depth.group(1)}bit")
    return " ".join(bits) or None


def _parse_bitrate(text):
    match = _BITRATE_RE.search(text or "")
    if not match:
        return None
    number, unit = match.group(1), match.group(2).lower()
    unit = "Kbps" if unit.startswith("kb") else "Mbps"
    return f"{number}{unit}"


# 特性标记（开放集，feng 2026-12-01 16:39 定）：不做固定
# 字段表——文件名里认得出什么音画规格/发布标记就收什么，
# 按在文件名中出现的先后排序。同族只留最具体的一个
# （有 HDR10+ 就不再出 HDR10/HDR；有 DTS:X / DTS-HD MA
# 就不再出光秃秃的 DTS）。剧情词、年份、语言代码不在表里，
# 不会误收。
_FEATURE_RULES = (
    ("HDR10+", r"hdr10\+|hdr10plus"),
    ("HDR10", r"hdr10"),
    ("HDR", r"(?<![a-z0-9])hdr(?![a-z0-9])"),
    ("HLG", r"(?<![a-z0-9])hlg(?![a-z0-9])"),
    ("杜比视界", r"dovi|dolby[\s.]?vision|(?<![a-z0-9])dv(?![a-z0-9])"),
    ("杜比全景声", r"atmos"),
    ("DTS:X", r"dts[:.\-_ ]?x(?![a-z0-9])"),
    ("DTS-HD MA", r"dts[.\- ]?hd[.\- ]?ma|dtshdma"),
    ("DTS", r"(?<![a-z0-9])dts(?![a-z0-9])"),
    ("TrueHD", r"true[.\- ]?hd"),
    ("LPCM", r"lpcm"),
    ("DDP", r"(?<![a-z0-9])ddp(?![a-z])|eac3|e[\- ]ac[\- ]3|dd\+"),
    ("特效字幕", "特效字幕"),
    ("PROPER", r"(?<![a-z0-9])proper(?![a-z0-9])"),
    ("REPACK", r"(?<![a-z0-9])repack(?![a-z0-9])"),
    ("COMPLETE", r"(?<![a-z0-9])complete(?![a-z0-9])"),
    ("完整版", "完整版"),
)

_FEATURE_SUPPRESSED_BY = {
    "HDR10": ("HDR10+",),
    "HDR": ("HDR10+", "HDR10"),
    "DTS": ("DTS:X", "DTS-HD MA"),
}


def _parse_features(text):
    lower = (text or "").lower()
    found = {}
    for label, pattern in _FEATURE_RULES:
        match = re.search(pattern, lower)
        if match:
            found[label] = match.start()
    for label, suppressors in _FEATURE_SUPPRESSED_BY.items():
        if label in found and any(s in found for s in suppressors):
            found.pop(label)
    return [label for label, _pos in
            sorted(found.items(), key=lambda kv: kv[1])]


# 字幕：复合标记先行，命中后它覆盖的概念不再重复出简单标签
# （「中英双字」命中就不再另出「中字」「英字」）。英文标记
# CHS/CHT/ENG 按词元认，避免撞进别的单词里。
_SUBTITLE_RULES = (
    ("中英双字", ("中英双字",), (), {"中", "英", "双"}),
    ("简繁双字", ("简繁双字", "简繁双语"), (), {"简", "繁", "双"}),
    ("双语", ("双语",), (), {"双"}),
    ("中字", ("中字",), (), {"中"}),
    ("简中", ("简中",), ("chs",), {"简"}),
    ("繁中", ("繁中",), ("cht",), {"繁"}),
    ("英字", ("英字",), ("eng",), {"英"}),
)


def _parse_subtitles(text):
    tokens = set(_tokens(text))
    covered, labels = set(), []
    for label, substrings, token_markers, concepts in _SUBTITLE_RULES:
        if concepts <= covered:
            continue
        if any(s in text for s in substrings) \
                or any(t in tokens for t in token_markers):
            labels.append(label)
            covered |= concepts
            if len(labels) >= 2:
                break
    return labels


# 制作组：发布名尾部「-GROUP」最标准，其次结尾/开头的方括号
# 组名。结尾恰好是 WEB-DL、分辨率、编码、剪辑版标记这类词时
# 不是组名，宁可不出也不误报。
_GROUP_DENY = {
    "DL", "RIP", "REMUX", "WEB", "BD", "HDR", "DV", "HEVC",
    "AVC", "264", "265", "X264", "X265", "UHD", "FHD", "HDTV",
    "BLURAY", "WEBDL", "WEBRIP", "BDRIP", "DVDRIP",
    "EXTENDED", "UNRATED", "REMASTERED", "THEATRICAL", "CUT",
    "FINAL", "PROPER", "REPACK", "LIMITED", "INTERNAL",
}


def _group_candidate(token):
    if not token or len(token) < 2 or len(token) > 24:
        return None
    if not any(ch.isalpha() for ch in token):
        return None
    if token.upper() in _GROUP_DENY:
        return None
    if re.fullmatch(r"\d{3,4}p", token.lower()):
        return None
    return token


def _parse_group(text):
    stem = re.sub(r"\.[A-Za-z0-9]{2,4}$", "", text or "")
    match = re.search(r"[-@]([A-Za-z0-9&]+)\s*$", stem)
    candidate = _group_candidate(match.group(1)) if match else None
    if candidate:
        return candidate
    match = re.search(r"[\[【]([A-Za-z0-9&._-]{2,24})[\]】]\s*$", stem)
    candidate = _group_candidate(match.group(1)) if match else None
    if candidate:
        return candidate
    match = re.match(r"\s*[\[【]([A-Za-z0-9&._-]{2,24})[\]】]", stem)
    return _group_candidate(match.group(1)) if match else None


def parse_release(text):
    """解析一个发布名（文件名或文件夹名），返回标签字段 dict：
    group/source/resolution/codec/bitrate/features/subtitles。
    认不出的字段为 None（列表型字段为空列表），绝不猜。"""
    name = os.path.basename(str(text or ""))
    lower = name.lower()
    source = None
    for label, markers in _SOURCE_MARKERS:
        if any(marker in lower for marker in markers):
            source = label
            break
    return {
        "group": _parse_group(name),
        "source": source,
        "resolution": parse_resolution(name),
        "codec": _parse_codec(name),
        "bitrate": _parse_bitrate(name),
        "features": _parse_features(name),
        "subtitles": _parse_subtitles(name),
    }


def parse_release_for_path(path):
    """按文件路径解析发布名标签：文件名优先，缺的字段再拿
    父文件夹名补——剧集包里单集文件名常常只有集号，完整的
    发布名在文件夹上。"""
    tags = parse_release(path)
    if not path:
        return tags
    parent = os.path.basename(os.path.dirname(str(path)))
    if not parent:
        return tags
    missing = [k for k, v in tags.items() if not v]
    if not missing:
        return tags
    parent_tags = parse_release(parent)
    for key in missing:
        if parent_tags.get(key):
            tags[key] = parent_tags[key]
    return tags


# ============================================================
# 新旧版本比较（v0.9.108）：与 MP 过滤规则组同源打分——
# feng 2026-12-01 17:33 定：MP 里配一个典型过滤规则组作为
# 洗版判定标准，浣熊据此自动处理。判定 = 把 MP 洗版规则组
# 的档位串拿来给新旧两侧打分（命中档位越靠前分越高，首档
# 100 分，与 MP filter/__get_order 同口径），高分胜；同分
# 再按既有细则（体积 ≥1.5 倍定胜负，仍不分默认新版胜）。
# 运行时优先读 MP 当前的洗版规则组（linkage_mixin
# ._effective_rule_group），读不到才用下面这份内置镜像——
# 镜像与 2026-12-01 在 MP 里配置的「典型洗版」规则组逐字
# 一致，改 MP 规则组时以运行时读取为准，镜像只作兜底，
# 两边不一致时要在版本说明里注明并同步。
#
# 档位设计（参照 MP 源码示例串的官方次序：分辨率最外层 →
# 来源形态 → 编码 → 杜比视界/HDR → 字幕兜底）：每个分辨率
# 带（4K → 1080P → 720P）内原盘/Remux 最高（社区常规；
# 示例串排除原盘是其作者的兼容性偏好，与示例的这一处不
# 同在此注明），其次蓝光压制（H265 再细分杜比视界/HDR/
# Atmos），再 WEB-DL，最后本带任意来源；带外兜底按来源
# 粗分，末尾特效字幕、中字。只用文件名解析能评的原子：
# 配音（CNVOI）、60FPS、官种、免费等原子文件名解析定不
# 了，不进档位串。纯函数，无副作用。
# ============================================================

DEFAULT_RULE_GROUP_NAME = "典型洗版"


def _band_tiers(res):
    return [
        f"{res} & (BLU | REMUX) & DOLBY",
        f"{res} & (BLU | REMUX) & HDR",
        f"{res} & (BLU | REMUX)",
        f"{res} & BLURAY & H265 & DOLBY",
        f"{res} & BLURAY & H265 & HDR",
        f"{res} & BLURAY & H265",
        f"{res} & BLURAY & DOLBY",
        f"{res} & BLURAY & HDR",
        f"{res} & BLURAY & ATMOS",
        f"{res} & BLURAY",
        f"{res} & WEBDL & H265 & DOLBY",
        f"{res} & WEBDL & H265 & HDR",
        f"{res} & WEBDL & H265",
        f"{res} & WEBDL & DOLBY",
        f"{res} & WEBDL & HDR",
        f"{res} & WEBDL & ATMOS",
        f"{res} & WEBDL",
        f"{res} & H265",
        f"{res}",
    ]


DEFAULT_RULE_STRING = " > ".join(
    _band_tiers("4K") + _band_tiers("1080P") + _band_tiers("720P")
    + ["(BLU | REMUX)", "BLURAY & H265", "BLURAY",
       "WEBDL & H265", "WEBDL", "SPECSUB", "CNSUB"])

_CODEC_FAMILY_RANK = (("AV1", 5), ("X265", 4), ("HEVC", 4),
                      ("H265", 4), ("X264", 3), ("AVC", 3),
                      ("H264", 3), ("VC-1", 2), ("MPEG-2", 1))

# 中文字幕标记（解析数据里的概念）：含任一即算「有中字」。
_CN_SUBTITLE_LABELS = {"中英双字", "简繁双字", "双语", "中字",
                       "简中", "繁中"}

# HDR 原子认的特性标记（MP HDR 规则按发布名里的 HDR 字样
# 匹配；杜比视界是独立原子，不并进 HDR）。
_HDR_ATOM_FEATURES = {"HDR", "HDR10", "HDR10+", "HLG"}


def _codec_rank(codec):
    """编码字符串 → (家族档位, 位深档位)：家族 AV1 > HEVC >
    AVC > VC-1 > MPEG-2；位深 12bit > 10bit > 8bit > 未标。"""
    text = str(codec or "").upper()
    family = 0
    for marker, rank in _CODEC_FAMILY_RANK:
        if marker in text:
            family = rank
            break
    depth = 0
    for label, rank in (("12BIT", 3), ("10BIT", 2), ("8BIT", 1)):
        if label in text.replace(" ", ""):
            depth = rank
            break
    return family, depth


def _fmt_size(size):
    return f"{size / 1e9:.1f} GB" if size else "未知"


def _rule_atoms(tags):
    """标签 dict → MP 内置规则原子的真值表。只含文件名解析
    能定的原子；定不了的（配音/帧率/官种/免费等）一律不在
    表里，档位表达式引用到时按 False 处理，绝不猜。"""
    tags = tags if isinstance(tags, dict) else {}
    res = tags.get("resolution")
    if isinstance(res, str):
        digits = "".join(ch for ch in res if ch.isdigit())
        res = int(digits) if digits else None
    family, _depth = _codec_rank(tags.get("codec"))
    source = tags.get("source") or ""
    features = set(tags.get("features") or [])
    subtitles = set(tags.get("subtitles") or [])
    return {
        "4K": res == 2160,
        "1080P": res == 1080,
        "720P": res == 720,
        # 蓝光原盘：MP 按「有 BluRay 且未压制编码」认；文件
        # 名解析里源是 BluRay、又认不出任何编码标记时最接
        # 近原盘形态（压制发布名几乎都带编码标记）。
        "BLU": source == "BluRay" and family == 0,
        # Remux 的发布名通常也带 BluRay 字样，与 MP 按名
        # 匹配的口径一致。
        "BLURAY": source in ("BluRay", "Remux"),
        "REMUX": source == "Remux",
        # MP 的 WEBDL 原子同时认 WEB-DL 与 WEB-RIP。
        "WEBDL": source in ("WEB-DL", "WEBRip"),
        "H265": family == 4,
        "H264": family == 3,
        "DOLBY": "杜比视界" in features,
        "ATMOS": "杜比全景声" in features,
        "HDR": bool(features & _HDR_ATOM_FEATURES),
        "CNSUB": bool(subtitles & _CN_SUBTITLE_LABELS),
        "SPECSUB": "特效字幕" in features,
    }


_TIER_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+|[&|!()]")


def _parse_tier(expr):
    """一档的布尔表达式 → AST（嵌套元组）。支持 & | ! 与
    括号，与 MP 规则串语法同子集；写坏的档抛 ValueError，
    调用方按「永不命中」处理，不让一条坏档带崩整串。"""
    tokens = _TIER_TOKEN_RE.findall(expr or "")
    state = {"pos": 0}

    def peek():
        return tokens[state["pos"]] \
            if state["pos"] < len(tokens) else None

    def take():
        tok = peek()
        state["pos"] += 1
        return tok

    def parse_or():
        node = parse_and()
        while peek() == "|":
            take()
            node = ("or", node, parse_and())
        return node

    def parse_and():
        node = parse_unary()
        while peek() == "&":
            take()
            node = ("and", node, parse_unary())
        return node

    def parse_unary():
        tok = peek()
        if tok == "!":
            take()
            return ("not", parse_unary())
        if tok == "(":
            take()
            node = parse_or()
            if take() != ")":
                raise ValueError("括号不配对")
            return node
        if tok is None or tok in ("&", "|", ")"):
            raise ValueError("档位表达式不完整")
        take()
        return ("atom", tok.upper())

    node = parse_or()
    if state["pos"] != len(tokens):
        raise ValueError("档位表达式有无法解析的部分")
    return node


def parse_rule_tiers(rule_string):
    """规则串 → [(档位原文, AST 或 None)]：按 > 切档（与
    MP 一致，档位内不出现 >）；坏档 AST 为 None、永不命中。"""
    tiers = []
    for part in str(rule_string or "").split(">"):
        text = part.strip()
        if not text:
            continue
        try:
            ast = _parse_tier(text)
        except Exception:
            ast = None
        tiers.append((text, ast))
    return tiers


def _eval_tier(node, atoms):
    if node is None:
        return False
    kind = node[0]
    if kind == "atom":
        return bool(atoms.get(node[1], False))
    if kind == "not":
        return not _eval_tier(node[1], atoms)
    if kind == "and":
        return _eval_tier(node[1], atoms) \
            and _eval_tier(node[2], atoms)
    if kind == "or":
        return _eval_tier(node[1], atoms) \
            or _eval_tier(node[2], atoms)
    return False


def score_release(tags, tiers):
    """按档位表给一侧打分：命中第 i 档（从 1 数）得 101-i
    分——首档 100 分，与 MP __get_order 同口径；一档不中
    0 分（MP 里是直接被过滤，比较时按最低分处理）。返回
    (分数, 命中档位序号或 None)。"""
    atoms = _rule_atoms(tags)
    for idx, (_text, ast) in enumerate(tiers):
        if _eval_tier(ast, atoms):
            return 100 - idx, idx + 1
    return 0, None


def compare_by_rule_group(old_tags, new_tags, old_size=None,
                          new_size=None, rule_string=None,
                          group_name=None):
    """按规则组档位串给新旧两版打分定保留哪一版，返回判定
    dict {"winner": "new"|"old", "dimension": ..., "basis":
    人话依据}。winner 指胜出（保留）的一侧：winner=new 即
    删旧版，winner=old 即删新版。高分胜；同分再按既有细
    则：体积一方 ≥ 另一方 1.5 倍才定胜负，仍不分默认新版
    胜（与 MP 已让新版入库的事实一致）。rule_string 为空
    时用内置镜像档位表（DEFAULT_RULE_STRING）。"""
    tiers = parse_rule_tiers(rule_string or DEFAULT_RULE_STRING)
    name = group_name or DEFAULT_RULE_GROUP_NAME
    old_score, old_tier = score_release(old_tags, tiers)
    new_score, new_tier = score_release(new_tags, tiers)

    def verdict(winner, dimension, basis):
        return {"winner": winner, "dimension": dimension,
                "basis": basis}

    if new_score != old_score:
        winner = "new" if new_score > old_score else "old"
        side = "新版" if winner == "new" else "旧版"
        win_score = new_score if winner == "new" else old_score
        win_tier = new_tier if winner == "new" else old_tier
        lose_score = old_score if winner == "new" else new_score
        lose_tier = old_tier if winner == "new" else new_tier
        lose_part = (f"（第 {lose_tier} 档）" if lose_tier
                     else "（未命中任何档位）")
        return verdict(
            winner, "规则组",
            f"规则组「{name}」打分：{side} {win_score} 分"
            f"（第 {win_tier} 档）高于对方 {lose_score} 分{lose_part}")

    # 同分细则一：体积（MP 本身不比体积，只作弱信号）——
    # 一方不到另一方 1.5 倍不算分出胜负。
    if old_size and new_size and old_size != new_size:
        bigger = max(old_size, new_size)
        smaller = min(old_size, new_size)
        if bigger * 2 >= smaller * 3:
            winner = "new" if new_size > old_size else "old"
            side = "新版" if winner == "new" else "旧版"
            return verdict(
                winner, "体积",
                f"规则组「{name}」打分同为 {new_score} 分；"
                f"体积：{side} {_fmt_size(bigger)} 明显大于 "
                f"{_fmt_size(smaller)}（≥1.5 倍，同规格下码率更高）")

    # 同分细则二：默认保留新版。
    return verdict(
        "new", "默认",
        f"规则组「{name}」打分同为 {new_score} 分，"
        "未分出胜负，默认保留新版（与 MP 已让新版入库一致）")


def release_chips(tags):
    """标签字段 dict → 卡片上的一排 chip 文本，顺序：
    制作组、源、分辨率、编码、码率、特性标记（按文件名
    出现顺序）。没有的项不出，不留空位。字幕标记不出
    （v0.9.106：字幕不单独展示，特效字幕已归特性标记）。"""
    if not isinstance(tags, dict):
        return []
    chips = []
    if tags.get("group"):
        chips.append(str(tags["group"]))
    if tags.get("source"):
        chips.append(str(tags["source"]))
    if tags.get("resolution"):
        chips.append(f"{tags['resolution']}p")
    if tags.get("codec"):
        chips.append(str(tags["codec"]))
    if tags.get("bitrate"):
        chips.append(str(tags["bitrate"]))
    chips.extend(str(f) for f in (tags.get("features") or []))
    return chips
