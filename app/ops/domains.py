"""
Email domains used to recognise a client's mail.

A free-mail domain (gmail.com, outlook.com ...) never identifies a client:
anyone can send from it. Saving one on a client is refused, and email intake
never matches a sender on one.
"""

from __future__ import annotations

import re
from typing import Iterable, List

FREE_MAIL_DOMAINS = frozenset({
    "gmail.com", "googlemail.com", "yahoo.com", "yahoo.co.in", "yahoo.in", "ymail.com", "rocketmail.com",
    "outlook.com", "outlook.in", "hotmail.com", "hotmail.co.in", "live.com", "live.in", "msn.com",
    "icloud.com", "me.com", "mac.com", "aol.com", "proton.me", "protonmail.com", "pm.me",
    "rediffmail.com", "rediff.com", "zohomail.com", "zohomail.in", "yandex.com", "yandex.ru",
    "gmx.com", "gmx.net", "mail.com", "inbox.com", "fastmail.com", "tutanota.com", "hey.com",
    "qq.com", "163.com", "126.com", "sify.com", "indiatimes.com",
})

_DOMAIN = re.compile(r"^(?=.{4,253}$)([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")


class DomainError(ValueError):
    pass


def normalise(value: str) -> str:
    """'  @Acme.CO.IN ' → 'acme.co.in'; 'someone@acme.com' → 'acme.com'."""
    d = (value or "").strip().lower()
    if "@" in d:
        d = d.rsplit("@", 1)[1]
    return d.strip(". ")


def is_free_mail(domain: str) -> bool:
    return normalise(domain) in FREE_MAIL_DOMAINS


def clean_domains(values: Iterable[str]) -> List[str]:
    """Normalise, de-duplicate and validate; raise DomainError naming the first bad one."""
    out: List[str] = []
    for raw in values or []:
        d = normalise(raw)
        if not d:
            continue
        if not _DOMAIN.match(d):
            raise DomainError(f"'{d}' is not a valid email domain.")
        if d in FREE_MAIL_DOMAINS:
            raise DomainError(f"'{d}' is a free-mail domain. Anyone can send from it, so it can't identify a client.")
        if d not in out:
            out.append(d)
    return out
