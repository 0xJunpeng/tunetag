"""音乐库「按歌手 / 按专辑」分类浏览：归属解析、分组统计与列表筛选。"""

from __future__ import annotations

import pytest
from sqlalchemy import select

from app.db import get_session_factory
from app.facets import UNLABELED_ARTIST, facet_list, matching_ids, resolve_groups
from app.models import Library, Track, TrackTag
from app.scan.scanner import scan_library

MP3 = b"ID3\x04\x00\x00\x00\x00\x00\x00" + b"\xff\xfb\x90\x00" + b"\x01" * 4000


def _tag(session, track_id: int, field: str, value: str) -> None:
    session.add(TrackTag(track_id=track_id, field=field, value=value, origin="file", confidence=1.0))


@pytest.mark.asyncio
async def test_resolve_groups_prefers_tags_and_falls_back_to_path(session):
    lib = Library(name="本地", kind="local", root="/tmp/facet", config_json="{}")
    session.add(lib)
    await session.flush()
    rows = [
        Track(library_id=lib.id, rel_path="周杰伦/范特西/a.mp3", format="mp3", status="new", fingerprint="fa"),
        Track(library_id=lib.id, rel_path="周杰伦/八度空间/b.mp3", format="mp3", status="new", fingerprint="fb"),
        Track(library_id=lib.id, rel_path="单曲.mp3", format="mp3", status="new", fingerprint="fc"),
    ]
    session.add_all(rows)
    await session.flush()
    _tag(session, rows[0].id, "artists", "周杰伦")
    _tag(session, rows[0].id, "album", "范特西")
    # 标签的专辑名与目录名不同：以标签为准
    _tag(session, rows[1].id, "album", "依然是范特西")
    await session.commit()

    groups = await resolve_groups(session, lib.id)
    assert groups[rows[0].id].artist == "周杰伦"
    assert groups[rows[0].id].artist_source == "tag"
    assert groups[rows[0].id].album == "范特西"
    # 只有专辑标签、没歌手 → 歌手仍由目录推断
    assert groups[rows[1].id].artist == "周杰伦"
    assert groups[rows[1].id].artist_source == "path"
    assert groups[rows[1].id].album == "依然是范特西"
    assert groups[rows[2].id].artist is None
    assert groups[rows[2].id].album is None

    by_artist = {g["name"]: g for g in facet_list(groups, "artist")}
    assert by_artist["周杰伦"]["count"] == 2
    assert by_artist["周杰伦"]["tagged"] == 1
    assert by_artist[UNLABELED_ARTIST]["count"] == 1
    assert len(matching_ids(groups, "artist", "周杰伦")) == 2
    assert len(matching_ids(groups, "album", "范特西")) == 1
    assert len(matching_ids(groups, "artist", UNLABELED_ARTIST)) == 1

    # dir 参数只解析指定子树
    assert len(await resolve_groups(session, lib.id, dir="周杰伦")) == 2


@pytest.mark.asyncio
async def test_facets_endpoint_and_track_filter(client, tmp_path):
    """分组名可直接作为 /api/tracks 的 artist / album 参数；筛选与分页总数一致。"""
    root = tmp_path / "facet-music"
    for folder in ("周杰伦/范特西", "周杰伦/八度空间", "薛之谦/初学者"):
        (root / folder).mkdir(parents=True)
    (root / "周杰伦" / "范特西" / "a.mp3").write_bytes(MP3)
    (root / "周杰伦" / "八度空间" / "b.mp3").write_bytes(MP3)
    (root / "薛之谦" / "初学者" / "c.mp3").write_bytes(MP3)

    lib = (
        await client.post("/api/libraries", json={"name": "本地", "kind": "local", "root": str(root)})
    ).json()
    lib_id = lib["id"]
    factory = get_session_factory()
    async with factory() as s:
        library = await s.get(Library, lib_id)
        await scan_library(s, library)
        tracks = {
            t.rel_path: t
            for t in (await s.execute(select(Track).where(Track.library_id == lib_id))).scalars().all()
        }
        assert len(tracks) == 3
        _tag(s, tracks["周杰伦/范特西/a.mp3"].id, "artists", "周杰伦")
        _tag(s, tracks["周杰伦/范特西/a.mp3"].id, "album", "范特西")
        _tag(s, tracks["薛之谦/初学者/c.mp3"].id, "artists", "薛之谦 / 郭顶")
        _tag(s, tracks["薛之谦/初学者/c.mp3"].id, "album_artist", "薛之谦")
        _tag(s, tracks["薛之谦/初学者/c.mp3"].id, "album", "初学者")
        await s.commit()

    artists = (await client.get(f"/api/tracks/facets?library_id={lib_id}&by=artist")).json()
    a = {g["name"]: g for g in artists["groups"]}
    assert artists["total"] == 3
    assert a["周杰伦"]["count"] == 2 and a["周杰伦"]["tagged"] == 1
    assert a["薛之谦"]["count"] == 1 and a["薛之谦"]["tagged"] == 1

    albums = (await client.get(f"/api/tracks/facets?library_id={lib_id}&by=album")).json()
    assert {g["name"] for g in albums["groups"]} == {"范特西", "八度空间", "初学者"}
    assert next(g for g in albums["groups"] if g["name"] == "八度空间")["tagged"] == 0

    assert (await client.get(f"/api/tracks?library_id={lib_id}&artist=周杰伦")).json()["total"] == 2
    assert (await client.get(f"/api/tracks?library_id={lib_id}&album=八度空间")).json()["total"] == 1
    both = (await client.get(f"/api/tracks?library_id={lib_id}&artist=薛之谦&album=初学者")).json()
    assert both["total"] == 1 and both["items"][0]["rel_path"] == "薛之谦/初学者/c.mp3"
    assert (await client.get(f"/api/tracks?library_id={lib_id}&artist=不存在")).json()["total"] == 0
    assert (await client.get(f"/api/tracks?library_id={lib_id}&artist=周杰伦&page_size=1")).json()["total"] == 2

    narrowed = (await client.get(f"/api/tracks/facets?library_id={lib_id}&by=album&q=八度")).json()
    assert [g["name"] for g in narrowed["groups"]] == ["八度空间"]
    assert (await client.get(f"/api/tracks/facets?library_id={lib_id}&by=bad")).status_code == 400
