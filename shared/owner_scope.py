"""Owner scope: the user below the space, for templates that keep data per user.

A template is scoped to a space by the `SPACE` header (RAG_TEMPLATE_CONTRACT.md). A
template whose manifest says ``"scope": "owner"`` (the memory template) also keeps each
user's data apart, and is told whose call it is by the gateway:

  OWNER: <user_id>     the signed-in user of the request
  OWNER-SCOPE: all     an admin route acting on every user's data (list, delete)

Gateway side: the auth middleware records the user (`set_request_owner`), and every call
to a template builds its headers with `space_headers()`, which adds the owner. Headers are
built here, never copied from the client, so a client cannot name another owner. The
admin routes wrap their call in `with all_owners():`.

Template side: `shared/rag_core/api/owner_scope.py` — a middleware in front of every
route refuses a call that names no owner (fail closed: a gateway path that forgot the
owner gets a 400, not everyone's data), binds the caller (`current_owner()`), and maps
the request's system id to the owner's own (`owner_system_id`); a storage guard refuses
any storage call that is not the current owner's.
"""

from __future__ import annotations

import hashlib
import re
from contextlib import contextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass
from typing import Iterator, Optional

OWNER_HEADER = "OWNER"
OWNER_SCOPE_HEADER = "OWNER-SCOPE"
ALL_OWNERS = "all"
SCOPES = ("space", "owner")

# ── gateway side ───────────────────────────────────────────────────────────────

_request_owner: ContextVar[Optional[str]] = ContextVar("request_owner", default=None)
_all_owners: ContextVar[bool] = ContextVar("all_owners", default=False)


def set_request_owner(user_id: Optional[str]) -> None:
    """Record the request's signed-in user (None: anonymous). Called once per request."""
    _request_owner.set(user_id or None)


@contextmanager
def all_owners() -> Iterator[None]:
    """Calls made inside act on every user's data. Admin routes only."""
    token = _all_owners.set(True)
    try:
        yield
    finally:
        _all_owners.reset(token)


def owner_headers() -> dict[str, str]:
    if _all_owners.get():
        return {OWNER_SCOPE_HEADER: ALL_OWNERS}
    owner = _request_owner.get()
    return {OWNER_HEADER: owner} if owner else {}


def space_headers(space_id) -> dict[str, str]:
    """The headers of every gateway call to a template: the space and its caller."""
    return {"SPACE": str(space_id), **owner_headers()}


# ── template side ──────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Owner:
    user_id: Optional[str]  # None when `all` is set, or for background work (system_suffix)
    all: bool = False
    #: Background work on one owner's system knows the system, not the user.
    system_suffix: Optional[str] = None

    @property
    def suffix(self) -> str:
        """The owner part of this owner's system ids."""
        return self.system_suffix or owner_suffix(self.user_id or "")


class OwnerRefused(Exception):
    """A call an owner-scoped template must not serve; answered 400 {code, message}."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def parse_owner(headers, *, allow_all: bool) -> Owner:
    """The caller a request names. Refuses no owner, both headers, an unknown scope,
    and `all` on a route that acts for one owner."""
    owner = (headers.get(OWNER_HEADER) or "").strip()
    scope = (headers.get(OWNER_SCOPE_HEADER) or "").strip()
    if owner and scope:
        raise OwnerRefused("owner_ambiguous", f"send {OWNER_HEADER} or {OWNER_SCOPE_HEADER}, not both")
    if scope:
        if scope != ALL_OWNERS:
            raise OwnerRefused("owner_scope_unknown", f"{OWNER_SCOPE_HEADER} must be '{ALL_OWNERS}'")
        if not allow_all:
            raise OwnerRefused("owner_scope_all_refused", "this route acts for one owner only")
        return Owner(user_id=None, all=True)
    if owner:
        return Owner(user_id=owner)
    raise OwnerRefused("owner_required", f"this template keeps data per user: {OWNER_HEADER} is required")


_current: ContextVar[Optional[Owner]] = ContextVar("current_owner", default=None)


def bind_owner(owner: Optional[Owner]) -> Token:
    return _current.set(owner)


def unbind_owner(token: Token) -> None:
    _current.reset(token)


def current_owner() -> Owner:
    owner = _current.get()
    if owner is None:
        raise RuntimeError("no owner bound: this code runs only inside an owner-scoped request")
    return owner


# ── per-owner system ids ───────────────────────────────────────────────────────
# Storage stays in the REAL space (its DB user/schema, folder, connector and delete);
# each owner gets a system id of their own inside it. The id holds a hash of the user,
# never the user id itself, because it becomes table and folder names.

_OWNER_SUFFIX = re.compile(r"__o[0-9a-f]{12}$")


def owner_suffix(user_id: str) -> str:
    return "__o" + hashlib.sha256(user_id.encode("utf-8")).hexdigest()[:12]


def owner_system_id(system_id: str, user_id: str) -> str:
    return system_id + owner_suffix(user_id)


def is_owner_system_id(system_id: Optional[str]) -> bool:
    return bool(system_id) and bool(_OWNER_SUFFIX.search(system_id))


def base_system_id(system_id: str) -> str:
    return _OWNER_SUFFIX.sub("", system_id)


# ── a user's files ─────────────────────────────────────────────────────────────
# Inside an owner-scoped request the space's raw folder is the owner's own,
# <space>/<owner system id>/raw: get_raw_dir and raw_dir_key read this, so the shared
# ingest code reads that user's uploads without a change. Unbound (every other
# template, the gateway, OWNER-SCOPE: all) it is the space's shared <space>/raw.

_raw_owner: ContextVar[Optional[str]] = ContextVar("raw_owner_system_id", default=None)


def bind_raw_owner(system_id: Optional[str]) -> Token:
    return _raw_owner.set(system_id)


def unbind_raw_owner(token: Token) -> None:
    _raw_owner.reset(token)


def raw_segments() -> tuple[str, ...]:
    """The raw folder's path below the space: ("raw",) or (<owner system id>, "raw")."""
    owner = _raw_owner.get()
    return (owner, "raw") if owner else ("raw",)


@contextmanager
def acting_for_system(system_id: str) -> Iterator[None]:
    """Background work on one system (the ingest sweeper): for an owner's system, act
    as that owner — the storage guard admits only that owner's system, and the raw
    folder is theirs. Any other system: nothing is bound."""
    match = _OWNER_SUFFIX.search(system_id or "")
    if not match:
        yield
        return
    token = bind_owner(Owner(user_id=None, system_suffix=match.group(0)))
    raw_token = bind_raw_owner(system_id)
    try:
        yield
    finally:
        unbind_raw_owner(raw_token)
        unbind_owner(token)


def manifest_scope(manifest: dict) -> str:
    scope = manifest.get("scope", "space")
    if scope not in SCOPES:
        raise ValueError(f"scope {scope!r}: expected one of {list(SCOPES)}")
    return scope
