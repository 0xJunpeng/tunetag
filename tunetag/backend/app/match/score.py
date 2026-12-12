"""打分与分流（计划 §7.4）。

权重照计划写死，但有两处实现细节值得留在代码里：

1. **缺字段给 0.5，不给 0**。"没拿到专辑名"不等于"专辑名不对"。给 0 会让
   只返回 title/artist 的源（QQ 的 smartbox 阶段）被系统性歧视。
2. **共识只在最后加分**，不参与排序。两个源说同一件事时，两边一起 +0.08，
   不会改变"哪个候选更好"，只改变"这条要不要自动应用"。
"""

from __future__ import annotations

from dataclasses import dataclass

from ..config import get_settings
from ..sources.base import FIELDS, Candidate, TrackQuery, join_list
from .normalize import (
    core_title,
    duration_score,
    sim_artists,
    sim_text,
    track_no_score,
    version_penalty,
    year_score,
)
from .priority import BAND, DEFAULT_FIELD_PRIORITY, IDENTITY_FIELDS, detect_lang, rank_of

WEIGHTS = {
    "title": 0.30,
    "artists": 0.25,
    "album": 0.18,
    "duration": 0.15,
    "track_no": 0.07,
    "year": 0.05,
    "consensus": 0.08,
}

AUTO = "auto"
REVIEW = "review"
NOT_FOUND = "not_found"


def _raw(
    q_title: str,
    q_artists: list[str],
    q_album: str | None,
    q_duration: float | None,
    q_track_no: int | None,
    q_year: int | None,
    c: Candidate,
) -> float:
    s = WEIGHTS["title"] * sim_text(q_title, c.title)
    s += WEIGHTS["artists"] * sim_artists(q_artists, c.artists)
    s += WEIGHTS["album"] * (sim_text(q_album, c.album) if q_album else 0.5)
    s += WEIGHTS["duration"] * duration_score(q_duration, c.duration)
    s += WEIGHTS["track_no"] * track_no_score(q_track_no, c.track_no)
    s += WEIGHTS["year"] * year_score(q_year, c.year)
    return s * version_penalty(q_title, c.title)


def score_candidate(q: TrackQuery, c: Candidate) -> float:
    s = _raw(q.title, q.artists, q.album, q.duration, q.track_no, q.year, c)

    # 文件名可能是「标题 - 艺人」的反向写法（"晴天 - 周杰伦.mp3"），而二段式
    # 字符串本身无法判断方向。这里把 title/artists 交换后再算一次取高者：
    # 真正正确的候选在两个方向上都要求专辑与时长对得上，误判风险很低，
    # 但能救回一整类"命名反了"的文件。
    if q.title and q.artists and c.title and c.artists:
        swapped = _raw(
            join_list(q.artists) or "",
            [q.title],
            q.album,
            q.duration,
            q.track_no,
            q.year,
            c,
        )
        s = max(s, swapped)

    # ISRC 完全一致是强证据，压过版本惩罚
    if q.isrc and c.isrc and q.isrc.upper() == c.isrc.upper():
        s = max(s, 0.95)

    return round(min(s, 1.0), 4)


def same_song(a: Candidate, b: Candidate) -> bool:
    """两个源说的是不是同一首：标题主体一致 + 艺人有一位重合 + 时长差 < 3s。"""
    if core_title(a.title) != core_title(b.title):
        return False
    if not (set(x.lower() for x in a.artists) & set(x.lower() for x in b.artists)):
        return False
    if a.duration and b.duration and abs(a.duration - b.duration) > 3.0:
        return False
    return True


def apply_consensus(candidates: list[Candidate]) -> int:
    """给有共识的候选加分，返回共识组数。原地修改。"""
    groups: list[list[Candidate]] = []
    for cand in candidates:
        for group in groups:
            if same_song(group[0], cand):
                group.append(cand)
                break
        else:
            groups.append([cand])
    agreed = 0
    for group in groups:
        sources = {c.source for c in group}
        if len(sources) >= 2:
            agreed += 1
            for cand in group:
                cand.score = round(min(1.0, cand.score + WEIGHTS["consensus"]), 4)
    return agreed


def decide(score: float) -> str:
    settings = get_settings()
    if score >= settings.auto_threshold:
        return AUTO
    if score >= settings.review_threshold:
        return REVIEW
    return NOT_FOUND


@dataclass
class MergedField:
    field: str
    value: str | None
    origin: str  # next / suggest:<source> / manual / empty
    confidence: float


# 这些字段**不能跨候选混选**，只能取最高分候选自己的值：
# - lyrics：整首时间轴，必须和选中的那个版本对得上。实测踩过——top 候选是
#   《初学者》版的「演员」，它没歌词，歌词就从第二候选（《绅士》版）降级取来，
#   结果文件里带着 [al:绅士] 的歌词头。
# - track_no / disc_no：编号天然绑定在"某一次发行"上，跨版本拼接必然错位。
TOP_ONLY = {"lyrics", "track_no", "disc_no"}


def _order_for_field(
    candidates: list[Candidate],
    field: str,
    lang: str,
    matrix: dict,
) -> list[Candidate]:
    """该字段的取值顺序：先按字段优先级，再按分数。

    只有**分数贴近 top** 的候选能按优先级抢字段（``priority.BAND``）——否则
    "取第二候选的 ISRC"可能取到另一首歌的。落在这个带之外的候选排到末尾，
    只在前面全空时兜底；**身份类字段（ISRC/音轨号/碟号）连兜底都不给**。
    """
    if not candidates:
        return []
    top = max(c.score for c in candidates)
    ranks = rank_of(matrix, field, lang)
    near = [c for c in candidates if c.score >= top - BAND]

    def key(c: Candidate) -> tuple[int, float]:
        return (ranks.get(c.source, 99), -c.score)

    ordered = sorted(near, key=key)
    if field in IDENTITY_FIELDS:
        return ordered
    far = [c for c in candidates if c.score < top - BAND]
    return ordered + sorted(far, key=lambda c: -c.score)


def suggest_fields(
    candidates: list[Candidate],
    current: dict[str, str] | None = None,
    lang: str | None = None,
    matrix: dict | None = None,
) -> dict[str, MergedField]:
    """逐字段给一个"建议值"（不是整条照搬）。

    规则：
    1. 每个字段按 ``source_priority[field][lang]`` 排序取**第一个非空值**，
       而不是"分数最高那条候选的字段"（理由见 ``priority.py``）。
    2. 后到的候选若给出**不同**的值，把该字段置信度乘 0.8（有分歧 → 更该人工看）。
    3. 空值一律不占位，避免"高分候选没封面"把低分候选的封面挤掉。
    4. ``TOP_ONLY`` 里的字段只认最高分候选——它们和"哪一次发行"绑定，不能拼接。
    """
    current = current or {}
    matrix = matrix or DEFAULT_FIELD_PRIORITY
    ordered = sorted(candidates, key=lambda c: c.score, reverse=True)
    top = ordered[0] if ordered else None
    if lang is None:
        lang = detect_lang(*(c.title for c in ordered[:3]))
    out: dict[str, MergedField] = {}

    for name in FIELDS:
        if name in TOP_ONLY:
            value = top.value_of(name) if top else None
            out[name] = (
                MergedField(name, value, f"suggest:{top.source}", round(top.score, 4))
                if value
                else MergedField(name, current.get(name) or None, "empty", 0.0)
            )
            continue

        chosen: MergedField | None = None
        for cand in _order_for_field(ordered, name, lang, matrix):
            value = cand.value_of(name)
            if not value:
                continue
            conf = round(cand.score * (1.0 if cand.field_origin.get(name) else 0.9), 4)
            if chosen is None:
                chosen = MergedField(name, value, f"suggest:{cand.source}", conf)
            elif chosen.value != value:
                chosen.confidence = round(chosen.confidence * 0.8, 4)
        if chosen is None:
            chosen = MergedField(name, current.get(name) or None, "empty", 0.0)
        out[name] = chosen
    return out


def explain(q: TrackQuery, c: Candidate) -> dict:
    """命中率不对劲时看这个：每个分项算出来是多少。"""
    return {
        "title": round(sim_text(q.title, c.title), 3),
        "artists": round(sim_artists(q.artists, c.artists), 3),
        "album": round(sim_text(q.album, c.album), 3) if q.album else None,
        "duration": round(duration_score(q.duration, c.duration), 3),
        "track_no": round(track_no_score(q.track_no, c.track_no), 3),
        "year": round(year_score(q.year, c.year), 3),
        "version_penalty": round(version_penalty(q.title, c.title), 3),
        "final": c.score,
        "query": {"title": q.title, "artists": join_list(q.artists), "album": q.album, "duration": q.duration},
        "candidate": {"title": c.title, "artists": join_list(c.artists), "duration": c.duration},
    }
