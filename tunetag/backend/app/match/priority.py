"""字段级音源优先级（计划 §7.4「逐字段按 source_priority[field][lang] 取值」）。

为什么不能只按总分排序取字段：

- **ISRC 只有 Spotify / 网易云稳定给**。QQ 和汽水基本空。若某次 Spotify 的
  候选因为缺时长而排第二，按总分取就永远拿不到 ISRC——而这个字段恰好是
  唯一能跨源硬对齐的证据。
- **歌词反过来**：网易云的 LRC 带完整时间轴，Spotify 根本没有歌词（官方接口
  不提供）。按总分取会让"Spotify 排第一"的曲目永远没歌词。
- **华语库的专辑名 / 年份**：QQ 的中文资料比 Spotify 的译名靠谱（Spotify 常把
  《初学者》写成 "Beginner"）。反过来欧美曲目 Spotify 更准。

所以这张表按「字段 × 语言」给出优先序，语言只分 ``zh`` / ``other`` 两档——
再细分（日韩/粤语）对单用户站点收益太小，先不做。

**优先级不能压过匹配质量**：跨候选混选有个前提——这些候选说的是同一首歌。
否则"取第二候选的 ISRC"可能取到另一首歌的。所以只允许 **分数落在 top 的
``BAND`` 之内** 的候选参与混选，其余只能作为"该字段为空"的兜底。
"""

from __future__ import annotations

from .normalize import is_cjk

SETTING_KEY = "source.priority"

LANG_ZH = "zh"
LANG_OTHER = "other"

# 只有分数贴近 top 的候选才有资格按字段优先级抢字段。
# 0.10 的取法：同一首歌跨源正常波动在 ±0.06（时长差 1~2 s、专辑名译名差异），
# 而"不同歌"基本都在 0.15 以上拉开。取中间值，宁可漏混选也不串歌。
BAND = 0.10

# 这些字段是"身份"而非"描述"：ISRC / 音轨号 / 碟号写错了不会显得难看，只会
# 让下一次匹配、去重、播放器排序都错。所以它们**只允许 top 附近的候选提供**，
# 不允许"高分候选没有就从低分候选捡一个"——捡来的很可能是另一首歌的编号。
IDENTITY_FIELDS = ("isrc", "track_no", "disc_no")

_ALL = ["netease", "qq", "qishui", "spotify"]

DEFAULT_FIELD_PRIORITY: dict[str, dict[str, list[str]]] = {
    # 标题：华语以两家中文库为准；外语 Spotify 的曲名规范（去 remaster 后缀）
    "title": {LANG_ZH: ["netease", "qq", "qishui", "spotify"], LANG_OTHER: ["spotify", "qq", "netease", "qishui"]},
    "artists": {LANG_ZH: ["netease", "qq", "qishui", "spotify"], LANG_OTHER: ["spotify", "qq", "netease", "qishui"]},
    # 专辑：QQ 的中文专辑名最全（网易云常有"单曲"占位）
    "album": {LANG_ZH: ["qq", "netease", "qishui", "spotify"], LANG_OTHER: ["spotify", "qq", "netease", "qishui"]},
    "album_artist": {LANG_ZH: ["qq", "netease", "spotify"], LANG_OTHER: ["spotify", "qq", "netease"]},
    "track_no": {LANG_ZH: ["qq", "netease"], LANG_OTHER: ["spotify", "qq", "netease"]},
    "disc_no": {LANG_ZH: ["qq", "netease"], LANG_OTHER: ["spotify", "qq", "netease"]},
    "year": {LANG_ZH: ["qq", "netease", "spotify"], LANG_OTHER: ["spotify", "qq", "netease"]},
    "genre": {LANG_ZH: ["spotify", "netease"], LANG_OTHER: ["spotify", "netease"]},
    "composer": {LANG_ZH: ["netease", "qq", "spotify"], LANG_OTHER: ["spotify", "netease"]},
    "isrc": {LANG_ZH: ["spotify", "netease"], LANG_OTHER: ["spotify", "netease"]},
    "lyrics": {LANG_ZH: ["netease", "qq", "qishui"], LANG_OTHER: ["netease", "qq", "qishui"]},
}


def detect_lang(*texts: str | None) -> str:
    """有汉字/假名/谚文就算 zh 档。宁可把日韩也归到 zh——它们的元数据同样
    以中文库为准（网易云的日文曲目资料比 Spotify 的中文站更全）。"""
    for text in texts:
        if text and is_cjk(text):
            return LANG_ZH
    return LANG_OTHER


def merge_matrix(override: dict | None) -> dict[str, dict[str, list[str]]]:
    """把 DB 里的覆盖值叠到默认表上。非法字段/源名直接忽略，不让脏配置打挂刮削。"""
    matrix = {field: {lang: list(order) for lang, order in langs.items()} for field, langs in DEFAULT_FIELD_PRIORITY.items()}
    if not isinstance(override, dict):
        return matrix
    for field, langs in override.items():
        if field not in matrix or not isinstance(langs, dict):
            continue
        for lang, order in langs.items():
            if lang not in (LANG_ZH, LANG_OTHER) or not isinstance(order, list):
                continue
            cleaned = [str(name) for name in order if isinstance(name, str)]
            if cleaned:
                matrix[field][lang] = cleaned
    return matrix


def rank_of(matrix: dict, field: str, lang: str) -> dict[str, int]:
    order = (matrix.get(field) or {}).get(lang) or _ALL
    return {name: idx for idx, name in enumerate(order)}


def full_matrix(matrix: dict[str, dict[str, list[str]]]) -> dict:
    """给 UI 的形状：字段 → 语言 → [{source, rank}]，外加所有已知源名。"""
    return {
        "sources": _ALL,
        "fields": {
            field: {
                lang: [name for name in matrix.get(field, {}).get(lang, _ALL)]
                for lang in (LANG_ZH, LANG_OTHER)
            }
            for field in matrix
        },
    }
