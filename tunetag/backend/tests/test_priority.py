"""P3：字段级音源优先级 + 四个源的解析。"""

from __future__ import annotations

import pytest

from app.match import detect_lang, full_matrix, merge_matrix, rank_of
from app.match.priority import BAND, LANG_OTHER, LANG_ZH
from app.match.score import suggest_fields
from app.sources.base import Candidate


def cand(source: str, score: float, **kwargs) -> Candidate:
    base = {"title": "晴天", "artists": ["周杰伦"], "duration": 269.0}
    base.update(kwargs)
    c = Candidate(source=source, source_id=f"{source}-1", **base)
    c.score = score
    c.field_origin = {k: "detail" for k in kwargs}
    return c


# ---------------------------------------------------------------- 优先级表


def test_default_matrix_covers_every_field():
    matrix = merge_matrix(None)
    shape = full_matrix(matrix)
    assert shape["sources"] == ["netease", "qq", "qishui", "spotify"]
    for field, langs in shape["fields"].items():
        assert set(langs) == {LANG_ZH, LANG_OTHER}, field
        assert langs[LANG_ZH], field


def test_override_is_merged_and_garbage_ignored():
    matrix = merge_matrix(
        {
            "title": {"zh": ["qq", "netease"]},
            "album": {"klingon": ["qq"]},  # 非法语言档
            "nope": {"zh": ["qq"]},  # 非法字段
        }
    )
    assert matrix["title"][LANG_ZH] == ["qq", "netease"]
    assert matrix["album"][LANG_ZH] != ["qq"]  # 非法语言档没生效
    assert "nope" not in matrix


def test_rank_of_unknown_source_sorts_last():
    ranks = rank_of(merge_matrix(None), "isrc", LANG_ZH)
    assert ranks["spotify"] < ranks["netease"]
    assert ranks.get("fake", 99) == 99


@pytest.mark.parametrize(
    "texts,expected",
    [
        (("周杰伦", "晴天"), LANG_ZH),
        (("Shape of You",), LANG_OTHER),
        (("米津玄師", "Lemon"), LANG_ZH),  # 日文也算中文档
        ((), LANG_OTHER),
    ],
)
def test_detect_lang(texts, expected):
    assert detect_lang(*texts) == expected


# ---------------------------------------------------------------- 逐字段合并


def test_album_comes_from_qq_even_if_netease_scores_higher():
    """华语专辑名以 QQ 为准：网易云常给"单曲"占位。"""
    netease = cand("netease", 0.95, album="单曲", album_artist="薛之谦")
    qq = cand("qq", 0.92, album="初学者", album_artist="薛之谦")
    merged = suggest_fields([netease, qq], lang=LANG_ZH)
    assert merged["album"].value == "初学者"
    assert merged["album"].origin == "suggest:qq"
    # 标题仍按优先级表（网易云在 zh 档更靠前）
    assert merged["title"].origin == "suggest:netease"


def test_far_below_band_cannot_steal_field():
    """跨候选混选的前提是"同一首歌"：差太远的候选不许提供字段。"""
    netease = cand("netease", 0.95, album="单曲")
    spotify = cand("spotify", 0.95 - BAND - 0.05, album="Beginner", isrc="CN-A01-16-00001")
    merged = suggest_fields([netease, spotify], lang=LANG_ZH)
    assert merged["isrc"].value is None, "0.10 之外的候选不该提供 ISRC"
    assert merged["album"].value == "单曲"


def test_within_band_spotify_supplies_isrc():
    netease = cand("netease", 0.95, album="单曲")
    spotify = cand("spotify", 0.90, album="Beginner", isrc="CN-A01-16-00001")
    merged = suggest_fields([netease, spotify], lang=LANG_ZH)
    assert merged["isrc"].value == "CN-A01-16-00001"
    assert merged["isrc"].origin == "suggest:spotify"


def test_top_only_fields_never_cross_candidates():
    top = cand("netease", 0.96, album="初学者")
    other = cand("qq", 0.93, album="初学者", lyrics="[00:00.00]另一版的词", track_no=9)
    merged = suggest_fields([top, other], lang=LANG_ZH)
    # 歌词/音轨号只认 top1；top1 没有就留空，不从第二候选拿
    assert merged["lyrics"].value is None
    assert merged["track_no"].value is None


def test_conflicting_values_lower_confidence():
    a = cand("netease", 0.95, album="A")
    b = cand("qq", 0.94, album="B")
    merged = suggest_fields([a, b], lang=LANG_ZH)
    # qq 在 zh 档更靠前，取 B；但两条给出不同值 → 置信度打折
    assert merged["album"].value == "B"
    assert merged["album"].confidence < 0.94


# ---------------------------------------------------------------- Spotify 解析


def test_spotify_candidate_parsing():
    from app.sources.spotify import _to_candidate

    track = {
        "id": "abc123",
        "name": "Shape of You",
        "duration_ms": 233713,
        "track_number": 4,
        "disc_number": 1,
        "external_ids": {"isrc": "GBAHS1600463"},
        "artists": [{"name": "Ed Sheeran"}],
        "album": {
            "name": "÷ (Divide)",
            "release_date": "2017-03-03",
            "artists": [{"name": "Ed Sheeran"}],
            "images": [
                {"url": "https://i.scdn.co/image/small", "width": 64},
                {"url": "https://i.scdn.co/image/big", "width": 640},
            ],
        },
    }
    c = _to_candidate(track, "detail")
    assert c.title == "Shape of You"
    assert c.artists == ["Ed Sheeran"]
    assert c.album == "÷ (Divide)"
    assert c.album_artist == "Ed Sheeran"
    assert c.duration == 233.713
    assert c.track_no == 4 and c.disc_no == 1
    assert c.year == 2017
    assert c.cover_url == "https://i.scdn.co/image/big"  # 取最大尺寸
    assert c.isrc == "GBAHS1600463"
    assert set(c.field_origin) >= {"title", "artists", "album", "duration", "isrc", "cover"}


@pytest.mark.asyncio
async def test_spotify_without_credentials_raises_auth_expired():
    from app.sources.base import AuthExpired
    from app.sources.spotify import SpotifySource

    src = SpotifySource()
    with pytest.raises(AuthExpired):
        await src.search(_q())


def test_spotify_search_limit_is_clamped():
    from app.sources.spotify import SEARCH_MAX

    # 官方 Dev Mode 搜索上限 10；写死这个常量是为了让上层别指望翻页
    assert SEARCH_MAX == 10


# ---------------------------------------------------------------- 汽水解析


def test_qishui_find_items_in_nested_payload():
    from app.sources.qishui import _find_items

    payload = {"data": {"data": {"list": [{"id": "1", "name": "晴天", "singer": "周杰伦"}]}}}
    items = _find_items(payload)
    assert len(items) == 1 and items[0]["name"] == "晴天"


def test_qishui_duration_heuristics():
    from app.sources.qishui import _duration

    assert _duration(215) == 215.0
    assert _duration(215000) == 215.0
    assert _duration("0") is None
    assert _duration(None) is None


@pytest.mark.asyncio
async def test_qishui_without_base_url_is_unavailable():
    from app.sources.base import SourceUnavailable
    from app.sources.qishui import QishuiSource

    with pytest.raises(SourceUnavailable) as exc:
        await QishuiSource().search(_q())
    assert "代理" in str(exc.value)


@pytest.mark.asyncio
async def test_qishui_search_parses_proxy_payload(monkeypatch):
    from app.sources import qishui

    payload = {
        "result": {
            "songs": [
                {
                    "song_id": "t1",
                    "title": "晴天",
                    "author": "周杰伦/杨瑞代",
                    "album": "叶惠美",
                    "interval": 269,
                    "pic": "https://p1/q.jpg",
                }
            ]
        }
    }
    seen: list[str] = []

    async def fake_get_json(source, url, **kwargs):
        seen.append(url)
        return payload

    monkeypatch.setattr(qishui, "get_json", fake_get_json)
    src = qishui.QishuiSource(base_url="http://127.0.0.1:9/")
    out = await src.search(_q())
    assert seen == ["http://127.0.0.1:9/search"]
    assert len(out) == 1
    assert out[0].source_id == "t1"
    assert out[0].artists == ["周杰伦", "杨瑞代"]
    assert out[0].album == "叶惠美"
    assert out[0].duration == 269.0
    assert out[0].cover_url == "https://p1/q.jpg"


def _q():
    from app.sources.base import TrackQuery

    return TrackQuery(title="晴天", artists=["周杰伦"])
