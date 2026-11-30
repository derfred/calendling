"""Encryption of the refresh tokens in the database, with TOKEN_KEY."""

from __future__ import annotations

import base64
import hashlib
import logging

from cryptography.fernet import Fernet, InvalidToken

log = logging.getLogger(__name__)


class TokenBox:
    def __init__(self, key: str):
        if not key:
            raise ValueError("TOKEN_KEY is empty")
        self._fernet = Fernet(base64.urlsafe_b64encode(hashlib.sha256(key.encode()).digest()))

    def seal(self, token: str) -> str:
        return self._fernet.encrypt(token.encode()).decode()

    def open(self, sealed: str) -> str | None:
        """None if it was sealed with another key: the configured token is used instead."""
        try:
            return self._fernet.decrypt(sealed.encode()).decode()
        except InvalidToken:
            log.warning("stored token unreadable: TOKEN_KEY changed")
            return None
