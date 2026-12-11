"""Placeholder email domains (GRPH-2102).

A new account email on a domain reserved for documentation or testing can never receive
mail, so the account it creates can never get a password reset, an invite or an alert.
This module owns the one check for that. It is applied where a person TYPES a new
account email (sign-up, org and platform invites) and nowhere else: never on login or a
read path, so an account that already exists on such a domain still signs in, and never
on server-provisioned accounts (``bootstrap.DEFAULT_EMAIL``, the seed), which nobody typed.

The set is RFC 2606 / RFC 6761 and nothing more: no DNS or MX lookup (a self-hosted box
may be offline) and no disposable-provider list (a list needs upkeep). ``email-validator``
already refuses part of it (``.test`` and friends as special-use); this check covers the
rest, chiefly ``example.com``/``.net``/``.org``, which it accepts.
"""

from __future__ import annotations

from app.config import settings

# Second-level domains reserved for documentation (RFC 2606 §3). A subdomain of one is
# just as undeliverable, so the match is on the suffix.
PLACEHOLDER_DOMAINS: frozenset[str] = frozenset({"example.com", "example.net", "example.org"})

# Top-level domains reserved for testing and documentation (RFC 2606 §2, RFC 6761 §6).
PLACEHOLDER_TLDS: frozenset[str] = frozenset({"example", "test", "invalid", "localhost"})


def email_domain(addr: str) -> str:
    """The part after the last ``@``, lower-cased and without a trailing dot."""
    return (addr or "").rsplit("@", 1)[-1].strip().rstrip(".").lower()


def is_placeholder_email(addr: str) -> bool:
    """True when ``addr``'s domain is reserved and cannot receive mail. Case-insensitive.

    Lookalikes are not placeholders: ``examples.com`` and ``myexample.com`` are real
    registrable names, so the match is on whole labels, never a substring."""
    domain = email_domain(addr)
    if not domain:
        return False
    labels = domain.split(".")
    if labels[-1] in PLACEHOLDER_TLDS:
        return True
    return any(domain == d or domain.endswith("." + d) for d in PLACEHOLDER_DOMAINS)


def placeholder_refusal(addr: str) -> str | None:
    """The refusal message for a NEW account email, or None when it may be used.

    None whenever ``ALLOW_PLACEHOLDER_EMAILS`` is on. The message names the domain and
    says what to do instead, because "invalid email" alone reads as a typo."""
    if settings.allow_placeholder_emails or not is_placeholder_email(addr):
        return None
    return (
        f"{email_domain(addr)} is a reserved placeholder domain that cannot receive mail; "
        "use an email address that can receive mail"
    )


def check_new_account_email(addr):
    """Pydantic-validator shape: return ``addr`` or raise ``ValueError`` (a 422).

    Runs as a ``mode="before"`` validator, so a non-string is passed through for
    ``EmailStr`` to refuse in its own words."""
    if not isinstance(addr, str):
        return addr
    msg = placeholder_refusal(addr.strip())
    if msg is not None:
        raise ValueError(msg)
    return addr
