"""文本归一化与相似度。

这一层的目的只有一个：**让「周杰倫 - 晴天 (Live)」和「晴天」能被认成同一首，
同时不让「晴天」和「晴天 (Live)」被判成完全一样**。

做法分两步，顺序不能换：

1. 去噪：全半角、大小写、``feat.`` / ``ft.`` 后缀、括号内容（含中日文括号）、
   音质词（``320k`` / ``无损`` / ``Hi-Res``）——这些**不携带版本信息**。
2. 提版本：``Live`` / ``Remix`` / ``伴奏`` / ``DJ版`` 等单独抽成集合，用于
   打分时的 ``version_penalty``。抽完再从比较串里去掉，否则"晴天 Live"和
   "晴天"的文本相似度会被这几个字符拉低，惩罚就变成了双重惩罚。

中日韩：原文相似度不够时补一次拼音比较。「周杰伦」和「周杰倫」这种简繁差异
原文只有 2/3 相同，拼音完全相同 → 认为是同一个艺人。
"""

from __future__ import annotations

import re
import unicodedata
from functools import lru_cache

try:  # rapidfuzz 更快也更准；装不上就退到标准库，结果略差但不崩
    from rapidfuzz import fuzz as _fuzz

    def _ratio(a: str, b: str) -> float:
        return _fuzz.token_set_ratio(a, b) / 100.0

except Exception:  # noqa: BLE001
    from difflib import SequenceMatcher

    def _ratio(a: str, b: str) -> float:
        return SequenceMatcher(None, a, b).ratio()


CJK_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af]")
BRACKET_RE = re.compile(r"[\(\[【（〔].*?[\)\]】〕）]")

# 版本标签：命中即视为「不同版本」，与源文件不一致时扣分
VERSION_WORDS = {
    "live": "live",
    "现场": "live",
    "演唱会": "live",
    "remix": "remix",
    "混音": "remix",
    "instrumental": "instrumental",
    "inst": "instrumental",
    "伴奏": "instrumental",
    "off vocal": "instrumental",
    "karaoke": "karaoke",
    "卡拉ok": "karaoke",
    "cover": "cover",
    "翻唱": "cover",
    "acoustic": "acoustic",
    "不插电": "acoustic",
    "demo": "demo",
    "dj": "dj",
    "dj版": "dj",
    "加速": "speed",
    "慢速": "speed",
    "降调": "pitch",
    "升调": "pitch",
    "sped up": "speed",
    "slowed": "speed",
}

# 纯音质/来源噪音，不含版本语义，直接删
NOISE_RE = re.compile(
    r"(?i)\b(?:"
    r"hi-?res|hires|dsd|flac|ape|wav|mp3|320k(?:bps)?|192k(?:bps)?|128k(?:bps)?|"
    r"无损|高音质|极高|标准音质|臻品音质|杜比全景声|"
    r"remaster(?:ed)?|重制版?|digital remaster|"
    r"explicit|clean"
    r")\b"
)
FEAT_RE = re.compile(r"(?i)\s*(?:feat\.?|ft\.?|featuring)\s+.*$")
DASH_SUFFIX_RE = re.compile(r"\s*[-–—]\s*[^-–—]{0,24}$")


def to_halfwidth(text: str) -> str:
    out = []
    for ch in unicodedata.normalize("NFKC", text):
        out.append(ch)
    return "".join(out)


def squeeze(text: str) -> str:
    text = text.replace("\u3000", " ")
    return re.sub(r"\s+", " ", text).strip()


def is_cjk(text: str) -> bool:
    return bool(CJK_RE.search(text))


def version_tags(text: str) -> set[str]:
    if not text:
        return set()
    lowered = to_halfwidth(text).lower()
    tags: set[str] = set()
    for word, tag in VERSION_WORDS.items():
        if word in lowered:
            tags.add(tag)
    # "live" 作为子串会误伤 "Deliver"/"Alive"，只在独立词或带括号时算
    if "live" in tags and not re.search(r"(?<![a-z])live(?![a-z])", lowered):
        tags.discard("live")
    return tags


def strip_version_words(text: str) -> str:
    out = to_halfwidth(text).lower()
    for word in sorted(VERSION_WORDS, key=len, reverse=True):
        out = out.replace(word, " ")
    return squeeze(out)


def core_title(text: str) -> str:
    """去掉版本标记、括号、feat、音质词之后的「主体标题」。"""
    if not text:
        return ""
    s = to_halfwidth(text)
    s = BRACKET_RE.sub(" ", s)
    s = FEAT_RE.sub(" ", s)
    s = NOISE_RE.sub(" ", s)
    s = strip_version_words(s)
    return squeeze(s).lower()


@lru_cache(maxsize=8192)
def _pinyin(text: str) -> str:
    try:
        from pypinyin import Style, lazy_pinyin

        return "".join(lazy_pinyin(text, style=Style.NORMAL, errors="ignore")).lower()
    except Exception:  # noqa: BLE001
        return ""


def sim_text(a: str | None, b: str | None) -> float:
    """0~1。两边都空 → 0.5（未知不是不符）；一边空 → 0.5（不给分也不扣分）。"""
    a_core = core_title(a or "")
    b_core = core_title(b or "")
    if not a_core or not b_core:
        return 0.5

    # 中日韩短串（歌名多为 2~8 字）不能走 token_set_ratio：
    # 「晴天」vs「七里香」没有共同字，token 相似度却给到 0.58，于是完全不
    # 相关的两首歌会拿到一个"看起来还行"的标题分。短串直接用 LCS 覆盖率。
    if is_cjk(a_core) and is_cjk(b_core) and max(len(a_core), len(b_core)) <= 8:
        base = _lcs_sim(a_core, b_core)
        # 只有字面已经对上一些时才看拼音：简繁差异 LCS 约 0.67，
        # 而「晴天」vs「七里香」LCS 是 0，拼音兜底会把它们拉到 0.59。
        if 0.4 <= base < 0.92:
            pa, pb = _pinyin(a_core), _pinyin(b_core)
            if pa and pb:
                base = max(base, _ratio(pa, pb))
        return round(base, 4)

    base = _ratio(a_core, b_core)
    if base >= 0.92:
        return base
    if base >= 0.45 and (is_cjk(a_core) or is_cjk(b_core)):
        pa, pb = _pinyin(a_core), _pinyin(b_core)
        if pa and pb:
            base = max(base, _ratio(pa, pb))
    return base


def _lcs_sim(a: str, b: str) -> float:
    """2·LCS / (len(a)+len(b))。对短串比编辑距离更符合直觉：
    「晴天」和「七里香」应该是 0，而不是 0.4。"""
    if a == b:
        return 1.0
    m, n = len(a), len(b)
    if not m or not n:
        return 0.0
    prev = [0] * (n + 1)
    for i in range(1, m + 1):
        cur = [0] * (n + 1)
        ai = a[i - 1]
        for j in range(1, n + 1):
            if ai == b[j - 1]:
                cur[j] = prev[j - 1] + 1
            else:
                cur[j] = cur[j - 1] if cur[j - 1] >= prev[j] else prev[j]
        prev = cur
    return round(2 * prev[n] / (m + n), 4)


def sim_artists(a: list[str] | None, b: list[str] | None) -> float:
    """按「每个源文件艺人找最佳匹配再平均」算，避免多艺人合唱时被数量差异惩罚。"""
    left = [x for x in (a or []) if x]
    right = [x for x in (b or []) if x]
    if not left or not right:
        return 0.5
    scores = [max(sim_text(x, y) for y in right) for x in left]
    # 反向也看一眼：源文件只有「周杰伦」，候选是「周杰伦/费玉清」不该算错
    back = [max(sim_text(y, x) for x in left) for y in right]
    return (sum(scores) / len(scores)) * 0.7 + (sum(back) / len(back)) * 0.3


def version_penalty(q_title: str, c_title: str) -> float:
    q_ver = version_tags(q_title)
    c_ver = version_tags(c_title)
    if not q_ver and not c_ver:
        return 1.0
    if q_ver == c_ver:
        return 1.0
    # 任何一边有、另一边没有 → 判为不同版本
    return 0.75


def duration_score(q: float | None, c: float | None) -> float:
    if not q or not c:
        return 0.5
    diff = abs(q - c)
    if diff <= 2.0:
        return 1.0
    if diff <= 4.0:
        return 0.85
    if diff <= 6.0:
        return 0.6
    if diff > 15.0:
        return 0.0
    return max(0.0, 1 - (diff - 6) / 9)


def track_no_score(a: int | None, b: int | None) -> float:
    if not a or not b:
        return 0.5
    return 1.0 if a == b else 0.0


def year_score(a: int | None, b: int | None) -> float:
    if not a or not b:
        return 0.5
    diff = abs(a - b)
    if diff == 0:
        return 1.0
    if diff <= 1:
        return 0.7
    return 0.0
