"""WebDAV 库。

P0 在 123pan 上实测出来的四条约束，这里都照着写：

1. **能力不能看响应头**：123pan 不返回 ``Accept-Ranges``，但 Range 请求正常
   返回 206。所以 ``test()`` 发真实请求验证，不信 header。
2. **PUT 不隐式建父集合**：父目录不存在直接 409，必须自己 MKCOL，
   且 MKCOL 对已存在目录返回 405，要当成功处理。
3. **集合没有 getcontentlength**：PROPFIND 对目录返回 404 是 RFC 允许的，
   不要把它当条目异常。
4. **href 是主机根下的绝对路径**（``/webdav/xxx``），用 urljoin 拼到带
   ``/webdav/`` 的 base 上会变成 ``/webdav/webdav/xxx`` → 404。
"""

from __future__ import annotations

import asyncio
import posixpath
import urllib.parse
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

import httpx

from .base import (
    CAP_DELETE,
    CAP_MKCOL,
    CAP_MOVE,
    CAP_PROPS_MTIME,
    CAP_PUT,
    CAP_RANGE,
    Capabilities,
    EntryInfo,
    StorageError,
)

PROPFIND_BODY = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<d:propfind xmlns:d="DAV:"><d:prop>'
    "<d:resourcetype/><d:getcontentlength/><d:getlastmodified/><d:displayname/>"
    "</d:prop></d:propfind>"
)


def _localname(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _parse_propfind(xml: bytes) -> list[tuple[str, bool, int, float | None]]:
    """返回 [(href, is_dir, size, mtime)]。命名空间前缀各服务器不同，按 localname 匹配。"""
    from xml.etree import ElementTree as ET

    try:
        root = ET.fromstring(xml)
    except ET.ParseError as exc:
        raise StorageError("storage.bad_xml", f"PROPFIND 响应不是合法 XML：{exc}") from exc

    out: list[tuple[str, bool, int, float | None]] = []
    for resp in root:
        if _localname(resp.tag) != "response":
            continue
        href = ""
        is_dir = False
        size = 0
        mtime: float | None = None
        for child in resp:
            name = _localname(child.tag)
            if name == "href":
                href = (child.text or "").strip()
            elif name == "propstat":
                for prop_child in child:
                    if _localname(prop_child.tag) != "prop":
                        continue
                    for item in prop_child:
                        key = _localname(item.tag)
                        if key == "resourcetype":
                            if any(_localname(x.tag) == "collection" for x in item):
                                is_dir = True
                        elif key == "getcontentlength":
                            try:
                                size = int((item.text or "0").strip())
                            except ValueError:
                                size = 0
                        elif key == "getlastmodified":
                            mtime = _http_date(item.text)
        if href:
            out.append((href, is_dir, size, mtime))
    return out


def _http_date(value: str | None) -> float | None:
    if not value:
        return None
    try:
        dt = parsedate_to_datetime(value.strip())
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


async def _aiter_file(path: Path, chunk: int = 1 << 20):
    """把本地文件喂给 httpx 的异步流式上传。

    同步 ``read`` 在 async 生成器里会短暂阻塞 event loop，但单块 1 MiB 的
    磁盘读只有微秒级；换来的是不用把 300 MB 整个塞进内存。
    """
    with path.open("rb") as fh:
        while True:
            data = fh.read(chunk)
            if not data:
                break
            yield data
            await asyncio.sleep(0)


class WebDAVStorage:
    kind = "webdav"

    def __init__(
        self,
        base_url: str,
        username: str = "",
        password: str = "",
        timeout: float = 30.0,
        verify: bool = True,
    ) -> None:
        if not base_url.endswith("/"):
            base_url += "/"
        self.base_url = base_url
        parts = urllib.parse.urlsplit(base_url)
        self._origin = f"{parts.scheme}://{parts.netloc}"
        self._base_path = parts.path.rstrip("/")
        self._client = httpx.AsyncClient(
            auth=httpx.BasicAuth(username, password) if username else None,
            timeout=httpx.Timeout(timeout, connect=15.0),
            verify=verify,
            follow_redirects=True,
            limits=httpx.Limits(max_connections=32, max_keepalive_connections=16),
        )

    # ---- 请求（带重试）----
    async def _request(self, method: str, url: str, *, retries: int = 3, **kwargs) -> httpx.Response:
        """幂等请求重试。

        实盘教训：扫描 400 多个文件时，代理/网盘会偶发 502、连接被掐。
        一次失败就抛会毁掉整轮扫描——单文件失败必须只影响单文件。
        """
        last: Exception | None = None
        for attempt in range(retries):
            try:
                resp = await self._client.request(method, url, **kwargs)
                if resp.status_code in (429, 500, 502, 503, 504) and attempt < retries - 1:
                    await asyncio.sleep(0.4 * (2**attempt))
                    continue
                return resp
            except httpx.HTTPError as exc:
                last = exc
                if attempt < retries - 1:
                    await asyncio.sleep(0.4 * (2**attempt))
                    continue
        raise StorageError("storage.network", f"{method} {url} 失败：{last}")

    # ---- URL ----
    def _url(self, rel: str) -> str:
        rel = rel.strip("/")
        if not rel:
            return self.base_url
        quoted = "/".join(urllib.parse.quote(seg, safe="") for seg in rel.split("/"))
        return f"{self.base_url}{quoted}"

    def _to_rel(self, href: str) -> str:
        path = urllib.parse.unquote(urllib.parse.urlsplit(href).path)
        if self._base_path and path.startswith(self._base_path):
            path = path[len(self._base_path) :]
        return path.strip("/")

    # ---- 能力探测 ----
    async def test(self, write: bool = False) -> Capabilities:
        caps = Capabilities()

        try:
            opt = await self._client.request("OPTIONS", self.base_url)
            dav = opt.headers.get("dav", "")
            if "1" not in dav and "2" not in dav:
                caps.notes.append(f"OPTIONS 未声明 DAV: {dav!r}（继续按 WebDAV 试探）")
        except httpx.HTTPError as exc:
            raise StorageError("storage.unreachable", f"连不上：{exc}") from exc

        entries = await self.list_dir("")
        sample = next((e for e in entries if not e.is_dir and e.size > 0), None)
        if sample is None:
            caps.notes.append("根目录没有文件，无法验证 Range")
        else:
            resp = await self._request("GET", self._url(sample.rel_path), headers={"Range": "bytes=0-0"})
            if resp.status_code == 206 and len(resp.content) == 1:
                caps.bits |= CAP_RANGE
            elif resp.status_code == 200:
                caps.notes.append("Range 被忽略（返回 200 全量），该库将下载整文件读标签")
            else:
                caps.notes.append(f"Range 探测异常：HTTP {resp.status_code}")

        if sample is not None and sample.mtime is not None:
            caps.bits |= CAP_PROPS_MTIME
            # 秒级精度是 WebDAV 的常态（getlastmodified 是 HTTP-date）
            caps.mtime_precision = 1.0
        if any(e.is_dir for e in entries):
            caps.bits |= CAP_MKCOL | CAP_DELETE

        if write:
            caps.bits |= await self._probe_write()

        return caps

    async def _probe_write(self) -> int:
        """在 ``.tunetag-probe/`` 下跑一遍 MKCOL→PUT→MOVE→DELETE，跑完删干净。"""
        bits = 0
        base = ".tunetag-probe"
        try:
            await self.mkdir(base)
            bits |= CAP_MKCOL
            await self.upload_bytes(b"tunetag-probe", f"{base}/a.tmp")
            bits |= CAP_PUT
            await self.move(f"{base}/a.tmp", f"{base}/a.bin")
            bits |= CAP_MOVE
            await self.delete(f"{base}/a.bin")
            bits |= CAP_DELETE
        except StorageError:
            pass
        finally:
            try:
                await self.delete(base)
            except StorageError:
                pass
        return bits

    # ---- 列举 ----
    async def list_dir(self, rel: str) -> list[EntryInfo]:
        resp = await self._request(
            "PROPFIND",
            self._url(rel),
            content=PROPFIND_BODY.encode(),
            headers={"Depth": "1", "Content-Type": "application/xml; charset=utf-8"},
        )
        if resp.status_code == 404:
            raise StorageError("storage.not_found", f"目录不存在：{rel or '/'}")
        if resp.status_code not in (200, 207):
            raise StorageError("storage.propfind_failed", f"PROPFIND {rel or '/'} → HTTP {resp.status_code}")

        self_rel = rel.strip("/")
        out: list[EntryInfo] = []
        for href, is_dir, size, mtime in _parse_propfind(resp.content):
            item_rel = self._to_rel(href)
            if item_rel == self_rel:  # 第一条是自身
                continue
            if not item_rel:
                continue
            out.append(
                EntryInfo(
                    rel_path=item_rel,
                    name=posixpath.basename(item_rel),
                    is_dir=is_dir,
                    size=size,
                    mtime=mtime,
                )
            )
        return out

    async def stat(self, rel: str) -> EntryInfo:
        resp = await self._request(
            "PROPFIND",
            self._url(rel),
            content=PROPFIND_BODY.encode(),
            headers={"Depth": "0", "Content-Type": "application/xml; charset=utf-8"},
        )
        if resp.status_code == 404:
            raise StorageError("storage.not_found", f"不存在：{rel}")
        if resp.status_code not in (200, 207):
            raise StorageError("storage.propfind_failed", f"PROPFIND {rel} → HTTP {resp.status_code}")
        items = _parse_propfind(resp.content)
        if not items:
            raise StorageError("storage.not_found", f"不存在：{rel}")
        _, is_dir, size, mtime = items[0]
        return EntryInfo(
            rel_path=rel.strip("/"), name=posixpath.basename(rel.strip("/")), is_dir=is_dir, size=size, mtime=mtime
        )

    # ---- 读 ----
    async def fetch_range(self, rel: str, start: int, length: int) -> bytes:
        if length <= 0:
            return b""
        end = start + length - 1
        resp = await self._request("GET", self._url(rel), headers={"Range": f"bytes={start}-{end}"})
        if resp.status_code == 206:
            return resp.content
        if resp.status_code == 200:
            # 服务器忽略 Range：只能截取（意味着整文件已经下来了，记日志由调用方处理）
            return resp.content[start : start + length]
        if resp.status_code in (416, 404):
            return b""
        raise StorageError("storage.read_failed", f"读取 {rel} 失败：HTTP {resp.status_code}")

    async def download(self, rel: str, dest: Path) -> None:
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        async with self._client.stream("GET", self._url(rel)) as resp:
            if resp.status_code != 200:
                raise StorageError("storage.download_failed", f"下载 {rel} 失败：HTTP {resp.status_code}")
            with dest.open("wb") as fh:
                async for chunk in resp.aiter_bytes(1 << 16):
                    fh.write(chunk)

    # ---- 写 ----
    async def mkdir(self, rel: str) -> None:
        resp = await self._client.request("MKCOL", self._url(rel))
        if resp.status_code in (201, 405):  # 405 = 已存在
            return
        raise StorageError("storage.mkcol_failed", f"建目录 {rel} 失败：HTTP {resp.status_code}")

    async def ensure_parent(self, rel: str) -> None:
        parent = posixpath.dirname(rel.strip("/"))
        if not parent:
            return
        # 逐级建，服务端不保证递归
        parts = parent.split("/")
        for i in range(1, len(parts) + 1):
            await self.mkdir("/".join(parts[:i]))

    async def upload(self, src: Path, rel: str) -> None:
        src = Path(src)
        await self.ensure_parent(rel)
        size = src.stat().st_size
        # httpx 0.28+ 在 AsyncClient 上不接受 file-like content（会报
        # "Attempted to send a sync request"），必须给 bytes 或 async iterable。
        # 小文件直接读进内存；大文件（这类库里 300 MB 的 WAV 是常态）用
        # 异步生成器 + 显式 Content-Length，避免 chunked 编码被网盘拒收。
        if size <= 32 * 1024 * 1024:
            resp = await self._client.put(self._url(rel), content=src.read_bytes())
        else:
            resp = await self._client.put(
                self._url(rel),
                content=_aiter_file(src),
                headers={"Content-Length": str(size)},
            )
        if resp.status_code not in (200, 201, 204):
            raise StorageError("storage.upload_failed", f"上传 {rel} 失败：HTTP {resp.status_code}")

    async def upload_bytes(self, data: bytes, rel: str) -> None:
        await self.ensure_parent(rel)
        resp = await self._client.put(self._url(rel), content=data)
        if resp.status_code not in (200, 201, 204):
            raise StorageError("storage.upload_failed", f"上传 {rel} 失败：HTTP {resp.status_code}")

    async def move(self, src: str, dst: str, *, overwrite: bool = True) -> None:
        """MOVE 到目标；``overwrite=False`` 用于自动分类，绝不覆盖已有文件。

        写回流程是「上传临时文件 → MOVE 覆盖原文件」，需要 ``Overwrite: T``；
        自动分类只往不存在的路径搬，用 ``Overwrite: F`` 让服务端在并发窗口
        期兜底（目标恰好被别的程序放进了文件就回 412，任务标记冲突）。
        """
        await self.ensure_parent(dst)
        headers = {"Destination": self._url(dst), "Overwrite": "T" if overwrite else "F"}
        resp = await self._client.request("MOVE", self._url(src), headers=headers)
        if resp.status_code in (201, 204):
            return
        if not overwrite and resp.status_code in (412, 409, 405):
            raise StorageError("storage.conflict", f"目标已存在，未覆盖：{dst}")

        # 123pan 对「Overwrite: T 且目标已存在」返回 500（实测：100 字节的小
        # 文件也一样，与大小无关）。P0 只测过"重命名到不存在的名字"，所以
        # 这条路径当时没暴露。降级方案：先删目标再 MOVE。
        # 仅限 overwrite=True（写回的原子替换）：调用方手里有完整本地副本。
        if overwrite and resp.status_code in (409, 500, 502, 503):
            await self.delete(dst)
            retry = await self._client.request("MOVE", self._url(src), headers=headers)
            if retry.status_code in (201, 204):
                return
            raise StorageError(
                "storage.move_failed", f"MOVE {src} → {dst} 失败：HTTP {retry.status_code}"
            )

        raise StorageError("storage.move_failed", f"MOVE {src} → {dst} 失败：HTTP {resp.status_code}")

    async def delete(self, rel: str) -> None:
        resp = await self._client.request("DELETE", self._url(rel), headers={"Depth": "infinity"})
        if resp.status_code not in (200, 204, 404):
            raise StorageError("storage.delete_failed", f"删除 {rel} 失败：HTTP {resp.status_code}")

    async def close(self) -> None:
        await self._client.aclose()


def warn_mtime_precision(mtime: float | None) -> str:
    """给 UI 用的可读说明（秒级 mtime 会导致同秒二次写入测不出变化）。"""
    if mtime is None:
        return "无 mtime"
    return datetime.fromtimestamp(mtime, timezone.utc).isoformat()
