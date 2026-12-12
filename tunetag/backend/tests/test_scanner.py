"""扫描器单元测试：用内存假存储，不碰网络也不碰 ffmpeg。

覆盖四个容易写错的地方：
1. 二次扫描必须全跳过（否则「增量 20 秒」根本做不到）
2. 目录 mtime 变了才重列（mtime 是目录级增量的唯一依据）
3. 软删除要走满 3 轮才置 missing，且文件回来后能复活
4. 移动识别靠 audio_hash 继承，不新建 track
"""

from __future__ import annotations

import pytest
from sqlalchemy import select

from app.models import Entry, Library, Track
from app.scan.scanner import Scanner
from app.storage.base import Capabilities, EntryInfo

MP3 = b"ID3\x04\x00\x00\x00\x00\x00\x00" + b"\xff\xfb\x90\x00" + bytes(range(256)) * 8
FLAC = b"fLaC" + bytes([0x00]) + (34).to_bytes(3, "big") + b"\x00" * 34 + bytes([0x81]) + (300).to_bytes(3, "big") + b"\x00" * 300 + bytes(range(256)) * 8
WAV = b"RIFF" + (900).to_bytes(4, "little") + b"WAVE" + b"fmt " + (16).to_bytes(4, "little") + b"\x00" * 16 + b"data" + (800).to_bytes(4, "little") + b"\x00" * 800


class FakeStorage:
    """``{(rel_path, mtime, payload)}`` 形式的极简 WebDAV 模拟。"""

    kind = "local"

    def __init__(self, files: dict[str, tuple[bytes, float]], dirs: set[str] | None = None) -> None:
        self.files = files
        # 目录必须显式存在：真实文件系统里「目录空了」不等于「目录没了」，
        # 若从文件路径反推，删掉最后一个文件会把目录一起弄消失。
        derived = {"/".join(path.split("/")[:-1]) for path in files}
        self.dirs = {d for d in derived if d} | (dirs or set())
        self.dir_mtime: dict[str, float] = {"": 1.0}
        for d in self.dirs:
            self.dir_mtime.setdefault(d, 10.0)
        self.list_calls: list[str] = []
        self.fetch_calls = 0

    def add_file(self, rel: str, payload: bytes, mtime: float) -> None:
        self.files[rel] = (payload, mtime)
        parent = "/".join(rel.split("/")[:-1])
        if parent:
            self.dirs.add(parent)
            self.dir_mtime.setdefault(parent, 10.0)

    def _children(self, rel: str) -> list[EntryInfo]:
        prefix = f"{rel}/" if rel else ""
        names: dict[str, EntryInfo] = {}
        for path, (payload, mtime) in self.files.items():
            if not path.startswith(prefix):
                continue
            rest = path[len(prefix) :]
            head, _, tail = rest.partition("/")
            child_rel = prefix + head
            if tail:
                names[head] = EntryInfo(child_rel, head, True, 0, self.dir_mtime.get(child_rel))
            else:
                names[head] = EntryInfo(child_rel, head, False, len(payload), mtime)
        for d in self.dirs:
            if d.startswith(prefix) and "/" not in d[len(prefix) :]:
                names.setdefault(d.rsplit("/", 1)[-1], EntryInfo(d, d.rsplit("/", 1)[-1], True, 0, self.dir_mtime.get(d)))
        return list(names.values())

    async def test(self) -> Capabilities:
        return Capabilities(bits=0b1111)

    async def list_dir(self, rel: str) -> list[EntryInfo]:
        self.list_calls.append(rel)
        return self._children(rel)

    async def stat(self, rel: str) -> EntryInfo:
        return EntryInfo(rel, rel.rsplit("/", 1)[-1], True, 0, self.dir_mtime.get(rel))

    async def fetch_range(self, rel: str, start: int, length: int) -> bytes:
        self.fetch_calls += 1
        payload = self.files[rel][0]
        return payload[start : start + length]

    async def download(self, rel, dest):  # pragma: no cover
        raise NotImplementedError

    async def upload(self, src, rel):  # pragma: no cover
        raise NotImplementedError

    async def move(self, src, dst):  # pragma: no cover
        raise NotImplementedError

    async def close(self) -> None:
        return None


def make_lib() -> Library:
    return Library(name="test", kind="local", root="/fake", config_json="{}")


async def scan(session, lib, adapter, force=False):
    return await Scanner(session, adapter).run(lib, force=force)


@pytest.mark.asyncio
async def test_full_then_incremental(session):
    lib = make_lib()
    session.add(lib)
    await session.commit()

    adapter = FakeStorage({"A/one.mp3": (MP3, 100.0), "B/two.flac": (FLAC, 200.0)})
    stats = await scan(session, lib, adapter)
    assert stats.tracks_added == 2
    assert stats.audio_seen == 2
    assert set(adapter.list_calls) == {"", "A", "B"}

    tracks = (await session.execute(select(Track))).scalars().all()
    assert {t.rel_path for t in tracks} == {"A/one.mp3", "B/two.flac"}
    mp3_track = next(t for t in tracks if t.format == "mp3")
    assert mp3_track.audio_hash is not None
    assert mp3_track.match_by == "audio_hash"

    adapter.list_calls.clear()
    before_fetch = adapter.fetch_calls
    stats2 = await scan(session, lib, adapter)
    assert stats2.meta_read == 0
    assert stats2.dirs_skipped == 2
    assert adapter.list_calls == [""]  # 只剩根目录重列
    assert adapter.fetch_calls == before_fetch


@pytest.mark.asyncio
async def test_dir_mtime_change_triggers_relist(session):
    lib = make_lib()
    session.add(lib)
    await session.commit()

    adapter = FakeStorage({"A/one.mp3": (MP3, 100.0)})
    await scan(session, lib, adapter)

    adapter.files["A/extra.flac"] = (FLAC, 101.0)
    adapter.dir_mtime["A"] = 11.0
    stats = await scan(session, lib, adapter)
    assert "A" in adapter.list_calls[-3:]
    assert stats.tracks_added == 1


@pytest.mark.asyncio
async def test_soft_delete_needs_three_rounds_and_revives(session):
    lib = make_lib()
    session.add(lib)
    await session.commit()

    payload = {"A/one.mp3": (MP3, 100.0)}
    adapter = FakeStorage(payload)
    await scan(session, lib, adapter)

    del adapter.files["A/one.mp3"]
    adapter.dir_mtime["A"] = 11.0

    for i in range(2):
        await scan(session, lib, adapter)
        track = (await session.execute(select(Track))).scalars().first()
        assert track.status != "missing", f"第 {i + 1} 轮不该标 missing"

    await scan(session, lib, adapter)
    track = (await session.execute(select(Track))).scalars().first()
    assert track.status == "missing"
    assert track.missing_rounds >= 3

    # 文件回来
    adapter.files["A/one.mp3"] = (MP3, 100.0)
    adapter.dir_mtime["A"] = 12.0
    stats = await scan(session, lib, adapter)
    track = (await session.execute(select(Track))).scalars().first()
    assert track.status == "new"
    assert track.missing_rounds == 0
    assert stats.resurrected >= 1


@pytest.mark.asyncio
async def test_move_detected_by_audio_hash(session):
    lib = make_lib()
    session.add(lib)
    await session.commit()

    adapter = FakeStorage({"A/one.mp3": (MP3, 100.0)})
    await scan(session, lib, adapter)
    track = (await session.execute(select(Track))).scalars().first()
    track_id = track.id

    # 从 A/ 挪到 B/：路径变了、内容没变
    del adapter.files["A/one.mp3"]
    adapter.files["B/one.mp3"] = (MP3, 300.0)
    adapter.dir_mtime["A"] = 11.0
    adapter.dir_mtime["B"] = 21.0
    stats = await scan(session, lib, adapter)

    tracks = (await session.execute(select(Track))).scalars().all()
    assert stats.moved == 1
    assert stats.tracks_added == 0
    assert len(tracks) == 1
    assert tracks[0].id == track_id
    assert tracks[0].rel_path == "B/one.mp3"


@pytest.mark.asyncio
async def test_ignored_files_and_non_audio(session):
    lib = make_lib()
    session.add(lib)
    await session.commit()

    adapter = FakeStorage(
        {
            "A/one.mp3": (MP3, 100.0),
            "A/.DS_Store": (b"junk", 100.0),
            "A/notes.txt": (b"text", 100.0),
            "A/cover.jpg": (b"\xff\xd8\xff\xe0", 100.0),
        }
    )
    stats = await scan(session, lib, adapter)
    assert stats.audio_seen == 1

    entries = (await session.execute(select(Entry))).scalars().all()
    kinds = {e.rel_path: e.kind for e in entries}
    assert kinds == {"A": "folder", "A/one.mp3": "audio", "A/cover.jpg": "image"}


@pytest.mark.asyncio
async def test_dir_with_untracked_audio_is_relisted(session):
    """上一轮扫描中途失败：entry 已落库、track 没建。

    目录被标成 scanned 且 mtime 没变，如果不特判，这些文件会永久停在
    「有文件、无曲目」的幽灵状态（真机上被代理 502 打断时就是这么发生的）。
    """
    lib = make_lib()
    session.add(lib)
    await session.commit()

    adapter = FakeStorage({"A/one.mp3": (MP3, 100.0)})
    folder = Entry(library_id=lib.id, rel_path="A", name="A", kind="folder", state="scanned", scan_mtime=10.0, mtime=10.0)
    session.add(folder)
    await session.flush()
    session.add(Entry(library_id=lib.id, parent_id=folder.id, rel_path="A/one.mp3", name="one.mp3", kind="audio", state="scanned", size=len(MP3), mtime=100.0))
    await session.commit()

    stats = await scan(session, lib, adapter)
    assert stats.tracks_added == 1
    track = (await session.execute(select(Track))).scalars().first()
    assert track is not None and track.rel_path == "A/one.mp3"


@pytest.mark.asyncio
async def test_scan_progress_is_fine_grained(session):
    """扫描进度不能恒 100%：done=已处理、total=已发现，列目录阶段也要推。

    旧实现每层推 (discovered, discovered)，慢网盘列目录期间用户看到的就是
    「4/4 卡住不动」。这里锁死新语义，防止回退。
    """
    lib = make_lib()
    session.add(lib)
    await session.commit()

    adapter = FakeStorage({"A/one.mp3": (MP3, 100.0), "B/two.flac": (FLAC, 200.0)})
    pushes: list[tuple[int, int, str]] = []

    async def progress(done: int, total: int, message: str) -> None:
        pushes.append((done, total, message))

    stats = await Scanner(session, adapter, progress).run(lib)
    assert stats.audio_seen == 2
    assert pushes, "扫描过程至少要推一次进度"
    assert all(d <= t for d, t, _ in pushes), "done 不能超过 total"
    assert any(d < t for d, t, _ in pushes), "必须出现 done<total 的中间态"
    assert any("正在列目录" in m for _, _, m in pushes), "列目录阶段要有进度消息"
    assert pushes[-1][0] == pushes[-1][1] == 2, "终态进度收满"
    assert "扫描完成" in pushes[-1][2]


@pytest.mark.asyncio
async def test_scan_progress_is_fine_grained(session):
    """扫描进度不能恒 100%：done=已处理、total=已发现，列目录阶段也要推。

    旧实现每层推 (discovered, discovered)，慢网盘列目录期间用户看到的就是
    「4/4 卡住不动」。这里锁死新语义，防止回退。
    """
    lib = make_lib()
    session.add(lib)
    await session.commit()

    adapter = FakeStorage({"A/one.mp3": (MP3, 100.0), "B/two.flac": (FLAC, 200.0)})
    pushes: list[tuple[int, int, str]] = []

    async def progress(done: int, total: int, message: str) -> None:
        pushes.append((done, total, message))

    stats = await Scanner(session, adapter, progress).run(lib)
    assert stats.audio_seen == 2
    assert pushes, "扫描过程至少要推一次进度"
    assert all(d <= t for d, t, _ in pushes), "done 不能超过 total"
    assert any(d < t for d, t, _ in pushes), "必须出现 done<total 的中间态"
    assert any("正在列目录" in m for _, _, m in pushes), "列目录阶段要有进度消息"
    assert pushes[-1][0] == pushes[-1][1] == 2, "终态进度收满"
    assert "扫描完成" in pushes[-1][2]


@pytest.mark.asyncio
async def test_scan_stops_when_user_cancels(session):
    """取消/暂停要在目录层边界生效，不能让扫描闷头跑完整个网盘。"""
    lib = make_lib()
    session.add(lib)
    await session.commit()

    adapter = FakeStorage(
        {
            "A/one.mp3": (MP3, 100.0),
            "B/two.flac": (FLAC, 200.0),
            "C/three.wav": (WAV, 300.0),
        }
    )
    checks = 0

    async def stop() -> bool:
        nonlocal checks
        checks += 1
        return checks > 1  # 放行根目录层，下一层停

    stats = await Scanner(session, adapter, None, stop).run(lib)
    assert checks >= 2
    assert stats.dirs_listed == 1, "停止后不应继续列下一层目录"
    assert stats.audio_seen == 0


@pytest.mark.asyncio
async def test_scan_stops_when_user_cancels(session):
    """取消/暂停要在目录层边界生效，不能让扫描闷头跑完整个网盘。"""
    lib = make_lib()
    session.add(lib)
    await session.commit()

    adapter = FakeStorage(
        {
            "A/one.mp3": (MP3, 100.0),
            "B/two.flac": (FLAC, 200.0),
            "C/three.wav": (WAV, 300.0),
        }
    )
    checks = 0

    async def stop() -> bool:
        nonlocal checks
        checks += 1
        return checks > 1  # 放行根目录层，下一层停

    stats = await Scanner(session, adapter, None, stop).run(lib)
    assert checks >= 2
    assert stats.dirs_listed == 1, "停止后不应继续列下一层目录"
    assert stats.audio_seen == 0
