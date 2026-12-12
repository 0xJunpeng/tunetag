"""按格式读写标签（mutagen）。

**为什么写标签一定要整文件重写**：ID3v2 在文件头、Vorbis 在元数据块链、MP4
在 moov 里。改一个 20 字节的标题，后面几 MB 的音频数据要么整体挪位，要么
留下碎片。mutagen 的做法是「读入 → 改 → 全量写出」，所以远程库的写回链路
必然是「下载 → 本地改 → 上传」（计划 §7.1），没有捷径。

WAV / AIFF 有个专属坑：mutagen 保存时把 ID3v2 写在 ``RIFF``/``FORM`` **之前**，
之后再用魔数判断格式会把它当成 mp3（``core/fingerprint.py`` 里已用
``OffsetReader`` 兼容）。这里不做修正——那是标准允许的写法，改不得。

格式分派不能信 ``mutagen.File()`` 的自动判断，原因同上：带 ID3 的 WAV 会被
认成 MP3。一律按扩展名显式选类型。
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from pathlib import Path

from ..sources.base import split_list

# 扩展名 → 驱动
DRIVERS = {
    ".mp3": "mp3",
    ".wav": "wav",
    ".aif": "aiff",
    ".aiff": "aiff",
    ".dsf": "dsf",
    ".flac": "vorbis",
    ".ogg": "vorbis",
    ".opus": "vorbis",
    ".m4a": "mp4",
    ".mp4": "mp4",
    ".ape": "ape",
}

SUPPORTED_WRITE = {".mp3", ".wav", ".aif", ".aiff", ".flac", ".ogg", ".opus", ".m4a", ".ape", ".dsf"}


class TagError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass
class Snapshot:
    """写前快照。存进 ``apply_log.before``，也是回滚的唯一依据。"""

    format: str
    tags: dict[str, str] = field(default_factory=dict)
    duration: float | None = None
    size: int = 0
    has_cover: bool = False
    cover_sha1: str | None = None
    cover_size: int | None = None
    audio_hash: str | None = None
    raw_keys: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "format": self.format,
            "tags": self.tags,
            "duration": self.duration,
            "size": self.size,
            "has_cover": self.has_cover,
            "cover_sha1": self.cover_sha1,
            "cover_size": self.cover_size,
            "audio_hash": self.audio_hash,
            "raw_keys": self.raw_keys,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Snapshot":
        return cls(
            format=data.get("format") or "unknown",
            tags=dict(data.get("tags") or {}),
            duration=data.get("duration"),
            size=int(data.get("size") or 0),
            has_cover=bool(data.get("has_cover")),
            cover_sha1=data.get("cover_sha1"),
            cover_size=data.get("cover_size"),
            audio_hash=data.get("audio_hash"),
            raw_keys=list(data.get("raw_keys") or []),
        )


def driver_for(path: Path) -> str | None:
    return DRIVERS.get(path.suffix.lower())


def _open(path: Path):
    """显式按扩展名打开。返回 (audio, driver)。"""
    driver = driver_for(path)
    if driver is None:
        raise TagError("tag.unsupported_format", f"不支持的格式：{path.suffix}")

    if driver == "mp3":
        from mutagen.mp3 import MP3 as Cls
    elif driver == "wav":
        from mutagen.wave import WAVE as Cls
    elif driver == "aiff":
        from mutagen.aiff import AIFF as Cls
    elif driver == "dsf":
        from mutagen.dsf import DSF as Cls
    elif driver == "mp4":
        from mutagen.mp4 import MP4 as Cls
    elif driver == "ape":
        from mutagen.monkeysaudio import MonkeysAudio as Cls
    else:
        from mutagen import File as Cls  # flac / ogg / opus 结构差异大，交给自动判断

    try:
        audio = Cls(str(path))
    except Exception as exc:  # noqa: BLE001 - 坏文件抛的异常类型很杂
        raise TagError("tag.open_failed", f"{type(exc).__name__}: {exc}") from exc
    if audio is None:
        raise TagError("tag.open_failed", "无法解析该文件")
    return audio, driver


# ---------------------------------------------------------------- 读


def _id3_get(tags, key: str) -> str | None:
    if tags is None:
        return None
    frame = tags.get(key)
    if frame is None:
        return None
    text = getattr(frame, "text", None)
    if not text:
        return None
    value = str(text[0]).strip()
    return value or None


_ID3_MAP = {
    "title": "TIT2",
    "artists": "TPE1",
    "album": "TALB",
    "album_artist": "TPE2",
    "track_no": "TRCK",
    "disc_no": "TPOS",
    "genre": "TCON",
    "composer": "TCOM",
    "isrc": "TSRC",
}

_VORBIS_MAP = {
    "title": "title",
    "artists": "artist",
    "album": "album",
    "album_artist": "albumartist",
    "track_no": "tracknumber",
    "disc_no": "discnumber",
    "genre": "genre",
    "composer": "composer",
    "isrc": "isrc",
    "lyrics": "lyrics",
}

_MP4_MAP = {
    "title": "\xa9nam",
    "artists": "\xa9ART",
    "album": "\xa9alb",
    "album_artist": "aART",
    "genre": "\xa9gen",
    "composer": "\xa9wrt",
    "lyrics": "\xa9lyr",
}

_APE_MAP = {
    "title": "Title",
    "artists": "Artist",
    "album": "Album",
    "album_artist": "Album Artist",
    "genre": "Genre",
    "composer": "Composer",
    "isrc": "ISRC",
    "lyrics": "Lyrics",
}


def _first(value) -> str | None:
    if value is None:
        return None
    if isinstance(value, (list, tuple)):
        if not value:
            return None
        value = value[0]
    text = str(value).strip()
    return text or None


def read_tags(path: Path) -> dict[str, str]:
    audio, driver = _open(path)
    return extract(audio, driver)


def extract(audio, driver: str) -> dict[str, str]:
    """从已解析的 mutagen 对象里取统一字段。

    单独抽出来是为了远程读（``write/remote.py``）能复用：那边拿到的是
    ``LazyFile(buf)`` 构造的对象，不是磁盘路径。
    """
    out: dict[str, str] = {}
    tags = audio.tags

    if driver in ("mp3", "wav", "aiff", "dsf"):
        for name, key in _ID3_MAP.items():
            value = _id3_get(tags, key)
            if value:
                out[name] = value
        if tags is not None:
            year = _id3_get(tags, "TDRC") or _id3_get(tags, "TYER")
            if year:
                out["year"] = year
            uslt = tags.getall("USLT") if hasattr(tags, "getall") else []
            if uslt and getattr(uslt[0], "text", None):
                out["lyrics"] = str(uslt[0].text)
            comm = tags.getall("COMM") if hasattr(tags, "getall") else []
            if comm and getattr(comm[0], "text", None):
                text = comm[0].text
                out["comment"] = str(text[0] if isinstance(text, list) else text)
    elif driver == "vorbis":
        if tags:
            for name, key in _VORBIS_MAP.items():
                value = _first(tags.get(key))
                if value:
                    out[name] = value
            date = _first(tags.get("date")) or _first(tags.get("year"))
            if date:
                out["year"] = date
    elif driver == "mp4":
        if tags:
            for name, key in _MP4_MAP.items():
                value = _first(tags.get(key))
                if value:
                    out[name] = value
            day = _first(tags.get("\xa9day"))
            if day:
                out["year"] = day
            trkn = tags.get("trkn")
            if trkn:
                no, total = (list(trkn[0]) + [None, None])[:2]
                out["track_no"] = f"{no}/{total}" if total else str(no)
            disk = tags.get("disk")
            if disk:
                no, total = (list(disk[0]) + [None, None])[:2]
                out["disc_no"] = f"{no}/{total}" if total else str(no)
    elif driver == "ape":
        if tags:
            for name, key in _APE_MAP.items():
                value = _first(tags.get(key))
                if value:
                    out[name] = value
            year = _first(tags.get("Year"))
            if year:
                out["year"] = year
            track = _first(tags.get("Track"))
            if track:
                out["track_no"] = track
            disc = _first(tags.get("Disc"))
            if disc:
                out["disc_no"] = disc

    # 网易云/QQ 的歌词都带 LRC 时间轴，写回时优先落 .lrc 文件，字段里也留一份
    return out


def read_cover(path: Path) -> tuple[bytes, str] | None:
    """返回 (data, mime)。没有封面返回 None。"""
    audio, driver = _open(path)
    tags = audio.tags
    try:
        if driver in ("mp3", "wav", "aiff", "dsf"):
            apic = tags.getall("APIC") if tags is not None else []
            if apic:
                frame = apic[0]
                return bytes(frame.data), frame.mime or "image/jpeg"
        elif driver == "vorbis":
            pictures = getattr(audio, "pictures", None) or []
            if pictures:
                pic = pictures[0]
                return bytes(pic.data), pic.mime or "image/jpeg"
        elif driver == "mp4":
            covr = tags.get("covr") if tags else None
            if covr:
                from mutagen.mp4 import MP4Cover

                item = covr[0]
                mime = "image/png" if getattr(item, "imageformat", None) == MP4Cover.FORMAT_PNG else "image/jpeg"
                return bytes(item), mime
        elif driver == "ape":
            data = tags.get("Cover Art (Front)") if tags else None
            if data:
                raw = data if isinstance(data, bytes) else bytes(data.value)
                # APEv2 封面格式：文件名 + \x00 + 图片数据
                _, _, blob = raw.partition(b"\x00")
                return blob, "image/jpeg"
    except Exception:  # noqa: BLE001 - 封面坏了不该阻塞读标签
        return None
    return None


def read_duration(path: Path) -> float | None:
    try:
        audio, _ = _open(path)
        length = getattr(getattr(audio, "info", None), "length", None)
        return round(float(length), 3) if length else None
    except Exception:  # noqa: BLE001
        return None


# ---------------------------------------------------------------- 写


def _prepare_cover(data: bytes, px: int) -> tuple[bytes, str]:
    """校验并缩放封面。小于 50×50 的拒绝（多半是占位图或缩略图）。"""
    try:
        from io import BytesIO

        from PIL import Image
    except Exception:  # noqa: BLE001 - 没装 pillow 就原样写入
        return data, "image/jpeg"

    try:
        img = Image.open(BytesIO(data))
        img.load()
    except Exception as exc:  # noqa: BLE001
        raise TagError("tag.bad_cover", f"封面不是有效图片：{exc}") from exc
    if img.width < 50 or img.height < 50:
        raise TagError("tag.cover_too_small", f"封面太小（{img.width}×{img.height}），拒绝写入")

    if max(img.width, img.height) > px:
        img = img.convert("RGB")
        img.thumbnail((px, px), Image.LANCZOS)
    if img.mode not in ("RGB", "L") or (img.format or "").lower() not in ("jpeg", "jpg", "png"):
        img = img.convert("RGB")
    buf = BytesIO()
    if (img.format or "").lower() == "png":
        img.save(buf, format="PNG", optimize=True)
        return buf.getvalue(), "image/png"
    img.save(buf, format="JPEG", quality=88, optimize=True)
    return buf.getvalue(), "image/jpeg"


def _split_no(value: str) -> tuple[int | None, int | None]:
    head, _, tail = value.partition("/")
    no = int(head) if head.strip().isdigit() else None
    total = int(tail) if tail.strip().isdigit() else None
    return no, total


def _drop(tags, key: str) -> None:
    """各家的 tag 容器对 ``pop(key, default)`` 支持不一致（Vorbis 只接受一个
    参数），统一走 ``del``。"""
    try:
        if key in tags:
            del tags[key]
    except (KeyError, TypeError, ValueError):
        try:
            tags.pop(key)  # type: ignore[call-arg]
        except Exception:  # noqa: BLE001
            pass


def write_tags(
    path: Path,
    values: dict[str, str | None],
    cover: bytes | None = None,
    cover_mime: str = "image/jpeg",
    remove_cover: bool = False,
    cover_px: int = 1000,
    id3_version: int = 4,
) -> None:
    """``values`` 的语义：键出现 = 要改；值为 None = 删除该字段；键不出现 = 原样保留。

    这个语义是回滚能工作的前提——回滚时把快照里没有的字段显式置 None，
    才不会留下上一次写入的残留帧。
    """
    audio, driver = _open(path)
    tags = audio.tags
    if tags is None:
        audio.add_tags()
        tags = audio.tags

    if cover is not None:
        cover, cover_mime = _prepare_cover(cover, cover_px)

    if driver in ("mp3", "wav", "aiff", "dsf"):
        from mutagen.id3 import APIC, COMM, TALB, TCOM, TCON, TDRC, TIT2, TPE1, TPE2, TPOS, TRCK, TSRC, TYER, USLT

        simple = {
            "title": TIT2,
            "artists": TPE1,
            "album": TALB,
            "album_artist": TPE2,
            "track_no": TRCK,
            "disc_no": TPOS,
            "genre": TCON,
            "composer": TCOM,
            "isrc": TSRC,
        }
        for name, frame_cls in simple.items():
            if name not in values:
                continue
            value = values[name]
            if value is None or value == "":
                _drop(tags, frame_cls.__name__)
            else:
                tags.delall(frame_cls.__name__)
                tags.add(frame_cls(encoding=3, text=[value]))

        if "year" in values:
            _drop(tags, "TDRC")
            _drop(tags, "TYER")
            _drop(tags, "TDAT")
            year = values["year"]
            if year:
                if id3_version >= 4:
                    tags.add(TDRC(encoding=3, text=[year]))
                else:
                    tags.add(TYER(encoding=3, text=[year[:4]]))

        if "lyrics" in values:
            tags.delall("USLT")
            if values["lyrics"]:
                tags.add(USLT(encoding=3, lang="chi", desc="", text=values["lyrics"]))

        if "comment" in values:
            tags.delall("COMM")
            if values["comment"]:
                tags.add(COMM(encoding=3, lang="chi", desc="", text=[values["comment"]]))

        if cover is not None:
            tags.delall("APIC")
            tags.add(APIC(encoding=3, mime=cover_mime, type=3, desc="Cover", data=cover))
        elif remove_cover:
            tags.delall("APIC")

        if driver == "mp3":
            audio.save(v2_version=id3_version)
        else:
            audio.save()

    elif driver == "vorbis":
        for name, key in _VORBIS_MAP.items():
            if name not in values:
                continue
            value = values[name]
            if value is None or value == "":
                _drop(tags, key)
            else:
                tags[key] = [value]
        if "year" in values:
            _drop(tags, "date")
            _drop(tags, "year")
            if values["year"]:
                tags["date"] = [values["year"]]
        if cover is not None and hasattr(audio, "add_picture"):
            from mutagen.flac import Picture

            audio.clear_pictures()
            pic = Picture()
            pic.type = 3
            pic.mime = cover_mime
            pic.desc = "Cover"
            pic.data = cover
            audio.add_picture(pic)
        elif remove_cover and hasattr(audio, "clear_pictures"):
            audio.clear_pictures()
        audio.save()

    elif driver == "mp4":
        from mutagen.mp4 import MP4Cover

        for name, key in _MP4_MAP.items():
            if name not in values:
                continue
            value = values[name]
            if value is None or value == "":
                _drop(tags, key)
            else:
                tags[key] = [value]
        if "track_no" in values:
            value = values["track_no"]
            if not value:
                _drop(tags, "trkn")
            else:
                no, total = _split_no(value)
                tags["trkn"] = [(no or 0, total or 0)]
        if "disc_no" in values:
            value = values["disc_no"]
            if not value:
                _drop(tags, "disk")
            else:
                no, total = _split_no(value)
                tags["disk"] = [(no or 0, total or 0)]
        if "year" in values:
            _drop(tags, "\xa9day")
            if values["year"]:
                tags["\xa9day"] = [values["year"]]
        if cover is not None:
            fmt = MP4Cover.FORMAT_PNG if cover_mime == "image/png" else MP4Cover.FORMAT_JPEG
            tags["covr"] = [MP4Cover(cover, imageformat=fmt)]
        elif remove_cover:
            _drop(tags, "covr")
        audio.save()

    elif driver == "ape":
        for name, key in _APE_MAP.items():
            if name not in values:
                continue
            value = values[name]
            if value is None or value == "":
                _drop(tags, key)
            else:
                tags[key] = value
        if "year" in values:
            _drop(tags, "Year")
            if values["year"]:
                tags["Year"] = values["year"]
        if "track_no" in values:
            _drop(tags, "Track")
            if values["track_no"]:
                tags["Track"] = values["track_no"]
        if "disc_no" in values:
            _drop(tags, "Disc")
            if values["disc_no"]:
                tags["Disc"] = values["disc_no"]
        if cover is not None:
            tags["Cover Art (Front)"] = b"cover.jpg\x00" + cover
        elif remove_cover:
            _drop(tags, "Cover Art (Front)")
        audio.save()
    else:
        raise TagError("tag.unsupported_format", f"不支持写入：{driver}")


def set_lyrics(text: str, path_hint: Path) -> None:
    """占位：歌词落 .lrc 由 write/apply.py 负责（它知道同目录 rel 路径）。"""


def snapshot(path: Path, audio_hash: str | None = None) -> Snapshot:
    tags = read_tags(path)
    cover = read_cover(path)
    duration = read_duration(path)
    size = path.stat().st_size
    return Snapshot(
        format=driver_for(path) or "unknown",
        tags=tags,
        duration=duration,
        size=size,
        has_cover=cover is not None,
        cover_sha1=hashlib.sha1(cover[0]).hexdigest() if cover else None,
        cover_size=len(cover[0]) if cover else None,
        audio_hash=audio_hash,
        raw_keys=sorted(tags.keys()),
    )


def artists_text(value: str | None) -> list[str]:
    return split_list(value)
