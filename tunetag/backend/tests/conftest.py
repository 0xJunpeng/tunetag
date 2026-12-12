import os
import sys
import tempfile
from pathlib import Path

import pytest
import pytest_asyncio

# 必须在 import app.* 之前设置：Settings 在首次实例化时读环境变量
_TEST_ROOT = Path(tempfile.mkdtemp(prefix="tunetag-test-"))
os.environ["TUNETAG_DATA_DIR"] = str(_TEST_ROOT / "data")
os.environ["TUNETAG_DB_URL"] = f"sqlite+aiosqlite:///{_TEST_ROOT}/data/tunetag.db"
os.environ.pop("TUNETAG_SECRET", None)

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine  # noqa: E402

from app.models import Base  # noqa: E402


@pytest_asyncio.fixture
async def session(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/t.db")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as s:
        yield s
    await engine.dispose()


@pytest_asyncio.fixture
async def client():
    """ASGI 直连，不占端口。"""
    import httpx

    from app.main import create_app

    app = create_app()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        # 手动跑 lifespan 的等价物
        from app.db import init_schema

        await init_schema()
        yield c


@pytest.fixture
def music_dir(tmp_path):
    """三首合成曲 + 一个图 + 一个非音频文件。"""
    d = tmp_path / "music"
    (d / "A").mkdir(parents=True)
    (d / "B").mkdir(parents=True)
    (d / "A" / "one.mp3").write_bytes(b"ID3\x04\x00\x00\x00\x00\x00\x00" + b"\xff\xfb\x90\x00" + b"\x01" * 4000)
    # 合法 FLAC 头：STREAMINFO(34B, 非最后) + PADDING(最后)
    flac = b"fLaC" + bytes([0x00]) + (34).to_bytes(3, "big") + b"\x00" * 34
    flac += bytes([0x81]) + (300).to_bytes(3, "big") + b"\x00" * 300 + bytes(range(256)) * 8
    (d / "A" / "two.flac").write_bytes(flac)
    wav_fmt = b"fmt " + (16).to_bytes(4, "little") + b"\x01\x00\x02\x00" + (44100).to_bytes(4, "little") + b"\x10\xb0\x02\x00\x04\x00\x10\x00"
    wav_data = b"data" + (800).to_bytes(4, "little") + bytes(range(256)) * 3 + b"\x00" * 32
    wav_body = b"WAVE" + wav_fmt + wav_data
    (d / "B" / "three.wav").write_bytes(b"RIFF" + len(wav_body).to_bytes(4, "little") + wav_body)
    (d / "cover.jpg").write_bytes(b"\xff\xd8\xff\xe0" + b"\x00" * 100)
    (d / "notes.txt").write_text("ignore me")
    (d / ".DS_Store").write_bytes(b"junk")
    return d
