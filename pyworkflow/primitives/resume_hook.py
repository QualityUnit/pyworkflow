"""
Resume hook primitive for external event delivery.

Allows external systems to deliver payloads to suspended workflows.
Uses events for idempotency checks (no separate hook storage needed).

Hook tokens
-----------
A hook token is a bearer capability: whoever holds it can deliver a payload
to the waiting workflow. Each hook therefore gets its own random secret when
it is created::

    <run_id>:<hook_id>:pwhk_<43 url-safe characters>

The run_id and hook_id are kept in the token so it can be routed to the right
event log. They are not secret and authenticate nothing; the secret part
does. Only the SHA-256 digest of the whole token is persisted (in the
``HOOK_CREATED`` event as ``token_hash`` and in ``Hook.token``). The raw token
is handed to the workflow's ``on_created`` callback once, when the hook is
created, and is never written to storage or logs. Replay never mints a new
token: hooks that already have a ``HOOK_CREATED`` event re-suspend without
calling ``on_created`` again.

Hooks created by releases before this hardening have tokens of the form
``<run_id>:<hook_id>``, with no secret. ``resume_hook()`` accepts those only
when ``allow_legacy_hook_tokens`` is enabled (see :mod:`pyworkflow.config`),
and only for hooks that were created without a secret.
"""

import hashlib
import hmac
import re
import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from loguru import logger

from pyworkflow.core.exceptions import (
    HookAlreadyReceivedError,
    HookExpiredError,
    HookNotFoundError,
    InvalidTokenError,
)
from pyworkflow.engine.events import Event, EventType
from pyworkflow.storage.base import StorageBackend
from pyworkflow.storage.ids import is_valid_storage_id

# Token format separator
HOOK_TOKEN_SEPARATOR = ":"

# Prefix of the secret part of a hook token. It makes the secret part
# unambiguous (hook names may contain ":") and easy for secret scanners to spot.
HOOK_TOKEN_SECRET_PREFIX = "pwhk_"

# Prefix of the stored token digest, so the hash algorithm can change later.
HOOK_TOKEN_DIGEST_PREFIX = "sha256:"

# Bytes of randomness in a hook token secret (32 bytes = 256 bits).
_HOOK_TOKEN_SECRET_BYTES = 32

_SECRET_RE = re.compile(rf"^{re.escape(HOOK_TOKEN_SECRET_PREFIX)}[A-Za-z0-9_-]{{32,}}$")


def split_hook_token(token: str) -> tuple[str, str, str | None]:
    """
    Split a hook token into run_id, hook_id and secret.

    Args:
        token: A hook token, either ``run_id:hook_id:pwhk_<secret>`` or the
            legacy ``run_id:hook_id`` form.

    Returns:
        Tuple of (run_id, hook_id, secret). ``secret`` is None for legacy
        tokens and hook references.

    Raises:
        InvalidTokenError: If the token format is invalid, including a run_id
            part that is not a valid run ID (see
            :func:`pyworkflow.storage.ids.validate_storage_id`). The run_id is
            checked here, before any storage lookup uses it.
    """
    if not isinstance(token, str):
        raise InvalidTokenError("Invalid token format")
    parts = token.split(HOOK_TOKEN_SEPARATOR, 1)
    if len(parts) != 2 or not parts[0] or not parts[1]:
        raise InvalidTokenError("Invalid token format")
    run_id, rest = parts
    if not is_valid_storage_id(run_id):
        raise InvalidTokenError("Invalid token format")

    secret: str | None = None
    hook_id = rest
    head, sep, tail = rest.rpartition(HOOK_TOKEN_SEPARATOR)
    if sep and _SECRET_RE.match(tail):
        if not head:
            raise InvalidTokenError("Invalid token format")
        hook_id, secret = head, tail
    return run_id, hook_id, secret


def parse_hook_token(token: str) -> tuple[str, str]:
    """
    Parse a hook token (or legacy token / hook reference) into run_id and hook_id.

    The secret part, if any, is dropped. The result identifies the hook; it
    does not authenticate anything.

    Args:
        token: Hook token in format "run_id:hook_id[:secret]"

    Returns:
        Tuple of (run_id, hook_id)

    Raises:
        InvalidTokenError: If token format is invalid
    """
    run_id, hook_id, _secret = split_hook_token(token)
    return run_id, hook_id


def create_hook_token(run_id: str, hook_id: str) -> str:
    """
    Build the hook reference ``run_id:hook_id``.

    This is the token format used before hook tokens carried a secret. It
    identifies a hook but does not authenticate: ``resume_hook()`` accepts it
    only for hooks created before the hardening, and only when
    ``allow_legacy_hook_tokens`` is enabled. Use :func:`issue_hook_token` to
    mint a token for a new hook.

    Args:
        run_id: The workflow run ID
        hook_id: The hook ID

    Returns:
        Hook reference in format "run_id:hook_id"
    """
    return f"{run_id}{HOOK_TOKEN_SEPARATOR}{hook_id}"


def hash_hook_token(token: str) -> str:
    """
    Return the digest stored for a hook token (``sha256:<hex>``).

    The digest covers the whole token, so it binds the secret to the run_id
    and hook_id it was issued for.
    """
    return HOOK_TOKEN_DIGEST_PREFIX + hashlib.sha256(token.encode("utf-8")).hexdigest()


def issue_hook_token(run_id: str, hook_id: str) -> tuple[str, str]:
    """
    Mint a new token for a hook.

    Call this once, when the hook is created. Persist only the returned
    digest; hand the token to the workflow (``on_created``) and nowhere else.

    Args:
        run_id: The workflow run ID
        hook_id: The hook ID

    Returns:
        Tuple of (token, token_hash)
    """
    secret = HOOK_TOKEN_SECRET_PREFIX + secrets.token_urlsafe(_HOOK_TOKEN_SECRET_BYTES)
    token = f"{run_id}{HOOK_TOKEN_SEPARATOR}{hook_id}{HOOK_TOKEN_SEPARATOR}{secret}"
    return token, hash_hook_token(token)


def _safe_part(value: str) -> str:
    """Drop anything from a secret marker on, so unverified input never echoes a secret."""
    index = value.find(HOOK_TOKEN_SECRET_PREFIX)
    return value if index < 0 else value[:index] + HOOK_TOKEN_SECRET_PREFIX + "***"


def _redact(run_id: str, hook_id: str, secret: str | None = None) -> str:
    """Hook reference safe for messages and logs (never includes a secret)."""
    ref = create_hook_token(_safe_part(run_id), _safe_part(hook_id))
    return f"{ref}{HOOK_TOKEN_SEPARATOR}{HOOK_TOKEN_SECRET_PREFIX}***" if secret else ref


def _legacy_tokens_allowed() -> bool:
    from pyworkflow.config import get_config

    return getattr(get_config(), "allow_legacy_hook_tokens", False) is True


def _hook_created_events(events: list[Event], hook_id: str) -> list[Event]:
    return [
        e for e in events if e.type == EventType.HOOK_CREATED and e.data.get("hook_id") == hook_id
    ]


async def _authenticate_hook_token(
    token: str, storage: StorageBackend
) -> tuple[str, str, list[Event]]:
    """
    Check that ``token`` is a valid token for an existing hook.

    Returns:
        Tuple of (run_id, hook_id, events of the run)

    Raises:
        InvalidTokenError: If the token is malformed
        HookNotFoundError: If no hook accepts this token. Unknown hooks, wrong
            secrets and rejected legacy tokens all raise this error, so callers
            cannot tell them apart. Neither the error nor the log carries the
            presented token's secret part.
    """
    run_id, hook_id, secret = split_hook_token(token)
    redacted = _redact(run_id, hook_id, secret)
    log_ctx = {"run_id": _safe_part(run_id), "hook_id": _safe_part(hook_id)}

    events = await storage.get_events(run_id)
    created = _hook_created_events(events, hook_id)

    if secret is not None and created:
        presented = hash_hook_token(token)
        # Racing executions may each have recorded HOOK_CREATED with their own
        # token; any of them is valid. Compare against every digest.
        matched = False
        for event in created:
            stored = event.data.get("token_hash")
            if isinstance(stored, str) and hmac.compare_digest(presented, stored):
                matched = True
        if matched:
            return run_id, hook_id, events
        logger.warning(f"Hook token rejected for {redacted}: secret does not match", **log_ctx)
        raise HookNotFoundError(redacted)

    if secret is not None:
        # No hook by that id. A hook created before tokens carried a secret may
        # have a name that merely ends in something secret-shaped; treat the
        # whole token as a legacy reference for that case only.
        legacy_hook_id = f"{hook_id}{HOOK_TOKEN_SEPARATOR}{secret}"
        created = _hook_created_events(events, legacy_hook_id)
        if not created:
            logger.warning(f"Hook not found: {redacted}", **log_ctx)
            raise HookNotFoundError(redacted)
        hook_id = legacy_hook_id

    if not created:
        logger.warning(f"Hook not found: {redacted}", **log_ctx)
        raise HookNotFoundError(redacted)

    # Token without a secret: only hooks created before the hardening can
    # accept it, and only when the operator has opted in. If any creation
    # record of this hook carries a digest, the hook always needs its secret.
    if any(e.data.get("token_hash") for e in created):
        logger.warning(
            f"Hook token rejected for {redacted}: the hook requires a token with a secret",
            **log_ctx,
        )
        raise HookNotFoundError(redacted)

    if not _legacy_tokens_allowed():
        logger.warning(
            f"Legacy hook token rejected for {redacted}. The hook was created before hook tokens "
            "carried a secret. To resume such hooks during an upgrade, set "
            "allow_legacy_hook_tokens=True (PYWORKFLOW_ALLOW_LEGACY_HOOK_TOKENS=true), "
            "or resume it with resume_hook_by_id() or `pyworkflow hooks resume`.",
            **log_ctx,
        )
        raise HookNotFoundError(redacted)

    logger.warning(
        f"Accepted legacy hook token for {redacted} (allow_legacy_hook_tokens is enabled)",
        **log_ctx,
    )
    return run_id, hook_id, events


def _exception_mentions(exc: BaseException, needle: str) -> bool:
    """True if ``needle`` appears in the exception, its notes or its cause chain."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        try:
            texts = [str(current), repr(current), *getattr(current, "__notes__", [])]
        except Exception:
            return True  # cannot inspect it: assume the worst
        if any(needle in text for text in texts):
            return True
        current = current.__cause__ or current.__context__
    return False


async def invoke_on_created(
    callback: Callable[[str], Awaitable[None]], token: str, hook_id: str
) -> None:
    """
    Hand a freshly minted token to the workflow's ``on_created`` callback.

    If the callback fails with an error whose message (or cause) contains the
    token, for example an HTTP error that quotes the webhook URL, the error is
    replaced by one that names the hook but withholds the message. Otherwise
    the token would end up in logs and in the persisted run error. Errors that
    do not mention the token propagate unchanged.
    """
    try:
        await callback(token)
    except Exception as exc:
        _run_id, _hook_id, secret = split_hook_token(token)
        if not secret or not _exception_mentions(exc, secret):
            raise
        from pyworkflow.core.exceptions import FatalError, RetryableError

        message = (
            f"on_created callback for hook {_safe_part(hook_id)} raised "
            f"{type(exc).__name__}; its message was withheld because it contains "
            "the hook token"
        )
        sanitized: Exception
        if isinstance(exc, RetryableError):
            sanitized = RetryableError(message, retry_after=exc.retry_after)
        elif isinstance(exc, FatalError):
            sanitized = FatalError(message)
        else:
            sanitized = RuntimeError(message)
        raise sanitized from None


@dataclass
class ResumeResult:
    """Result of a resume_hook operation."""

    run_id: str
    hook_id: str
    status: str  # "resumed", "already_received", "expired", "not_found"

    def __repr__(self) -> str:
        return f"ResumeResult(run_id={self.run_id!r}, hook_id={self.hook_id!r}, status={self.status!r})"


def _resolve_storage(storage: StorageBackend | None) -> StorageBackend:
    if storage is None:
        from pyworkflow import get_storage

        storage = get_storage()

    if storage is None:
        raise RuntimeError(
            "No storage backend configured. "
            "Either pass storage parameter or call pyworkflow.configure(storage=...)"
        )
    return storage


async def resume_hook(
    token: str,
    payload: Any,
    *,
    storage: StorageBackend | None = None,
) -> ResumeResult:
    """
    Resume a suspended workflow with a payload.

    This function is called by external systems (webhooks, APIs, etc.)
    to deliver data to a waiting workflow.

    The token must be the one the workflow received from ``on_created`` when
    the hook was created. It is checked against the stored digest in constant
    time; a token rebuilt from the run_id and hook name is rejected.

    Idempotency is checked via events:
    - HOOK_CREATED event must exist for the hook_id
    - HOOK_RECEIVED event must not exist (would mean already resumed)

    Args:
        token: The hook token passed to the hook's ``on_created`` callback
        payload: Data to send to the workflow
        storage: Storage backend. If None, uses the configured default.

    Returns:
        ResumeResult with run_id, hook_id, and status

    Raises:
        InvalidTokenError: If the token format is invalid
        HookNotFoundError: If no hook accepts the token (unknown hook, wrong
            secret, or a legacy token that is not allowed)
        HookExpiredError: If the hook has expired
        HookAlreadyReceivedError: If the hook was already resumed

    Examples:
        # In a FastAPI endpoint
        @app.post("/webhook/{token}")
        async def handle_webhook(token: str, payload: dict):
            result = await resume_hook(token, payload)
            return {"run_id": result.run_id, "status": result.status}

        # With explicit storage
        result = await resume_hook(token=token, payload={"approved": True}, storage=my_storage)
    """
    storage = _resolve_storage(storage)
    run_id, hook_id, events = await _authenticate_hook_token(token, storage)
    return await _deliver_hook_payload(run_id, hook_id, payload, storage, events)


async def resume_hook_by_id(
    run_id: str,
    hook_id: str,
    payload: Any,
    *,
    storage: StorageBackend | None = None,
) -> ResumeResult:
    """
    Resume a hook identified by run_id and hook_id, without its token.

    This skips the token check. Use it only where the caller has already
    decided that the request may resume this run's hook, for example:

    - an application that looked the run up from its own authenticated
      state (a user's session, a tenant-scoped record) and resumes a hook of
      that run;
    - operator tooling that already holds storage credentials (the CLI);
    - pyworkflow's own internal dispatch.

    The run_id must come from trusted server-side state, never from the
    request. For webhooks and links handed to third parties, use
    :func:`resume_hook` with the hook's token.

    Args:
        run_id: The workflow run ID, from trusted server-side state
        hook_id: The hook ID within that run
        payload: Data to send to the workflow
        storage: Storage backend. If None, uses the configured default.

    Returns:
        ResumeResult with run_id, hook_id, and status

    Raises:
        HookNotFoundError: If the run has no such hook
        HookExpiredError: If the hook has expired
        HookAlreadyReceivedError: If the hook was already resumed
    """
    storage = _resolve_storage(storage)
    events = await storage.get_events(run_id)
    return await _deliver_hook_payload(run_id, hook_id, payload, storage, events)


async def _deliver_hook_payload(
    run_id: str,
    hook_id: str,
    payload: Any,
    storage: StorageBackend,
    events: list[Event],
) -> ResumeResult:
    """Record HOOK_RECEIVED for an already-authorized hook and schedule resumption."""
    # Find HOOK_CREATED event for this hook_id
    hook_created_event = None
    hook_received_event = None

    for event in events:
        if event.type == EventType.HOOK_CREATED:
            if event.data.get("hook_id") == hook_id:
                hook_created_event = event
        elif event.type == EventType.HOOK_RECEIVED and event.data.get("hook_id") == hook_id:
            hook_received_event = event

    # Check if hook was created
    if hook_created_event is None:
        ref = _redact(run_id, hook_id)
        logger.warning(
            f"Hook not found: {ref}", run_id=_safe_part(run_id), hook_id=_safe_part(hook_id)
        )
        raise HookNotFoundError(ref)

    # Check if already received (idempotency check)
    if hook_received_event is not None:
        logger.warning(f"Hook already received: {hook_id}")
        raise HookAlreadyReceivedError(hook_id)

    # Check expiration
    expires_at_str = hook_created_event.data.get("expires_at")
    if expires_at_str:
        expires_at = datetime.fromisoformat(expires_at_str)
        if datetime.now(UTC) > expires_at:
            logger.warning(f"Hook expired: {hook_id}")
            raise HookExpiredError(hook_id)

    logger.info(
        f"Resuming hook: {hook_id}",
        run_id=run_id,
        hook_id=hook_id,
    )

    # Record HOOK_RECEIVED event (this is the idempotency marker and payload store)
    from pyworkflow.engine.events import create_hook_received_event
    from pyworkflow.serialization.encoder import serialize
    from pyworkflow.storage.schemas import HookStatus

    serialized_payload = serialize(payload)

    event = create_hook_received_event(
        run_id=run_id,
        hook_id=hook_id,
        payload=serialized_payload,
    )
    await storage.record_event(event)

    # Update hook status in storage
    await storage.update_hook_status(
        hook_id=hook_id,
        status=HookStatus.RECEIVED,
        payload=serialized_payload,
        run_id=run_id,
    )

    # Schedule workflow resumption via configured runtime
    from pyworkflow.config import get_config
    from pyworkflow.runtime import get_runtime

    config = get_config()
    runtime = get_runtime(config.default_runtime)

    try:
        await runtime.schedule_resume(run_id, storage, triggered_by_hook_id=hook_id)
    except Exception as e:
        logger.warning(
            f"Failed to schedule workflow resumption: {e}",
            run_id=run_id,
            hook_id=hook_id,
        )

    return ResumeResult(
        run_id=run_id,
        hook_id=hook_id,
        status="resumed",
    )
