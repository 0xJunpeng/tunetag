"""「歌手 / 专辑」自动分类：归属判定、路径清洗、预览与真实移动。"""

from __future__ import annotations

import pytest
from sqlalchemy import select

from app.classify import build_filename, build_plan, resolve_artist, safe_segment
from app.db import get_session_factory
from app.jobs import JobRunner, enqueue
from app.models import Entry, Job, Library, Track, TrackTag
from app.scan.scanner import scan_library


def test_safe_segment_strips_illegal_and_traversal():
    assert safe_segment("周杰伦/费玉清") == "周杰伦 费玉清"
    assert safe_segment("..") == ""
    assert safe_segment("CON", "未知") == "未知"
    assert safe_segment("  A: B * ?  ") == "A B"
    assert safe_segment("x" * 200)[:100] == safe_segment("x" * 200)


def test_build_filename_rules():
    """文件名规则：扩展名不变、片段清洗、缺标签兜底、音轨号补零。"""
    tags = {"artist": "周杰伦", "album": "叶惠美", "track_no": "3/11"}
    def name(rule, rel="散/a.mp3", **kw):
        opts = {**tags, "title": "晴天", **kw}
        return build_filename(rel, rule, **opts)[0]

    assert name("keep") == "a.mp3"
    assert name("artist_title") == "周杰伦 - 晴天.mp3"
    assert name("title") == "晴天.mp3"
    assert name("title_artist") == "晴天 - 周杰伦.mp3"
    assert name("track_title") == "03. 晴天.mp3"
    assert name("artist_album_title") == "周杰伦 - 叶惠美 - 晴天.mp3"
    # 分隔符可自定义
    assert build_filename("散/a.flac", "artist_title", title="晴天", artist="周杰伦", separator="-")[0] == "周杰伦-晴天.flac"
    # 扩展名大小写保留
    assert build_filename("散/a.FLAC", "title", title="晴天")[0] == "晴天.FLAC"
    # 非法字符不会变成路径穿越
    assert "/" not in build_filename("散/a.mp3", "title", title="../晴天: 现场")[0]
    # 缺曲名标签：退回原文件名主体，不产生空名
    fn, note = build_filename("散/原名字.mp3", "artist_title", title=None, artist="周杰伦")
    assert fn == "周杰伦 - 原名字.mp3" and "无曲名标签" in note
    fn2, note2 = build_filename("散/原名字.mp3", "title", title=None)
    assert fn2 == "原名字.mp3" and "无曲名标签" in note2
    # 无音轨号时按曲名命名
    fn3, note3 = build_filename("散/a.mp3", "track_title", title="晴天", track_no=None)
    assert fn3 == "晴天.mp3" and "无音轨号" in note3
    # 未知规则退化为保持原名
    assert build_filename("散/a.mp3", "whatever", title="晴天")[0] == "a.mp3"


def test_resolve_artist_prefers_album_artist_and_infers_from_album():
    # 1. 本曲有专辑艺人 → 直接用它，多歌手合作也不会拆成两个目录
    tags = {"artists": "周杰伦 / 费玉清", "album_artist": "周杰伦", "album": "依然范特西"}
    assert resolve_artist(tags, "依然范特西", [tags]) == ("周杰伦", "专辑艺人")

    # 2. 本曲没写专辑艺人，但同专辑其他曲目的 album_artist 指向周杰伦
    collab = {"artists": "周杰伦 / 费玉清", "album": "依然范特西"}
    peers = [{"artists": "周杰伦", "album_artist": "周杰伦", "album": "依然范特西"}] * 5
    assert resolve_artist(collab, "依然范特西", peers) == ("周杰伦", "同专辑艺人")

    # 3. 整张专辑都没写 album_artist，按同专辑艺人出现频次归属
    peers2 = [{"artists": "周杰伦", "album": "依然范特西"}] * 4 + [{"artists": "费玉清", "album": "依然范特西"}]
    assert resolve_artist(collab, "依然范特西", peers2) == ("周杰伦", "同专辑归属")

    # 4. 孤曲：取第一歌手
    assert resolve_artist({"artists": "周杰伦 / 费玉清", "album": "单曲"}, "单曲", []) == ("周杰伦", "第一歌手")


def _tag(session, track_id: int, field: str, value: str) -> None:
    session.add(TrackTag(track_id=track_id, field=field, value=value, origin="file", confidence=1.0))


@pytest.mark.asyncio
async def test_build_plan_and_execute_classify(client, tmp_path):
    """真实文件从散乱目录整理到 歌手/专辑/文件名，索引同步且同名 .lrc 一起走。"""
    root = tmp_path / "music"
    (root / "乱序").mkdir(parents=True)
    (root / "其他").mkdir(parents=True)
    a = root / "乱序" / "a.mp3"
    b = root / "乱序" / "b.mp3"
    c = root / "其他" / "c.mp3"
    a.write_bytes(b"ID3\x04\x00\x00\x00\x00\x00\x00" + b"\xff\xfb\x90\x00" + b"\x01" * 4000)
    b.write_bytes(b"ID3\x04\x00\x00\x00\x00\x00\x00" + b"\xff\xfb\x90\x00" + b"\x02" * 4000)
    c.write_bytes(b"ID3\x04\x00\x00\x00\x00\x00\x00" + b"\xff\xfb\x90\x00" + b"\x03" * 4000)
    a.with_suffix(".lrc").write_text("[00:00.00]一句\n")

    lib = (
        await client.post("/api/libraries", json={"name": "本地", "kind": "local", "root": str(root)})
    ).json()
    lib_id = lib["id"]
    factory = get_session_factory()
    async with factory() as s:
        library = await s.get(Library, lib_id)
        await scan_library(s, library)
        tracks = {t.rel_path: t for t in (await s.execute(select(Track).where(Track.library_id == lib_id))).scalars().all()}
        assert len(tracks) == 3

        # a 与 b 同属《依然范特西》，a 是周杰伦与费玉清合唱但未写 album_artist
        _tag(s, tracks["乱序/a.mp3"].id, "artists", "周杰伦 / 费玉清")
        _tag(s, tracks["乱序/a.mp3"].id, "album", "依然范特西")
        _tag(s, tracks["乱序/b.mp3"].id, "artists", "周杰伦")
        _tag(s, tracks["乱序/b.mp3"].id, "album_artist", "周杰伦")
        _tag(s, tracks["乱序/b.mp3"].id, "album", "依然范特西")
        # c 缺专辑，应被跳过
        _tag(s, tracks["其他/c.mp3"].id, "artists", "陈奕迅")
        await s.commit()

    preview = (await client.post("/api/tracks/classify/preview", json={"library_id": lib_id})).json()
    by_src = {i["from"]: i for i in preview["items"]}
    assert preview["to_move"] == 2
    assert by_src["乱序/a.mp3"]["to"] == "周杰伦/依然范特西/a.mp3"
    assert by_src["乱序/a.mp3"]["basis"] == "同专辑艺人"
    assert by_src["乱序/b.mp3"]["to"] == "周杰伦/依然范特西/b.mp3"
    assert by_src["其他/c.mp3"]["action"] == "skip"
    assert "专辑" in by_src["其他/c.mp3"]["reason"]

    started = (await client.post("/api/tracks/classify", json={"library_id": lib_id, "plan": preview["items"]})).json()
    assert started["job_id"] and started["count"] == 2

    runner = JobRunner()
    async with factory() as s:
        await runner._run(started["job_id"], factory)
    async with factory() as s:
        job = await s.get(Job, started["job_id"])
        assert job.status == "success", f"{job.error_msg}"
        paths = {t.rel_path for t in (await s.execute(select(Track).where(Track.library_id == lib_id))).scalars().all()}
        assert "周杰伦/依然范特西/a.mp3" in paths
        assert "周杰伦/依然范特西/b.mp3" in paths
        assert "其他/c.mp3" in paths
        entries = {e.rel_path for e in (await s.execute(select(Entry).where(Entry.library_id == lib_id))).scalars().all()}
        assert "周杰伦" in entries and "周杰伦/依然范特西" in entries
        assert "乱序/a.mp3" not in entries

    assert (root / "周杰伦" / "依然范特西" / "a.mp3").exists()
    assert (root / "周杰伦" / "依然范特西" / "b.mp3").exists()
    assert (root / "周杰伦" / "依然范特西" / "a.lrc").exists()
    assert not (root / "乱序" / "a.mp3").exists()

    # 再次预览：已在目标位置的不再需要移动
    again = (await client.post("/api/tracks/classify/preview", json={"library_id": lib_id})).json()
    assert again["to_move"] == 0


@pytest.mark.asyncio
async def test_classify_does_not_overwrite_existing_target(session, tmp_path):
    root = tmp_path / "music"
    (root / "周杰伦" / "依然范特西").mkdir(parents=True)
    (root / "散").mkdir()
    (root / "散" / "a.mp3").write_bytes(b"ID3\x04\x00\x00\x00\x00\x00\x00" + b"\xff\xfb\x90\x00" + b"\x01" * 4000)
    (root / "周杰伦" / "依然范特西" / "a.mp3").write_bytes(b"already there")

    library = Library(name="本地", kind="local", root=str(root), config_json="{}")
    session.add(library)
    await session.commit()
    await scan_library(session, library)
    track = (await session.execute(select(Track).where(Track.rel_path == "散/a.mp3"))).scalar_one()
    _tag(session, track.id, "artists", "周杰伦")
    _tag(session, track.id, "album_artist", "周杰伦")
    _tag(session, track.id, "album", "依然范特西")
    await session.commit()

    plan = await build_plan(session, library)
    assert plan.to_move == 0
    assert any("已存在" in (i.reason or "") for i in plan.items)
    assert (root / "周杰伦" / "依然范特西" / "a.mp3").read_bytes() == b"already there"


@pytest.mark.asyncio
async def test_classify_rename_with_filename_rule(client, tmp_path):
    """选「歌手 - 曲名」后，预览与真实移动都改名，同名 .lrc 一起改名。"""
    root = tmp_path / "music"
    (root / "散").mkdir(parents=True)
    a = root / "散" / "a.mp3"
    b = root / "散" / "b.mp3"
    a.write_bytes(b"ID3\x04\x00\x00\x00\x00\x00\x00" + b"\xff\xfb\x90\x00" + b"\x01" * 4000)
    b.write_bytes(b"ID3\x04\x00\x00\x00\x00\x00\x00" + b"\xff\xfb\x90\x00" + b"\x02" * 4000)
    a.with_suffix(".lrc").write_text("[00:00.00]一句\n")

    lib = (await client.post("/api/libraries", json={"name": "本地", "kind": "local", "root": str(root)})).json()
    lib_id = lib["id"]
    factory = get_session_factory()
    async with factory() as s:
        library = await s.get(Library, lib_id)
        await scan_library(s, library)
        tracks = {t.rel_path: t for t in (await s.execute(select(Track).where(Track.library_id == lib_id))).scalars().all()}
        for path, title, no in (("散/a.mp3", "晴天", "3/11"), ("散/b.mp3", "东风破", "4/11")):
            tid = tracks[path].id
            _tag(s, tid, "title", title)
            _tag(s, tid, "artists", "周杰伦")
            _tag(s, tid, "album_artist", "周杰伦")
            _tag(s, tid, "album", "叶惠美")
            _tag(s, tid, "track_no", no)
        await s.commit()

    preview = (await client.post("/api/tracks/classify/preview", json={"library_id": lib_id, "filename_rule": "artist_title"})).json()
    by_src = {i["from"]: i for i in preview["items"]}
    assert by_src["散/a.mp3"]["to"] == "周杰伦/叶惠美/周杰伦 - 晴天.mp3"
    assert by_src["散/b.mp3"]["to"] == "周杰伦/叶惠美/周杰伦 - 东风破.mp3"
    assert preview["to_move"] == 2

    # 换成「音轨号. 曲名」规则，预览应立刻给出不同的目标名
    alt = (await client.post("/api/tracks/classify/preview", json={"library_id": lib_id, "filename_rule": "track_title"})).json()
    alt_by_src = {i["from"]: i for i in alt["items"]}
    assert alt_by_src["散/a.mp3"]["to"] == "周杰伦/叶惠美/03. 晴天.mp3"

    started = (await client.post("/api/tracks/classify", json={
        "library_id": lib_id, "plan": preview["items"], "filename_rule": "artist_title",
    })).json()
    runner = JobRunner()
    async with factory() as s:
        await runner._run(started["job_id"], factory)
    async with factory() as s:
        job = await s.get(Job, started["job_id"])
        assert job.status == "success", f"{job.error_msg}"
        paths = {t.rel_path for t in (await s.execute(select(Track).where(Track.library_id == lib_id))).scalars().all()}
        assert "周杰伦/叶惠美/周杰伦 - 晴天.mp3" in paths
        assert "周杰伦/叶惠美/周杰伦 - 东风破.mp3" in paths
        assert "散/a.mp3" not in paths

    assert (root / "周杰伦" / "叶惠美" / "周杰伦 - 晴天.mp3").exists()
    assert (root / "周杰伦" / "叶惠美" / "周杰伦 - 晴天.lrc").exists()
    assert not (root / "散" / "a.mp3").exists()
    assert not (root / "散" / "a.lrc").exists()

    again = (await client.post("/api/tracks/classify/preview", json={"library_id": lib_id, "filename_rule": "artist_title"})).json()
    assert again["to_move"] == 0


@pytest.mark.asyncio
async def test_classify_rename_with_filename_rule(client, tmp_path):
    """选「歌手 - 曲名」后，预览与真实移动都改名，同名 .lrc 一起改名。"""
    root = tmp_path / "music"
    (root / "散").mkdir(parents=True)
    a = root / "散" / "a.mp3"
    b = root / "散" / "b.mp3"
    a.write_bytes(b"ID3\x04\x00\x00\x00\x00\x00\x00" + b"\xff\xfb\x90\x00" + b"\x01" * 4000)
    b.write_bytes(b"ID3\x04\x00\x00\x00\x00\x00\x00" + b"\xff\xfb\x90\x00" + b"\x02" * 4000)
    a.with_suffix(".lrc").write_text("[00:00.00]一句\n")

    lib = (await client.post("/api/libraries", json={"name": "本地", "kind": "local", "root": str(root)})).json()
    lib_id = lib["id"]
    factory = get_session_factory()
    async with factory() as s:
        library = await s.get(Library, lib_id)
        await scan_library(s, library)
        tracks = {t.rel_path: t for t in (await s.execute(select(Track).where(Track.library_id == lib_id))).scalars().all()}
        for path, title, no in (("散/a.mp3", "晴天", "3/11"), ("散/b.mp3", "东风破", "4/11")):
            tid = tracks[path].id
            _tag(s, tid, "title", title)
            _tag(s, tid, "artists", "周杰伦")
            _tag(s, tid, "album_artist", "周杰伦")
            _tag(s, tid, "album", "叶惠美")
            _tag(s, tid, "track_no", no)
        await s.commit()

    preview = (await client.post("/api/tracks/classify/preview", json={"library_id": lib_id, "filename_rule": "artist_title"})).json()
    by_src = {i["from"]: i for i in preview["items"]}
    assert by_src["散/a.mp3"]["to"] == "周杰伦/叶惠美/周杰伦 - 晴天.mp3"
    assert by_src["散/b.mp3"]["to"] == "周杰伦/叶惠美/周杰伦 - 东风破.mp3"
    assert preview["to_move"] == 2

    # 换成「音轨号. 曲名」规则，预览应立刻给出不同的目标名
    alt = (await client.post("/api/tracks/classify/preview", json={"library_id": lib_id, "filename_rule": "track_title"})).json()
    alt_by_src = {i["from"]: i for i in alt["items"]}
    assert alt_by_src["散/a.mp3"]["to"] == "周杰伦/叶惠美/03. 晴天.mp3"

    started = (await client.post("/api/tracks/classify", json={
        "library_id": lib_id, "plan": preview["items"], "filename_rule": "artist_title",
    })).json()
    runner = JobRunner()
    async with factory() as s:
        await runner._run(started["job_id"], factory)
    async with factory() as s:
        job = await s.get(Job, started["job_id"])
        assert job.status == "success", f"{job.error_msg}"
        paths = {t.rel_path for t in (await s.execute(select(Track).where(Track.library_id == lib_id))).scalars().all()}
        assert "周杰伦/叶惠美/周杰伦 - 晴天.mp3" in paths
        assert "周杰伦/叶惠美/周杰伦 - 东风破.mp3" in paths
        assert "散/a.mp3" not in paths

    assert (root / "周杰伦" / "叶惠美" / "周杰伦 - 晴天.mp3").exists()
    assert (root / "周杰伦" / "叶惠美" / "周杰伦 - 晴天.lrc").exists()
    assert not (root / "散" / "a.mp3").exists()
    assert not (root / "散" / "a.lrc").exists()

    again = (await client.post("/api/tracks/classify/preview", json={"library_id": lib_id, "filename_rule": "artist_title"})).json()
    assert again["to_move"] == 0


@pytest.mark.asyncio
async def test_classify_rename_conflict_is_skipped(session, tmp_path):
    """改名后两首算出同一目标名时，第二首判冲突跳过，绝不覆盖。"""
    root = tmp_path / "music"
    (root / "散").mkdir(parents=True)
    (root / "其他").mkdir()
    for p in (root / "散" / "a.mp3", root / "其他" / "b.mp3"):
        p.write_bytes(b"ID3\x04\x00\x00\x00\x00\x00\x00" + b"\xff\xfb\x90\x00" + b"\x01" * 4000)

    library = Library(name="本地", kind="local", root=str(root), config_json="{}")
    session.add(library)
    await session.commit()
    await scan_library(session, library)
    for t in (await session.execute(select(Track).where(Track.library_id == library.id))).scalars().all():
        _tag(session, t.id, "title", "晴天")
        _tag(session, t.id, "artists", "周杰伦")
        _tag(session, t.id, "album_artist", "周杰伦")
        _tag(session, t.id, "album", "叶惠美")
    await session.commit()

    plan = await build_plan(session, library, filename_rule="title")
    assert plan.to_move == 1
    assert plan.conflicts == 1
    reasons = [(i.reason or "") for i in plan.items if i.action == "skip"]
    assert any("已存在" in r and "改名后" in r for r in reasons)


@pytest.mark.asyncio
async def test_classify_rename_conflict_is_skipped(session, tmp_path):
    """改名后两首算出同一目标名时，第二首判冲突跳过，绝不覆盖。"""
    root = tmp_path / "music"
    (root / "散").mkdir(parents=True)
    (root / "其他").mkdir()
    for p in (root / "散" / "a.mp3", root / "其他" / "b.mp3"):
        p.write_bytes(b"ID3\x04\x00\x00\x00\x00\x00\x00" + b"\xff\xfb\x90\x00" + b"\x01" * 4000)

    library = Library(name="本地", kind="local", root=str(root), config_json="{}")
    session.add(library)
    await session.commit()
    await scan_library(session, library)
    for t in (await session.execute(select(Track).where(Track.library_id == library.id))).scalars().all():
        _tag(session, t.id, "title", "晴天")
        _tag(session, t.id, "artists", "周杰伦")
        _tag(session, t.id, "album_artist", "周杰伦")
        _tag(session, t.id, "album", "叶惠美")
    await session.commit()

    plan = await build_plan(session, library, filename_rule="title")
    assert plan.to_move == 1
    assert plan.conflicts == 1
    reasons = [(i.reason or "") for i in plan.items if i.action == "skip"]
    assert any("已存在" in r and "改名后" in r for r in reasons)


@pytest.mark.asyncio
async def test_classify_rename_in_place(client, tmp_path):
    """已在目标目录的曲目，选命名规则后只改文件名（同目录 MOVE）。"""
    root = tmp_path / "music"
    (root / "周杰伦" / "叶惠美").mkdir(parents=True)
    a = root / "周杰伦" / "叶惠美" / "a.mp3"
    a.write_bytes(b"ID3\x04\x00\x00\x00\x00\x00\x00" + b"\xff\xfb\x90\x00" + b"\x01" * 4000)

    lib = (await client.post("/api/libraries", json={"name": "本地", "kind": "local", "root": str(root)})).json()
    lib_id = lib["id"]
    factory = get_session_factory()
    async with factory() as s:
        library = await s.get(Library, lib_id)
        await scan_library(s, library)
        t = (await s.execute(select(Track).where(Track.library_id == lib_id))).scalar_one()
        _tag(s, t.id, "title", "晴天")
        _tag(s, t.id, "artists", "周杰伦")
        _tag(s, t.id, "album_artist", "周杰伦")
        _tag(s, t.id, "album", "叶惠美")
        await s.commit()

    preview = (await client.post("/api/tracks/classify/preview", json={"library_id": lib_id, "filename_rule": "title"})).json()
    assert preview["to_move"] == 1
    assert preview["items"][0]["to"] == "周杰伦/叶惠美/晴天.mp3"

    started = (await client.post("/api/tracks/classify", json={
        "library_id": lib_id, "plan": preview["items"], "filename_rule": "title",
    })).json()
    runner = JobRunner()
    async with factory() as s:
        await runner._run(started["job_id"], factory)
    async with factory() as s:
        job = await s.get(Job, started["job_id"])
        assert job.status == "success", f"{job.error_msg}"
        paths = {t.rel_path for t in (await s.execute(select(Track).where(Track.library_id == lib_id))).scalars().all()}
        assert paths == {"周杰伦/叶惠美/晴天.mp3"}
        entries = {e.rel_path for e in (await s.execute(select(Entry).where(Entry.library_id == lib_id))).scalars().all()}
        assert "周杰伦/叶惠美/晴天.mp3" in entries and "周杰伦/叶惠美/a.mp3" not in entries

    assert (root / "周杰伦" / "叶惠美" / "晴天.mp3").exists()
    assert not a.exists()


@pytest.mark.asyncio
async def test_classify_rename_in_place(client, tmp_path):
    """已在目标目录的曲目，选命名规则后只改文件名（同目录 MOVE）。"""
    root = tmp_path / "music"
    (root / "周杰伦" / "叶惠美").mkdir(parents=True)
    a = root / "周杰伦" / "叶惠美" / "a.mp3"
    a.write_bytes(b"ID3\x04\x00\x00\x00\x00\x00\x00" + b"\xff\xfb\x90\x00" + b"\x01" * 4000)

    lib = (await client.post("/api/libraries", json={"name": "本地", "kind": "local", "root": str(root)})).json()
    lib_id = lib["id"]
    factory = get_session_factory()
    async with factory() as s:
        library = await s.get(Library, lib_id)
        await scan_library(s, library)
        t = (await s.execute(select(Track).where(Track.library_id == lib_id))).scalar_one()
        _tag(s, t.id, "title", "晴天")
        _tag(s, t.id, "artists", "周杰伦")
        _tag(s, t.id, "album_artist", "周杰伦")
        _tag(s, t.id, "album", "叶惠美")
        await s.commit()

    preview = (await client.post("/api/tracks/classify/preview", json={"library_id": lib_id, "filename_rule": "title"})).json()
    assert preview["to_move"] == 1
    assert preview["items"][0]["to"] == "周杰伦/叶惠美/晴天.mp3"

    started = (await client.post("/api/tracks/classify", json={
        "library_id": lib_id, "plan": preview["items"], "filename_rule": "title",
    })).json()
    runner = JobRunner()
    async with factory() as s:
        await runner._run(started["job_id"], factory)
    async with factory() as s:
        job = await s.get(Job, started["job_id"])
        assert job.status == "success", f"{job.error_msg}"
        paths = {t.rel_path for t in (await s.execute(select(Track).where(Track.library_id == lib_id))).scalars().all()}
        assert paths == {"周杰伦/叶惠美/晴天.mp3"}
        entries = {e.rel_path for e in (await s.execute(select(Entry).where(Entry.library_id == lib_id))).scalars().all()}
        assert "周杰伦/叶惠美/晴天.mp3" in entries and "周杰伦/叶惠美/a.mp3" not in entries

    assert (root / "周杰伦" / "叶惠美" / "晴天.mp3").exists()
    assert not a.exists()
