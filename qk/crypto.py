# -*- coding: utf-8 -*-
"""账号密码本地加密存储（Fernet / AES-128-CBC + HMAC）。"""
import os
from cryptography.fernet import Fernet

from .config import KEY_PATH


def _load_key() -> bytes:
    if KEY_PATH.exists():
        return KEY_PATH.read_bytes().strip()
    key = Fernet.generate_key()
    KEY_PATH.write_bytes(key)
    try:
        os.chmod(KEY_PATH, 0o600)
    except Exception:
        pass
    return key


_fernet = Fernet(_load_key())


def encrypt(text: str) -> str:
    return _fernet.encrypt(text.encode("utf-8")).decode("ascii")


def decrypt(token: str) -> str:
    return _fernet.decrypt(token.encode("ascii")).decode("utf-8")
