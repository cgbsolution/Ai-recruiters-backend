"""
A Gmail message as plain facts: who sent it, what it says, what is attached.
No network and no database.
"""

from __future__ import annotations

import base64
import os
import re
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.header import decode_header, make_header
from email.utils import parseaddr
from html.parser import HTMLParser
from typing import Dict, List, Optional

MAX_TEXT = 40_000
MAX_ATTACHMENTS = 5
MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024
DOCUMENTS = (".pdf", ".docx", ".doc")

_FORWARD_MARK = re.compile(r"^[ >*]*(?:-{2,}\s*(?:Forwarded message|Original Message)\s*-{2,}|Begin forwarded message:)",
                           re.I | re.M)
_FROM_LINE = re.compile(r"^[ >*]*From:\**\s*(.+)$", re.I | re.M)
_FORWARD_SUBJECT = re.compile(r"^\s*(?:fwd?|fw)\s*:", re.I)
_ADDRESS = re.compile(r"[A-Za-z0-9._%+\-']+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")


@dataclass
class Attachment:
    name: str
    size: int
    attachment_id: Optional[str]
    data: Optional[str]


@dataclass
class Mail:
    from_address: str
    from_name: str
    subject: str
    received_at: datetime
    text: str
    verified: bool
    original_from: Optional[str] = None
    attachments: List[Attachment] = field(default_factory=list)


class _Text(HTMLParser):
    _BLOCK = {"p", "div", "br", "tr", "li", "table", "h1", "h2", "h3", "h4", "ul", "ol", "blockquote"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: List[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("style", "script", "head"):
            self._skip += 1
        elif tag in self._BLOCK:
            self.parts.append("\n- " if tag == "li" else "\n")
        elif tag in ("td", "th"):
            self.parts.append(" | ")

    def handle_endtag(self, tag):
        if tag in ("style", "script", "head"):
            self._skip = max(0, self._skip - 1)

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(re.sub(r"\s+", " ", data))


def html_to_text(html: str) -> str:
    p = _Text()
    p.feed(html)
    p.close()
    return "".join(p.parts)


def _tidy(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\x00", "").replace("\xa0", " ")
    return re.sub(r"\n{3,}", "\n\n", re.sub(r"[ \t]+\n", "\n", text)).strip()


def _header(headers: Optional[list], name: str) -> str:
    for h in headers or []:
        if (h.get("name") or "").lower() == name:
            try:
                return str(make_header(decode_header(h.get("value") or "")))
            except (LookupError, ValueError):
                return h.get("value") or ""
    return ""


def _decode(part: dict) -> str:
    data = (part.get("body") or {}).get("data") or ""
    raw = base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))
    m = re.search(r"charset=\"?([\w\-]+)", _header(part.get("headers"), "content-type"), re.I)
    for charset in ("utf-8", m.group(1) if m else "cp1252"):
        try:
            return raw.decode(charset)
        except (LookupError, UnicodeDecodeError):
            continue
    return raw.decode("utf-8", "replace")


def _walk(part: dict, mail: Dict) -> str:
    mime = (part.get("mimeType") or "").lower()
    name = part.get("filename") or ""
    body = part.get("body") or {}
    if mime == "message/rfc822":  # forwarded as an attachment
        sender = parseaddr(_header(part.get("headers"), "from"))[1]
        inner = part.get("parts") or []
        sender = sender or next((parseaddr(_header(p.get("headers"), "from"))[1] for p in inner), "")
        if sender:
            mail["original"] = sender.lower()
        return "\n".join(_walk(p, mail) for p in inner)
    if name:
        mail["files"].append(Attachment(name[:200], int(body.get("size") or 0), body.get("attachmentId"),
                                        body.get("data")))
        return ""
    if mime == "multipart/alternative":
        parts = part.get("parts") or []
        texts = [(p.get("mimeType"), _walk(p, mail)) for p in parts]
        plain = next((t for m, t in texts if m == "text/plain" and t.strip()), None)
        return plain if plain is not None else "\n".join(t for _, t in texts)
    if part.get("parts"):
        return "\n".join(_walk(p, mail) for p in part["parts"])
    if mime == "text/plain":
        return _decode(part)
    if mime == "text/html":
        return html_to_text(_decode(part))
    return ""


def forwarded_from(subject: str, text: str) -> Optional[str]:
    """The original sender's address in a mail a colleague forwarded."""
    mark = _FORWARD_MARK.search(text)
    if mark is None and not _FORWARD_SUBJECT.match(subject):
        return None
    line = _FROM_LINE.search(text, mark.end() if mark else 0)
    found = _ADDRESS.search(line.group(1)) if line else None
    return found.group(0).lower() if found else None


def read(message: dict) -> Mail:
    payload = message.get("payload") or {}
    headers = payload.get("headers")
    name, sender = parseaddr(_header(headers, "from"))
    subject = _header(headers, "subject")[:500]
    found: Dict = {"files": [], "original": None}
    text = _tidy(_walk(payload, found))[:MAX_TEXT]
    # Gmail writes its own verdict first; any lower ones came with the mail.
    verdict = _header(headers, "authentication-results")
    return Mail(
        from_address=sender.strip().lower()[:320], from_name=name[:200], subject=subject,
        received_at=datetime.fromtimestamp(int(message.get("internalDate") or 0) / 1000, timezone.utc).replace(tzinfo=None),
        text=text,
        verified=verdict.strip().lower().startswith("mx.google.com") and bool(re.search(r"\bdmarc=pass\b", verdict, re.I)),
        original_from=(found["original"] or forwarded_from(subject, text) or None),
        attachments=found["files"],
    )


def document_text(name: str, data: bytes) -> str:
    """Text of an attached JD, after the same safety checks as an upload.
    Raises ValueError / RuntimeError with a message fit to show."""
    from app.services.file_safety import check_resume_file
    from app.services.resume_service import extract_text

    ext = os.path.splitext(name)[1].lower()
    with tempfile.TemporaryDirectory(prefix="intake-") as folder:
        path = os.path.join(folder, "attachment" + ext)
        with open(path, "wb") as fh:
            fh.write(data)
        check_resume_file(path)
        return _tidy(extract_text(path))[:MAX_TEXT]
