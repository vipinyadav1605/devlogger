"""Encrypted model field used to keep secrets (e.g. GitHub tokens) out of the DB in plain text."""
import base64
import hashlib
import logging

from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings
from django.db import models

logger = logging.getLogger(__name__)


def _get_fernet():
    """Build a Fernet instance from GITHUB_TOKEN_ENCRYPTION_KEY.

    If the dedicated key is not configured we derive one from SECRET_KEY so the
    app keeps working out of the box. Set a dedicated key in production: rotating
    SECRET_KEY would otherwise make previously stored tokens unreadable.
    """
    key = getattr(settings, "GITHUB_TOKEN_ENCRYPTION_KEY", None)
    if not key:
        digest = hashlib.sha256(settings.SECRET_KEY.encode()).digest()
        key = base64.urlsafe_b64encode(digest)
    if isinstance(key, str):
        key = key.encode()
    return Fernet(key)


def encrypt_value(value):
    if not value:
        return value
    return _get_fernet().encrypt(value.encode()).decode()


def decrypt_value(value):
    if not value:
        return value
    try:
        return _get_fernet().decrypt(value.encode()).decode()
    except InvalidToken:
        # Legacy rows written before encryption was introduced hold plain text.
        # Return them unchanged so existing tokens keep working; they are
        # re-encrypted on the next save (and by migration 0003).
        logger.warning("Encrypted field contained a non-encrypted value; treating it as legacy plain text.")
        return value


class EncryptedTextField(models.TextField):
    """TextField that is transparently encrypted at rest with Fernet."""

    def from_db_value(self, value, expression, connection):
        return decrypt_value(value)

    def get_prep_value(self, value):
        value = super().get_prep_value(value)
        return encrypt_value(value)
