"""
app.services.token_crypto: OAuth tokens encrypted at rest (AES-256-GCM),
each bound to the record it belongs to.
"""
import base64
import os

import pytest

from app.config import settings
from app.services import token_crypto as tc

KEY = base64.urlsafe_b64encode(os.urandom(32)).decode()
CTX = "mailbox:7:google:lead@client.example"


@pytest.fixture(autouse=True)
def keyed(monkeypatch):
    monkeypatch.setattr(settings, "MAILBOX_TOKEN_KEY", KEY)
    monkeypatch.setattr(settings, "MAILBOX_TOKEN_KEYS_OLD", "")


def test_round_trip_and_no_plaintext_in_the_stored_value():
    secret = "1//0gRefreshTokenValue-abc_DEF"
    stored = tc.encrypt(secret, context=CTX)
    assert stored.startswith("v1.") and secret not in stored
    assert tc.decrypt(stored, context=CTX) == secret
    # A fresh nonce every time: the same token never encrypts the same way twice.
    assert tc.encrypt(secret, context=CTX) != stored


def test_a_value_moved_to_another_record_does_not_decrypt():
    stored = tc.encrypt("token", context=CTX)
    with pytest.raises(tc.TokenDecryptError):
        tc.decrypt(stored, context="mailbox:8:google:someone@else.example")


def test_tampering_is_detected():
    stored = tc.encrypt("token", context=CTX)
    head, body = stored.rsplit(".", 1)
    flipped = body[:-2] + ("A" if body[-2] != "A" else "B") + body[-1]
    for bad in (f"{head}.{flipped}", stored + "x", "v2" + stored[2:], "plain-token", "", "v1.zz.abc"):
        with pytest.raises(tc.TokenDecryptError):
            tc.decrypt(bad, context=CTX)


def test_the_feature_refuses_to_start_without_a_valid_key(monkeypatch):
    for value, why in (("", "not set"), ("not base64!!", "not valid base64"),
                       (base64.b64encode(b"short").decode(), "32 bytes")):
        monkeypatch.setattr(settings, "MAILBOX_TOKEN_KEY", value)
        assert not tc.configured() and why in tc.problem()
        with pytest.raises(tc.TokenKeyMissing):
            tc.require()
        with pytest.raises(tc.TokenKeyMissing):
            tc.encrypt("token", context=CTX)
    # The error never repeats the key it was given.
    monkeypatch.setattr(settings, "MAILBOX_TOKEN_KEY", "c2VjcmV0LWJ1dC10b28tc2hvcnQ=")
    assert "c2VjcmV0" not in tc.problem()


def test_standard_and_url_safe_base64_keys_are_both_accepted(monkeypatch):
    raw = os.urandom(32)
    monkeypatch.setattr(settings, "MAILBOX_TOKEN_KEY", base64.b64encode(raw).decode())
    stored = tc.encrypt("token", context=CTX)
    monkeypatch.setattr(settings, "MAILBOX_TOKEN_KEY", base64.urlsafe_b64encode(raw).decode().rstrip("="))
    assert tc.decrypt(stored, context=CTX) == "token"


def test_rotation_keeps_old_values_readable_until_rewritten(monkeypatch):
    old_value = tc.encrypt("token", context=CTX)
    new_key = tc.new_key()
    monkeypatch.setattr(settings, "MAILBOX_TOKEN_KEY", new_key)
    # Without the old key listed, the old value is unreadable (said plainly).
    with pytest.raises(tc.TokenDecryptError, match="no longer configured"):
        tc.decrypt(old_value, context=CTX)
    monkeypatch.setattr(settings, "MAILBOX_TOKEN_KEYS_OLD", KEY)
    assert tc.needs_reencrypt(old_value)
    assert tc.decrypt(old_value, context=CTX) == "token"
    rewritten = tc.reencrypt(old_value, context=CTX)
    assert not tc.needs_reencrypt(rewritten) and tc.reencrypt(rewritten, context=CTX) == rewritten
    monkeypatch.setattr(settings, "MAILBOX_TOKEN_KEYS_OLD", "")
    assert tc.decrypt(rewritten, context=CTX) == "token"


def test_a_context_is_required():
    with pytest.raises(ValueError):
        tc.encrypt("token", context=" ")
    with pytest.raises(ValueError):
        tc.encrypt("", context=CTX)
