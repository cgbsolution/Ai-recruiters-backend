"""
Gmail for email intake: consent, tokens and reading. Read-only on purpose:
the only scope asked for is gmail.readonly, so nothing here can send, delete
or label mail.

Kept apart from app.services.google_calendar_service: that connects one
person's calendar; this connects a shared requirements mailbox, with its own
consent, so neither gains the other's access.
"""

from __future__ import annotations

import base64
from typing import List, Optional
from urllib.parse import urlencode

import httpx

from app.config import settings

SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
API = "https://gmail.googleapis.com/gmail/v1/users/me"
MAX_PAGES = 100


class GmailError(RuntimeError):
    """Something went wrong talking to Google. The message is safe to show."""


class AccessEnded(GmailError):
    """The consent was withdrawn or expired: someone has to connect again."""


class MessageGone(GmailError):
    pass


def configured() -> bool:
    return bool(settings.GOOGLE_CLIENT_ID and settings.GOOGLE_CLIENT_SECRET)


def consent_url(state: str) -> str:
    return AUTH_URL + "?" + urlencode({
        "client_id": settings.GOOGLE_CLIENT_ID, "redirect_uri": settings.GOOGLE_REDIRECT_URI,
        "response_type": "code", "scope": SCOPE, "access_type": "offline",
        "prompt": "consent select_account", "state": state,
    })


def _http() -> httpx.Client:
    return httpx.Client(timeout=30)


def _token_call(data: dict) -> dict:
    try:
        with _http() as http:
            resp = http.post(TOKEN_URL, data={"client_id": settings.GOOGLE_CLIENT_ID,
                                              "client_secret": settings.GOOGLE_CLIENT_SECRET, **data})
    except httpx.TransportError as exc:
        raise GmailError("Google could not be reached. It will be tried again.") from exc
    if resp.status_code == 200:
        return resp.json()
    try:
        code = resp.json().get("error")
    except ValueError:
        code = None
    if code == "invalid_grant":
        raise AccessEnded("Google no longer allows access to this mailbox. Connect it again.")
    raise GmailError(f"Google refused the sign-in ({code or resp.status_code}).")


def exchange_code(code: str) -> dict:
    """{"access_token", "refresh_token"} for a consent just given."""
    tokens = _token_call({"grant_type": "authorization_code", "code": code,
                          "redirect_uri": settings.GOOGLE_REDIRECT_URI})
    if SCOPE not in (tokens.get("scope") or "").split():
        raise GmailError("Permission to read email was not given. Connect again and leave that box ticked.")
    if not tokens.get("refresh_token"):
        raise GmailError("Google did not give lasting access. Connect again.")
    return tokens


def access_token(refresh_token: str) -> str:
    return _token_call({"grant_type": "refresh_token", "refresh_token": refresh_token})["access_token"]


def revoke(refresh_token: str) -> None:
    """Best effort: the token is deleted here either way."""
    try:
        with _http() as http:
            http.post(REVOKE_URL, data={"token": refresh_token})
    except httpx.HTTPError:
        pass


def _get(token: str, path: str, params: Optional[dict] = None) -> dict:
    try:
        with _http() as http:
            resp = http.get(API + path, params=params, headers={"Authorization": f"Bearer {token}"})
    except httpx.TransportError as exc:
        raise GmailError("Gmail could not be reached. It will be tried again.") from exc
    if resp.status_code == 200:
        return resp.json()
    if resp.status_code == 404:
        raise MessageGone("This email is no longer in the mailbox.")
    if resp.status_code == 401:
        raise AccessEnded("Google no longer allows access to this mailbox. Connect it again.")
    if resp.status_code == 403 and ("accessNotConfigured" in resp.text or "SERVICE_DISABLED" in resp.text):
        raise GmailError("The Gmail API is not enabled in your Google Cloud project. Enable it, then try again.")
    raise GmailError(f"Gmail answered with an error ({resp.status_code}). It will be tried again.")


def address(token: str) -> str:
    return _get(token, "/profile")["emailAddress"].strip().lower()


def list_since(token: str, epoch: int) -> List[dict]:
    """[{"id", "threadId"}] received since `epoch`, oldest first. Gmail leaves
    out spam and trash by itself."""
    out: List[dict] = []
    params = {"q": f"after:{int(epoch)} -in:sent -in:drafts -category:promotions -category:social",
              "maxResults": 500}
    for _ in range(MAX_PAGES):
        page = _get(token, "/messages", params)
        out += page.get("messages") or []
        if not page.get("nextPageToken"):
            break
        params = {**params, "pageToken": page["nextPageToken"]}
    else:
        raise GmailError("Too much new mail to list at once.")
    return out[::-1]


def message(token: str, message_id: str) -> dict:
    return _get(token, f"/messages/{message_id}", {"format": "full"})


def attachment(token: str, message_id: str, attachment_id: str) -> bytes:
    data = _get(token, f"/messages/{message_id}/attachments/{attachment_id}").get("data") or ""
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))
