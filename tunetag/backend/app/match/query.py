"""从「文件名 + 现有标签」构造查询。

脏库的典型文件名（实盘见过的都在这）::

    01. 周杰伦 - 晴天.flac
    01 - 周杰伦 - 晴天.mp3
    周杰伦 - 晴天 [320k].mp3
    周杰伦《晴天》.flac
    01 晴天.flac
    晴天.mp3
    05. 叶惠美 - 03 - 晴天.wav

文件名解析的准确率直接决定自动命中率，所以这里宁可**解析出半个 query**
（只有 artist、没有 title）也不瞎猜：``title`` 一定是非空的那部分，
拿不准时把整段当 title，让搜索引擎自己去切。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from ..sources.base import TrackQuery, join_list, split_list

LEAD_NUM_RE = re.compile(r"^\s*(?:cd\s*\d+\s*[-_. ]*)?(\d{1,3})\s*(?:[.\-_、)\]]\s*|\s+)(?=\S)")
NAME_JUNK_RE = re.compile(r"(?i)[\[\(【（]\s*(?:320k|192k|128k|flac|wav|ape|dsd|hi-?res|无损|高音质|臻品|官方|完整版)\s*[\]\)】）]")
# 分隔符三种写法：两侧带空格、只有右侧带空格、中文紧贴（薛之谦-Let You Go）。
# 最后一种必须限定左侧是汉字，否则 "Hi-Res" / "Lo-Fi" 会被切开。
DASH_SPLIT_RE = re.compile(r"\s+[-–—]\s+|\s*[-–—]\s+|(?<=[\u4e00-\u9fff])[-–—](?=\S)")
BOOK_TITLE_RE = re.compile(r"^(?P<artist>.+?)\s*[《<](?P<title>.+?)[》>]\s*$")


@dataclass
class ParsedName:
    title: str
    artists: list[str] = field(default_factory=list)
    track_no: int | None = None
    album: str | None = None
    origin: str = "filename"


def strip_ext(name: str) -> str:
    return name.rsplit(".", 1)[0] if "." in name else name


def parse_filename(name: str) -> ParsedName:
    base = strip_ext(name)
    base = NAME_JUNK_RE.sub(" ", base)
    base = re.sub(r"\s+", " ", base).strip()

    track_no: int | None = None
    m = LEAD_NUM_RE.match(base)
    if m:
        track_no = int(m.group(1))
        base = base[m.end() :].strip()

    m = BOOK_TITLE_RE.match(base)
    if m:
        return ParsedName(
            title=m.group("title").strip(), artists=split_list(m.group("artist")), track_no=track_no, origin="filename"
        )

    parts = [p.strip() for p in DASH_SPLIT_RE.split(base) if p.strip()]
    if len(parts) >= 3:
        # artist - album - title：中间那段像专辑名（长度 > 2 且不是纯数字）
        return ParsedName(
            title=parts[-1],
            artists=split_list(parts[0]),
            album=parts[1] if len(parts[1]) > 1 else None,
            track_no=track_no,
            origin="filename",
        )
    if len(parts) == 2:
        left, right = parts
        # "晴天 - 周杰伦" 这种反序：右边 2~4 个汉字且左边更长，按反序理解
        if len(left) > 6 and 1 < len(right) <= 4 and all("\u4e00" <= ch <= "\u9fff" or ch in "·." for ch in right):
            return ParsedName(title=left, artists=split_list(right), track_no=track_no, origin="filename")
        return ParsedName(title=right, artists=split_list(left), track_no=track_no, origin="filename")

    return ParsedName(title=base, track_no=track_no, origin="filename")


def album_from_path(rel_path: str, artists: list[str]) -> str | None:
    """父目录名当专辑名——这是脏库里最可靠的专辑线索。

    为什么要做：同一首「一半」在《一半》和《初学者》两张专辑里各有一版，
    标题/艺人/时长全一样。没有专辑信息时打分只能二选一，写错专辑就是
    "自动应用正确率"里最难发现的一类错误。

    两个例外：父目录就是艺人名（艺人/专辑两层时不会出现，只有一层目录时
    会把艺人名当专辑），以及 CD1/Disc2 这类子目录。
    """
    parts = [p for p in rel_path.split("/") if p]
    if len(parts) < 2:
        return None
    parent = parts[-2].strip()
    if not parent:
        return None
    lowered = parent.lower()
    if lowered in {a.lower() for a in artists if a}:
        return None
    if re.match(r"^(cd|disc|disk|vol\.?)\s*\d+$", lowered):
        # 落到上一层找专辑
        return album_from_path("/".join(parts[:-1]), artists)
    return parent


def build_query(rel_path: str, tags: dict[str, str] | None = None, duration: float | None = None) -> TrackQuery:
    """标签优先，标签缺哪个字段就用文件名补哪个。

    为什么不是"标签有就用标签"：脏库里一半文件只有 title（甚至是错的），
    而文件名里的 "artist - title" 反而更干净。逐字段取更可靠的那一边。
    """
    tags = tags or {}
    parsed = parse_filename(rel_path.rsplit("/", 1)[-1])

    title = (tags.get("title") or "").strip()
    if not title or title.lower() == strip_ext(parsed.title).lower() and parsed.artists:
        title = parsed.title or title
    if not title:
        title = parsed.title

    artists = split_list(tags.get("artists")) or parsed.artists

    album = (tags.get("album") or "").strip() or parsed.album or album_from_path(rel_path, artists)
    track_no: int | None = None
    raw_no = (tags.get("track_no") or "").strip()
    if raw_no:
        head = raw_no.split("/")[0].strip()
        track_no = int(head) if head.isdigit() else None
    if track_no is None:
        track_no = parsed.track_no

    year: int | None = None
    raw_year = (tags.get("year") or "").strip()
    if raw_year[:4].isdigit():
        year = int(raw_year[:4])

    return TrackQuery(
        title=title,
        artists=artists,
        album=album,
        duration=duration,
        track_no=track_no,
        year=year,
        isrc=(tags.get("isrc") or "").strip() or None,
    )


def query_source(rel_path: str, tags: dict[str, str] | None) -> dict:
    """给 UI 显示"这条查询是怎么来的"，命中率不对时第一眼看这里。"""
    tags = tags or {}
    parsed = parse_filename(rel_path.rsplit("/", 1)[-1])
    return {
        "title_from_tag": bool((tags.get("title") or "").strip()),
        "artist_from_tag": bool((tags.get("artists") or "").strip()),
        "filename_title": parsed.title,
        "filename_artists": join_list(parsed.artists),
        "track_no_from_filename": parsed.track_no,
    }
