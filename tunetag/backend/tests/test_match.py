"""匹配层单测：文件名解析、归一化、打分与分流。

构造样本的原则是「正负样本成对出现」，否则调权重时没有任何东西能告诉你
调好了没有。每对都标注"为什么它应该这样"。
"""

from __future__ import annotations

from app.match import build_query, decide, parse_filename, score_candidate, suggest_fields, version_tags
from app.match.normalize import core_title, sim_artists, sim_text
from app.sources.base import Candidate, TrackQuery


# ---------------------------------------------------------------- 文件名


def test_parse_artist_title():
    p = parse_filename("01. 周杰伦 - 晴天.flac")
    assert p.track_no == 1
    assert p.artists == ["周杰伦"]
    assert p.title == "晴天"


def test_parse_dash_variants():
    for name in ("01 - 周杰伦 - 晴天.mp3", "01 - 周杰伦 - 晴天.mp3", "周杰伦 - 晴天.mp3"):
        p = parse_filename(name)
        assert p.artists == ["周杰伦"], name
        assert p.title == "晴天", name


def test_parse_album_in_middle():
    p = parse_filename("05. 叶惠美 - 03 - 晴天.wav")
    assert p.artists == ["叶惠美"]
    assert p.album == "03"
    assert p.title == "晴天"


def test_parse_book_title():
    p = parse_filename("周杰伦《晴天》.flac")
    assert p.artists == ["周杰伦"]
    assert p.title == "晴天"


def test_parse_reversed_and_junk():
    p = parse_filename("晴天 - 周杰伦 [320k].mp3")
    # 二段式方向无法从字符串本身判断，默认按「艺人 - 标题」；
    # 靠打分时的 title/artist 互换兜底（见 test_reversed_filename_still_scores_high）
    assert {p.title, *p.artists} == {"晴天", "周杰伦"}
    assert "320k" not in p.title


def test_parse_number_only():
    p = parse_filename("07 晴天.mp3")
    assert p.track_no == 7
    assert p.title == "晴天"
    assert p.artists == []


# ---------------------------------------------------------------- 归一化


def test_version_tags():
    assert version_tags("晴天 (Live)") == {"live"}
    assert version_tags("晴天") == set()
    assert version_tags("晴天（伴奏）") == {"instrumental"}
    # 子串不能误伤
    assert version_tags("Deliver") == set()


def test_core_title_strips_noise():
    assert core_title("晴天 (Remastered 2019)") == "晴天"
    assert core_title("晴天 feat. 某某") == "晴天"
    assert core_title("晴天［320k］") == "晴天"


def test_sim_traditional_and_pinyin():
    assert sim_text("周杰伦", "周杰倫") > 0.95
    assert sim_text("晴天", "晴天") == 1.0
    assert sim_text("晴天", "七里香") < 0.5


def test_sim_artists_multi():
    assert sim_artists(["周杰伦"], ["周杰伦", "费玉清"]) > 0.7
    assert sim_artists(["周杰伦"], ["蔡依林"]) < 0.5


# ---------------------------------------------------------------- 打分


def _cand(**kw) -> Candidate:
    base = {
        "source": "netease",
        "source_id": "1",
        "title": "晴天",
        "artists": ["周杰伦"],
        "album": "叶惠美",
        "duration": 269.0,
        "track_no": 3,
        "year": 2003,
    }
    base.update(kw)
    return Candidate(**base)


def _query(**kw) -> TrackQuery:
    base = {"title": "晴天", "artists": ["周杰伦"], "album": "叶惠美", "duration": 269.0, "track_no": 3, "year": 2003}
    base.update(kw)
    return TrackQuery(**base)


def test_perfect_match_scores_high():
    score = score_candidate(_query(), _cand())
    assert score >= 0.95


def test_live_version_penalized():
    clean = score_candidate(_query(), _cand())
    live = score_candidate(_query(), _cand(title="晴天 (Live)"))
    assert live < clean * 0.85


def test_duration_mismatch_penalized():
    close = score_candidate(_query(), _cand())
    far = score_candidate(_query(), _cand(duration=300.0))
    assert far < close


def test_wrong_artist_penalized():
    good = score_candidate(_query(), _cand())
    bad = score_candidate(_query(), _cand(artists=["蔡依林"]))
    assert bad < good - 0.15


def test_isrc_override():
    q = _query(isrc="TWA531400001")
    c = _cand(title="完全不同的名字", artists=["别人"], duration=100.0, isrc="TWA531400001")
    assert score_candidate(q, c) >= 0.95


def test_reversed_filename_still_scores_high():
    """文件名写成「标题 - 艺人」时，靠互换兜底，不该掉进人工队列。"""
    q = TrackQuery(title="周杰伦", artists=["晴天"], album="叶惠美", duration=269.0)
    assert score_candidate(q, _cand()) >= 0.9


def test_decide_thresholds():
    assert decide(0.9) == "auto"
    assert decide(0.7) == "review"
    assert decide(0.2) == "not_found"


# ---------------------------------------------------------------- 字段合并


def test_suggest_prefers_higher_score_but_keeps_distinct_fields():
    a = _cand(score=0.9)
    b = _cand(source="qq", score=0.7, album="叶惠美 (Deluxe)", genre="Pop")
    merged = suggest_fields([a, b])
    assert merged["title"].value == "晴天"
    # 高分候选没有 genre，低分的补上，而不是留空
    assert merged["genre"].value == "Pop"
    # 两个源专辑名不同 → 置信度被折减
    assert merged["album"].confidence < a.score


def test_build_query_prefers_tag_then_filename():
    q = build_query("01. 周杰伦 - 晴天.flac", {"title": "晴天"}, duration=269.0)
    assert q.title == "晴天"
    assert q.artists == ["周杰伦"]

    q2 = build_query("01. 周杰伦 - 晴天.flac", {})
    assert q2.title == "晴天"
    assert q2.artists == ["周杰伦"]


# ---------------------------------------------------------------- 路径里的专辑


def test_album_from_path():
    from app.match.query import album_from_path

    assert album_from_path("薛之谦/一半/薛之谦-一半.mp3", ["薛之谦"]) == "一半"
    # 父目录就是艺人名，说明这是「艺人/文件」两层，没有专辑信息
    assert album_from_path("薛之谦/薛之谦-一半.mp3", ["薛之谦"]) is None
    # CD1 之类的子目录要往上找
    assert album_from_path("薛之谦/初学者/CD1/01.mp3", ["薛之谦"]) == "初学者"
    assert album_from_path("一半.mp3", ["薛之谦"]) is None


def test_build_query_uses_parent_dir_as_album():
    q = build_query("薛之谦/一半/薛之谦-一半.mp3", {}, duration=250.0)
    assert q.album == "一半"
    assert q.title == "一半"
    assert q.artists == ["薛之谦"]
