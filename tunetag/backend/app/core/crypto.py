"""凭据加密（AES-256-GCM）。

计划 §6 要求「连接参数存 config，凭据另存并加密」。单机单用户场景下
对称加密足够：密钥不进 DB，DB 备份泄露不等于凭据泄露。

密钥来源优先级：``TUNETAG_SECRET`` 环境变量 → ``data/secret.key``（首次生成，
权限 0600）→ 两者都当口令用 sha256 派生 32 字节。

选 pycryptodome 而非 cryptography：后者的 cp313 macOS x86_64 wheel 在本机
装不上（要从源码编 Rust），前者有现成 wheel。功能上 AES-GCM 完全够用，
而且自带完整性校验——改一个字节解出来就报错，不会悄悄解出乱码。
"""

from __future__ import annotations

import base64
import hashlib
import os
from pathlib import Path

from Crypto.Cipher import AES
from Crypto.Random import get_random_bytes

from ..config import get_settings

_PREFIX = "enc:v1:"


def _key() -> bytes:
    settings = get_settings()
    if settings.secret:
        raw = settings.secret.encode()
    else:
        key_file: Path = settings.data_dir / "secret.key"
        if key_file.exists():
            raw = key_file.read_bytes().strip()
        else:
            raw = base64.urlsafe_b64encode(get_random_bytes(32))
            key_file.write_bytes(raw)
            key_file.chmod(0o600)
    return hashlib.sha256(raw).digest()


def encrypt(plain: str) -> str:
    if not plain:
        return ""
    nonce = get_random_bytes(12)
    cipher = AES.new(_key(), AES.MODE_GCM, nonce=nonce)
    payload, tag = cipher.encrypt_and_digest(plain.encode())
    blob = base64.urlsafe_b64encode(nonce + tag + payload).decode()
    return _PREFIX + blob


def decrypt(value: str | None) -> str:
    if not value:
        return ""
    if not value.startswith(_PREFIX):
        return value  # 兼容明文写入的旧配置
    blob = base64.urlsafe_b64decode(value[len(_PREFIX) :].encode())
    nonce, tag, payload = blob[:12], blob[12:28], blob[28:]
    cipher = AES.new(_key(), AES.MODE_GCM, nonce=nonce)
    return cipher.decrypt_and_verify(payload, tag).decode()
