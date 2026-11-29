"""Domain scopes from ADR 011 / ADR 015, and write scopes from ADR 017."""

from __future__ import annotations

from collections.abc import Iterable

from personal_brain.records import DOMAINS

DOMAIN_SCOPES: dict[str, str] = {
    domain: f"brain:{domain}:read" for domain in sorted(DOMAINS)
}
WRITE_SCOPES: dict[str, str] = {
    domain: f"brain:{domain}:write" for domain in sorted(DOMAINS)
}
SCOPE_TO_DOMAIN: dict[str, str] = {scope: domain for domain, scope in DOMAIN_SCOPES.items()}
WRITE_SCOPE_TO_DOMAIN: dict[str, str] = {scope: domain for domain, scope in WRITE_SCOPES.items()}
READ_SCOPES: tuple[str, ...] = tuple(DOMAIN_SCOPES.values())
# Every scope the authorization server knows. A new client gets READ_SCOPES by default.
ALL_SCOPES: tuple[str, ...] = READ_SCOPES + tuple(WRITE_SCOPES.values())


def is_known_scope(scope: str) -> bool:
    return scope in SCOPE_TO_DOMAIN or scope in WRITE_SCOPE_TO_DOMAIN


def domains_from_scopes(scopes: Iterable[str]) -> list[str]:
    """Return the domains a token may read. Unknown scopes are ignored."""
    found = {SCOPE_TO_DOMAIN[scope] for scope in scopes if scope in SCOPE_TO_DOMAIN}
    return sorted(found)


def write_domains_from_scopes(scopes: Iterable[str]) -> list[str]:
    """Return the domains a token may write. A write needs the read scope too (ADR 017)."""
    granted = set(scopes)
    readable = set(domains_from_scopes(granted))
    found = {WRITE_SCOPE_TO_DOMAIN[s] for s in granted if s in WRITE_SCOPE_TO_DOMAIN}
    return sorted(found & readable)


def write_scope_without_read(scopes: Iterable[str]) -> list[str]:
    """Write scopes whose read scope is missing from the same list."""
    granted = set(scopes)
    return sorted(
        scope
        for scope, domain in WRITE_SCOPE_TO_DOMAIN.items()
        if scope in granted and DOMAIN_SCOPES[domain] not in granted
    )


def intersect_domains(
    deployment: Iterable[str] | None, token_domains: Iterable[str]
) -> list[str]:
    """A token can narrow the deployment scope, never widen it.

    No domain scope means the caller reads nothing.
    """
    granted = set(token_domains)
    if not granted:
        return []
    if deployment is None:
        return sorted(granted)
    return sorted(granted & set(deployment))
