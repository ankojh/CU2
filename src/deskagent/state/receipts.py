"""Recovery-safe action receipts, usage journal and sanitized exports.

A receipt starts as ``PREPARED`` inside a committed transaction. Before any
external dispatch the caller must persist ``ISSUING``; only then may it call
the driver. After the external call it records ``ACK`` or ``UNCERTAIN`` and
only with independent read-back evidence advances to ``VERIFIED`` or
``FAILED``. ``ISSUING``, ``ACK`` and ``UNCERTAIN`` remain unresolved until
read-back or manual reconciliation; transport failure is never treated as
proof of absence. ``PREPARED`` actions may be abandoned on restart with
:meth:`Journal.recover`; nothing is ever replayed automatically.

Only opaque local references and a keyed HMAC-SHA256 digest of the canonical
intent are stored. Raw bindings/arguments are never persisted or logged. The
digest key lives in an injected keychain backend (OS credential storage by
default). When the key is unavailable, ``request_digest`` is left null so
cross-run comparison is disabled, while same-run unresolved conflicts still
fail closed by target reference.
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import os
import re
import shutil
import sqlite3
import subprocess
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from ..contracts.actions import Intent
from ..contracts.errors import ErrorCode
from ..contracts.types import (
    Scope,
    format_rfc3339_utc,
    is_resource_ref,
    parse_rfc3339_utc,
)
from .budget import (
    BudgetCaps,
    BudgetTracker,
    Reservation,
    UpperBound,
    Usage,
    UsageConflictError,
    UsageRecord,
    UsageValidationError,
    explicit_usage_bound,
    normalize_usage,
)
from .db import (
    Database,
    JournalError,
    ReceiptNotFoundError,
    ReceiptStateError,
    StateConflictError,
    StateDirectory,
    StorageError,
    UnresolvedReviewRequired,
    prepare_state_directory,
)
from .metrics import (
    EventValidationError,
    apply_privacy_defaults,
    canonical_event_json,
    sanitize_event_fields,
)

__all__ = [
    "JOURNAL_DIGEST_KEY_NAME",
    "TERMINAL_STATES",
    "UNRESOLVED_STATES",
    "ActionState",
    "ConflictingUnresolvedWrite",
    "FakeKeychain",
    "IndependentReadBackRequired",
    "InvalidEvidenceError",
    "Journal",
    "JournalEvent",
    "Keychain",
    "KeychainBackend",
    "KeychainError",
    "LinuxSecretToolKeychainBackend",
    "MacOSKeychainBackend",
    "MacOSSecurityAPI",
    "PurgeReport",
    "Receipt",
    "RecoveryReport",
    "SystemKeychain",
    "UnsupportedIdempotencyKey",
    "intent_canonical_bytes",
    "request_digest_for",
    "scope_hash_for",
    "scope_id_of",
]

JOURNAL_DIGEST_KEY_NAME = "deskagent.journal.request_digest_key.v1"
RECEIPT_RETENTION_DAYS = 30
EVENT_RETENTION_DAYS = 7


class IndependentReadBackRequired(JournalError):
    """A terminal transition needs independent read-back evidence."""

    code = ErrorCode.UNCERTAIN


class ManualReconciliationRequired(JournalError):
    """An uncertain write needs manual reconciliation before resolution."""

    code = ErrorCode.UNCERTAIN


class ConflictingUnresolvedWrite(JournalError):
    """A new action conflicts with an unresolved write in the same run."""

    code = ErrorCode.UNCERTAIN


class InvalidEvidenceError(JournalError):
    """Advance evidence was not in the strict sanitized allowlist."""

    code = ErrorCode.INVALID


class UnsupportedIdempotencyKey(JournalError):
    """A stable idempotency key was supplied without documented deduplication."""

    code = ErrorCode.REFUSAL


class KeychainError(JournalError):
    """Credential storage could not read or write the digest key."""

    code = ErrorCode.UNAVAILABLE


class ActionState(StrEnum):
    """Receipt states. Unresolved states require read-back or reconciliation."""

    PREPARED = "PREPARED"
    ISSUING = "ISSUING"
    ACK = "ACK"
    UNCERTAIN = "UNCERTAIN"
    VERIFIED = "VERIFIED"
    FAILED = "FAILED"
    BLOCKED = "BLOCKED"


UNRESOLVED_STATES: frozenset[ActionState] = frozenset(
    {ActionState.ISSUING, ActionState.ACK, ActionState.UNCERTAIN, ActionState.BLOCKED}
)
TERMINAL_STATES: frozenset[ActionState] = frozenset({ActionState.VERIFIED, ActionState.FAILED})
ALLOWED_TRANSITIONS: dict[ActionState, frozenset[ActionState]] = {
    ActionState.PREPARED: frozenset({ActionState.ISSUING, ActionState.FAILED}),
    ActionState.ISSUING: frozenset(
        {
            ActionState.ACK,
            ActionState.UNCERTAIN,
            ActionState.BLOCKED,
            ActionState.VERIFIED,
            ActionState.FAILED,
        }
    ),
    ActionState.ACK: frozenset({ActionState.VERIFIED, ActionState.FAILED, ActionState.BLOCKED}),
    ActionState.UNCERTAIN: frozenset(
        {ActionState.VERIFIED, ActionState.FAILED, ActionState.BLOCKED}
    ),
    ActionState.BLOCKED: frozenset({ActionState.VERIFIED, ActionState.FAILED}),
    ActionState.VERIFIED: frozenset(),
    ActionState.FAILED: frozenset(),
}

_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_SECRET_PREFIXES = (
    "sk-",
    "sk_",
    "pk-",
    "ghp_",
    "gho_",
    "ghs_",
    "github_pat_",
    "akia",
    "asia",
    "xoxb-",
    "xoxp-",
    "xoxa-",
    "bearer",
    "basic",
    "-----begin",
)


def _looks_secret(value: str) -> bool:
    lowered = value.strip().lower()
    if any(lowered.startswith(prefix) for prefix in _SECRET_PREFIXES):
        return True
    markers = (
        "password=",
        "secret=",
        "token=",
        "canary",
        "secret",
        "password",
        "passwd",
        "api_key",
        "apikey",
        "authorization",
    )
    return any(marker in lowered for marker in markers)


def _safe_identifier(value: object, *, label: str) -> str:
    if not isinstance(value, str):
        raise JournalError(f"{label} must be an opaque identifier")
    if (
        len(value) > 128
        or "\x00" in value
        or ".." in value
        or "://" in value
        or _SAFE_ID_RE.fullmatch(value) is None
        or _looks_secret(value)
    ):
        raise JournalError(f"{label} must be a safe opaque local identifier")
    return value


def _safe_ref(value: object, *, label: str) -> str:
    if not isinstance(value, str) or not is_resource_ref(value) or _looks_secret(value):
        raise InvalidEvidenceError(f"{label} must be an opaque local reference")
    return value


def scope_hash_for(scope: str | Scope) -> str:
    """Return a stable hash of an opaque scope identifier for runs.scope_hash."""
    scope_id = scope_id_of(scope)
    return hashlib.sha256(b"deskagent.scope.v1\x00" + scope_id.encode("utf-8")).hexdigest()


def scope_id_of(scope: str | Scope) -> str:
    if isinstance(scope, Scope):
        return scope.id
    return _safe_identifier(scope, label="scope")


_REQUEST_MATERIAL_FIELDS = (
    "scope_id",
    "lane",
    "op",
    "target",
    "bindings",
    "revision",
    "before",
    "after",
    "effect",
)


def intent_canonical_bytes(intent: Intent) -> bytes:
    """Canonical request material bytes used only as HMAC input.

    Local identity and scheduling fields (``action_id``, ``run_id``, ``epoch``,
    ``deadline_ns``) are intentionally excluded so equivalent requests from
    different runs produce comparable digests when the key is available.
    Raw bindings are included in this HMAC input but never persisted.
    """
    if not isinstance(intent, Intent):
        raise JournalError("begin() requires a validated Intent")
    data = intent.model_dump(mode="json")
    material = {name: data[name] for name in _REQUEST_MATERIAL_FIELDS}
    return json.dumps(
        material, allow_nan=False, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")


def request_digest_for(intent: Intent, key: bytes | None) -> str | None:
    """Return a keyed digest of the request, or None when no key is available."""
    if key is None:
        return None
    return hmac.new(
        key, b"deskagent.intent.v1\x00" + intent_canonical_bytes(intent), hashlib.sha256
    ).hexdigest()


@runtime_checkable
class Keychain(Protocol):
    """Minimal credential-store interface for the journal digest key."""

    def get(self, name: str) -> bytes | None: ...

    def set(self, name: str, value: bytes) -> None: ...


class FakeKeychain:
    """Isolated in-memory keychain backend for tests (no OS credentials)."""

    def __init__(
        self,
        values: Mapping[str, bytes] | None = None,
        *,
        readonly: bool = False,
        fail_get: bool = False,
        fail_set: bool = False,
    ) -> None:
        self._values: dict[str, bytes] = {
            str(key): bytes(value) for key, value in (values or {}).items()
        }
        self.readonly = readonly
        self.fail_get = fail_get
        self.fail_set = fail_set

    def get(self, name: str) -> bytes | None:
        if self.fail_get:
            raise KeychainError("keychain read failed")
        return self._values.get(name)

    def set(self, name: str, value: bytes) -> None:
        if self.readonly or self.fail_set:
            raise KeychainError("keychain write unavailable")
        if not isinstance(value, (bytes, bytearray)) or not value:
            raise KeychainError("refusing to store an empty key")
        self._values[name] = bytes(value)

    def snapshot(self) -> dict[str, bytes]:
        return dict(self._values)


class KeychainBackend(Protocol):
    """In-process credential backend used by :class:`SystemKeychain`."""

    def get(self, name: str) -> bytes | None: ...

    def set(self, name: str, value: bytes) -> None: ...


class MacOSSecurityAPI(Protocol):
    """Low-level SecItem adapter (injectable for offline regression tests)."""

    def copy_generic_password(self, service: str, account: str) -> tuple[int, bytes | None]: ...

    def add_generic_password(self, service: str, account: str, value: bytes) -> int: ...


_ERR_SEC_SUCCESS = 0
_ERR_SEC_DUPLICATE_ITEM = -25299
_ERR_SEC_ITEM_NOT_FOUND = -25300


class _MacOSSecurityFrameworkAPI:
    """Lazy in-process macOS Security.framework SecItem adapter via ctypes.

    Reads use ``SecItemCopyMatching`` and writes use create-only ``SecItemAdd``;
    no secret ever appears in a child-process argv/environment or log line.
    Any status other than success/item-not-found is surfaced as
    :class:`KeychainError` so callers never overwrite key material on transient
    errors or a locked keychain.
    """

    def __init__(self) -> None:
        if os.uname().sysname != "Darwin":  # pragma: no cover - non-macOS guard
            raise KeychainError("macOS Security.framework is unavailable")
        try:
            import ctypes

            cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
            sec = ctypes.CDLL("/System/Library/Frameworks/Security.framework/Security")
        except OSError as exc:  # pragma: no cover - non-macOS guard
            raise KeychainError("macOS Security.framework is unavailable") from exc
        self._ct = ctypes
        self._cf = cf
        self._sec = sec
        try:
            cf.CFStringCreateWithCString.argtypes = [
                ctypes.c_void_p,
                ctypes.c_char_p,
                ctypes.c_uint32,
            ]
            cf.CFStringCreateWithCString.restype = ctypes.c_void_p
            cf.CFDataCreate.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_long]
            cf.CFDataCreate.restype = ctypes.c_void_p
            cf.CFDataGetLength.argtypes = [ctypes.c_void_p]
            cf.CFDataGetLength.restype = ctypes.c_long
            cf.CFDataGetBytePtr.argtypes = [ctypes.c_void_p]
            cf.CFDataGetBytePtr.restype = ctypes.c_void_p
            cf.CFRelease.argtypes = [ctypes.c_void_p]
            cf.CFRelease.restype = None
            cf.CFDictionaryCreate.argtypes = [
                ctypes.c_void_p,
                ctypes.POINTER(ctypes.c_void_p),
                ctypes.POINTER(ctypes.c_void_p),
                ctypes.c_long,
                ctypes.c_void_p,
                ctypes.c_void_p,
            ]
            cf.CFDictionaryCreate.restype = ctypes.c_void_p
            sec.SecItemCopyMatching.argtypes = [
                ctypes.c_void_p,
                ctypes.POINTER(ctypes.c_void_p),
            ]
            sec.SecItemCopyMatching.restype = ctypes.c_int32
            sec.SecItemAdd.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
            sec.SecItemAdd.restype = ctypes.c_int32
            self._k_sec_class = self._sec_symbol("kSecClass")
            self._k_sec_class_generic_password = self._sec_symbol("kSecClassGenericPassword")
            self._k_sec_attr_service = self._sec_symbol("kSecAttrService")
            self._k_sec_attr_account = self._sec_symbol("kSecAttrAccount")
            self._k_sec_return_data = self._sec_symbol("kSecReturnData")
            self._k_sec_match_limit = self._sec_symbol("kSecMatchLimit")
            self._k_sec_match_limit_one = self._sec_symbol("kSecMatchLimitOne")
            self._k_sec_value_data = self._sec_symbol("kSecValueData")
            self._k_cf_boolean_true = self._cf_symbol("kCFBooleanTrue")
            self._key_callbacks = self._symbol_address(cf, "kCFTypeDictionaryKeyCallBacks")
            self._value_callbacks = self._symbol_address(cf, "kCFTypeDictionaryValueCallBacks")
        except (OSError, ValueError, AttributeError) as exc:  # pragma: no cover - macOS guard
            raise KeychainError("macOS Security.framework constants are unavailable") from exc

    def _sec_symbol(self, name: str) -> int:
        value = self._ct.c_void_p.in_dll(self._sec, name).value
        if not value:
            raise KeychainError("macOS Security.framework constant is unavailable")
        return int(value)

    def _cf_symbol(self, name: str) -> int:
        value = self._ct.c_void_p.in_dll(self._cf, name).value
        if not value:
            raise KeychainError("CoreFoundation constant is unavailable")
        return int(value)

    def _symbol_address(self, lib: Any, name: str) -> int:
        marker = self._ct.c_byte.in_dll(lib, name)
        address = self._ct.cast(self._ct.pointer(marker), self._ct.c_void_p).value
        if not address:
            raise KeychainError("CoreFoundation callback symbol is unavailable")
        return int(address)

    def _cf_string(self, text: str) -> int:
        value = self._cf.CFStringCreateWithCString(None, text.encode("utf-8"), 0x08000100)
        if not value:
            raise KeychainError("unable to allocate keychain query string")
        return int(value)

    def _cf_data(self, data: bytes) -> int:
        buffer = self._ct.create_string_buffer(data, len(data))
        value = self._cf.CFDataCreate(None, buffer, len(data))
        if not value:
            raise KeychainError("unable to allocate keychain data")
        return int(value)

    def _release(self, ref: int | None) -> None:
        if ref:
            self._cf.CFRelease(self._ct.c_void_p(ref))

    def _dictionary(self, pairs: Sequence[tuple[int, int]]) -> int:
        keys = (self._ct.c_void_p * len(pairs))(*[pair[0] for pair in pairs])
        values = (self._ct.c_void_p * len(pairs))(*[pair[1] for pair in pairs])
        dictionary = self._cf.CFDictionaryCreate(
            None,
            keys,
            values,
            len(pairs),
            self._ct.c_void_p(self._key_callbacks),
            self._ct.c_void_p(self._value_callbacks),
        )
        if not dictionary:
            raise KeychainError("unable to allocate keychain query")
        return int(dictionary)

    def copy_generic_password(self, service: str, account: str) -> tuple[int, bytes | None]:
        service_ref = self._cf_string(service)
        account_ref = self._cf_string(account)
        query = 0
        result = self._ct.c_void_p()
        try:
            query = self._dictionary(
                [
                    (self._k_sec_class, self._k_sec_class_generic_password),
                    (self._k_sec_attr_service, service_ref),
                    (self._k_sec_attr_account, account_ref),
                    (self._k_sec_return_data, self._k_cf_boolean_true),
                    (self._k_sec_match_limit, self._k_sec_match_limit_one),
                ]
            )
            status = int(self._sec.SecItemCopyMatching(query, self._ct.byref(result)))
            if status != _ERR_SEC_SUCCESS or not result.value:
                return status, None
            length = int(self._cf.CFDataGetLength(result))
            pointer = self._cf.CFDataGetBytePtr(result)
            if length <= 0 or not pointer:
                raise KeychainError("macOS keychain returned empty or invalid key data")
            secret = self._ct.string_at(pointer, length)
            return _ERR_SEC_SUCCESS, secret
        finally:
            self._release(result.value)
            self._release(query)
            self._release(service_ref)
            self._release(account_ref)

    def add_generic_password(self, service: str, account: str, value: bytes) -> int:
        service_ref = self._cf_string(service)
        account_ref = self._cf_string(account)
        data_ref = self._cf_data(value)
        attributes = 0
        try:
            attributes = self._dictionary(
                [
                    (self._k_sec_class, self._k_sec_class_generic_password),
                    (self._k_sec_attr_service, service_ref),
                    (self._k_sec_attr_account, account_ref),
                    (self._k_sec_value_data, data_ref),
                ]
            )
            return int(self._sec.SecItemAdd(attributes, None))
        finally:
            self._release(attributes)
            self._release(data_ref)
            self._release(service_ref)
            self._release(account_ref)


class MacOSKeychainBackend:
    """Create-only macOS generic-password backend using ``SecItem`` APIs."""

    def __init__(self, api: MacOSSecurityAPI | None = None, *, account: str = "deskagent") -> None:
        self._api = api
        self.account = account

    def _api_instance(self) -> MacOSSecurityAPI:
        if self._api is None:
            self._api = _MacOSSecurityFrameworkAPI()
        return self._api

    def get(self, name: str) -> bytes | None:
        status, data = self._api_instance().copy_generic_password(name, self.account)
        if status == _ERR_SEC_SUCCESS:
            if not data:
                raise KeychainError("macOS keychain returned an empty key")
            return bytes(data)
        if status == _ERR_SEC_ITEM_NOT_FOUND:
            return None
        raise KeychainError(
            f"macOS keychain read failed (OSStatus {status}); refusing to overwrite existing key"
        )

    def set(self, name: str, value: bytes) -> None:
        if not isinstance(value, (bytes, bytearray)) or not value:
            raise KeychainError("refusing to store an empty key")
        status = self._api_instance().add_generic_password(name, self.account, bytes(value))
        if status == _ERR_SEC_SUCCESS:
            return
        if status == _ERR_SEC_DUPLICATE_ITEM:
            raise KeychainError("macOS keychain item already exists; refusing to overwrite")
        raise KeychainError(f"macOS keychain write failed (OSStatus {status})")


class LinuxSecretToolKeychainBackend:
    """Linux libsecret ``secret-tool`` backend with stdin-only key material."""

    def __init__(self, *, timeout_s: float = 5.0, executable: str | None = None) -> None:
        self.timeout_s = timeout_s
        self._executable = executable

    def _tool(self) -> str:
        executable = self._executable or shutil.which("secret-tool")
        if not executable:
            raise KeychainError("secret-tool is unavailable")
        return executable

    def get(self, name: str) -> bytes | None:
        tool = self._tool()
        try:
            result = subprocess.run(
                [tool, "lookup", "service", "deskagent", "key", name],
                capture_output=True,
                text=True,
                check=False,
                timeout=self.timeout_s,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise KeychainError("secret-tool lookup failed") from exc
        if result.returncode == 1 and not result.stderr.strip():
            return None
        if result.returncode != 0:
            raise KeychainError(f"secret-tool lookup failed (exit {result.returncode})")
        encoded = result.stdout.strip()
        if not encoded:
            raise KeychainError("secret-tool returned empty key data")
        try:
            import base64

            value = base64.b64decode(encoded.encode("ascii"), validate=True)
        except (ValueError, UnicodeError) as exc:
            raise KeychainError("secret-tool returned invalid key data") from exc
        if not value:
            raise KeychainError("secret-tool returned empty key data")
        return value

    def set(self, name: str, value: bytes) -> None:
        if not isinstance(value, (bytes, bytearray)) or not value:
            raise KeychainError("refusing to store an empty key")
        import base64

        tool = self._tool()
        encoded = base64.b64encode(bytes(value)).decode("ascii")
        try:
            result = subprocess.run(
                [
                    tool,
                    "store",
                    "--label=deskagent journal digest key",
                    "service",
                    "deskagent",
                    "key",
                    name,
                ],
                input=encoded,
                capture_output=True,
                text=True,
                check=False,
                timeout=self.timeout_s,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise KeychainError("secret-tool store failed") from exc
        if result.returncode != 0:
            raise KeychainError(f"secret-tool store failed (exit {result.returncode})")


class SystemKeychain:
    """Lazy OS credential-store adapter with an injectable backend for tests.

    macOS uses in-process Security.framework ``SecItemCopyMatching``/create-only
    ``SecItemAdd``; Linux uses ``secret-tool`` with key material only on stdin.
    No secret is passed in argv, environment variables or logs, and no plaintext
    fallback exists. Read errors/locks fail closed and never overwrite a key;
    tests inject :class:`FakeKeychain` or a fake :class:`KeychainBackend`.
    """

    def __init__(
        self,
        *,
        timeout_s: float = 5.0,
        backend: KeychainBackend | None = None,
        platform_system: str | None = None,
    ) -> None:
        self.timeout_s = timeout_s
        self._backend = backend
        self.platform_system = platform_system

    def _resolved_backend(self) -> KeychainBackend:
        if self._backend is not None:
            return self._backend
        system = self.platform_system if self.platform_system is not None else os.uname().sysname
        if system == "Darwin":
            self._backend = MacOSKeychainBackend()
        elif os.name == "posix":
            self._backend = LinuxSecretToolKeychainBackend(timeout_s=self.timeout_s)
        else:  # pragma: no cover - non-POSIX fallback
            raise KeychainError("OS credential storage is unavailable")
        return self._backend

    def get(self, name: str) -> bytes | None:
        return self._resolved_backend().get(name)

    def set(self, name: str, value: bytes) -> None:
        self._resolved_backend().set(name, value)


def _load_digest_key(keychain: Keychain | None) -> tuple[bytes | None, str]:
    """Load or create the digest key, degrading to unavailable on failure."""
    store: Keychain = keychain if keychain is not None else SystemKeychain()
    try:
        existing = store.get(JOURNAL_DIGEST_KEY_NAME)
    except (KeychainError, OSError, subprocess.SubprocessError):
        return None, "unavailable"
    if existing is not None:
        if isinstance(existing, (bytes, bytearray)) and len(existing) >= 8:
            return bytes(existing), "keychain"
        return None, "unavailable"
    fresh = os.urandom(32)
    try:
        store.set(JOURNAL_DIGEST_KEY_NAME, fresh)
    except (KeychainError, OSError, subprocess.SubprocessError):
        return None, "unavailable"
    return fresh, "keychain"


@dataclass(frozen=True)
class Receipt:
    """Persisted action receipt with opaque references only."""

    id: str
    run_id: str
    seq: int
    op: str
    lane: str
    target_ref: str
    request_digest: str | None
    external_key: str | None
    state: ActionState
    check_ref: str | None
    started_ns: int
    ended_ns: int | None

    @property
    def is_terminal(self) -> bool:
        return self.state in TERMINAL_STATES

    @property
    def resolved(self) -> bool:
        return self.is_terminal

    @property
    def unresolved(self) -> bool:
        return self.state in UNRESOLVED_STATES

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "run_id": self.run_id,
            "seq": self.seq,
            "op": self.op,
            "lane": self.lane,
            "target_ref": self.target_ref,
            "request_digest": self.request_digest,
            "external_key": self.external_key,
            "state": self.state.value,
            "check_ref": self.check_ref,
            "started_ns": self.started_ns,
            "ended_ns": self.ended_ns,
        }


@dataclass(frozen=True)
class RecoveryReport:
    """Outcome of restart recovery: abandoned PREPARED plus unresolved receipts."""

    scope_id: str
    abandoned: tuple[Receipt, ...]
    unresolved: tuple[Receipt, ...]


@dataclass(frozen=True)
class PurgeReport:
    """Aggregate counts from a scoped retention purge."""

    scope_id: str
    receipts_deleted: int
    events_deleted: int
    runs_deleted: int
    unresolved_preserved: int
    reviewed_unresolved: tuple[str, ...]
    cutoff_utc: str
    events_cutoff_utc: str


@dataclass(frozen=True)
class JournalEvent:
    """One sanitized event row."""

    run_id: str
    seq: int
    kind: str
    offset_ns: int
    fields: dict[str, Any]


@dataclass(frozen=True)
class ValidatedEvidence:
    evidence_ref: str | None
    read_back: bool
    operator_review: bool
    reason: str | None
    code: str | None
    effect: str | None
    outcome: str | None


_EVIDENCE_KEYS = frozenset(
    {
        "evidence_ref",
        "check_ref",
        "read_back",
        "independent_read_back",
        "independent",
        "operator_review",
        "operator_resolved",
        "reason",
        "code",
        "effect",
        "outcome",
        "status",
    }
)
_EVIDENCE_REASONS = frozenset(
    {
        "abandoned",
        "abandoned_on_restart",
        "pre_dispatch_failure",
        "refused",
        "interrupted",
        "timeout",
        "transport_failure",
        "acknowledged",
        "uncertain",
        "verified",
        "failed",
        "mismatch",
        "sensitive_payload_required",
        "unrecoverable_without_sensitive_payload",
        "manual_reconciliation_required",
        "operator_resolved",
        "reconciliation_reviewed",
        "blocked",
    }
)
_BLOCK_REASONS = frozenset(
    {
        "sensitive_payload_required",
        "unrecoverable_without_sensitive_payload",
        "manual_reconciliation_required",
        "blocked",
    }
)
_ABANDON_REASONS = frozenset(
    {
        "abandoned",
        "abandoned_on_restart",
        "pre_dispatch_failure",
        "refused",
        "interrupted",
        "timeout",
    }
)
_RESULT_EFFECTS = frozenset({"none", "possible", "confirmed"})
_EVIDENCE_OUTCOMES = frozenset(
    {"ok", "refused", "unknown", "ack", "uncertain", "verified", "failed", "blocked"}
)


def _validate_evidence(evidence: Mapping[str, Any] | None) -> ValidatedEvidence:
    if evidence is None:
        return ValidatedEvidence(None, False, False, None, None, None, None)
    if not isinstance(evidence, Mapping):
        raise InvalidEvidenceError("evidence must be a mapping or null")
    unknown = [key for key in evidence if key not in _EVIDENCE_KEYS]
    if unknown:
        raise InvalidEvidenceError("evidence contains non-allowlisted fields")
    refs: list[str] = []
    for key in ("evidence_ref", "check_ref"):
        if key in evidence and evidence[key] is not None:
            refs.append(_safe_ref(evidence[key], label=key))
    if len(set(refs)) > 1:
        raise InvalidEvidenceError("evidence_ref and check_ref disagree")
    evidence_ref = refs[0] if refs else None

    def _bool(name: str) -> bool:
        if name not in evidence or evidence[name] is None:
            return False
        value = evidence[name]
        if type(value) is not bool:
            raise InvalidEvidenceError(f"evidence field {name} must be boolean")
        return value

    read_back = _bool("read_back") or _bool("independent_read_back") or _bool("independent")
    operator_review = _bool("operator_review") or _bool("operator_resolved")

    reason_raw = evidence.get("reason")
    reason: str | None = None
    if reason_raw is not None:
        if not isinstance(reason_raw, str) or reason_raw not in _EVIDENCE_REASONS:
            raise InvalidEvidenceError("evidence reason is not allowlisted")
        reason = reason_raw

    code_raw = evidence.get("code")
    code: str | None = None
    if code_raw is not None:
        if isinstance(code_raw, ErrorCode):
            code = code_raw.value
        elif isinstance(code_raw, str) and code_raw in {item.value for item in ErrorCode}:
            code = code_raw
        else:
            raise InvalidEvidenceError("evidence code is not in the error vocabulary")

    effect_raw = evidence.get("effect")
    effect: str | None = None
    if effect_raw is not None:
        if not isinstance(effect_raw, str) or effect_raw not in _RESULT_EFFECTS:
            raise InvalidEvidenceError("evidence effect is not allowlisted")
        effect = effect_raw

    outcome_raw = evidence.get("outcome", evidence.get("status"))
    outcome: str | None = None
    if outcome_raw is not None:
        if not isinstance(outcome_raw, str) or outcome_raw not in _EVIDENCE_OUTCOMES:
            raise InvalidEvidenceError("evidence outcome is not allowlisted")
        outcome = outcome_raw
    return ValidatedEvidence(
        evidence_ref=evidence_ref,
        read_back=read_back,
        operator_review=operator_review,
        reason=reason,
        code=code,
        effect=effect,
        outcome=outcome,
    )


def _coerce_state(value: ActionState | str) -> ActionState:
    if isinstance(value, ActionState):
        return value
    if isinstance(value, str):
        try:
            return ActionState(value.upper())
        except ValueError as exc:
            raise ReceiptStateError("unknown receipt state") from exc
    raise ReceiptStateError("receipt state must be a string")


def _validate_transition(
    current: ActionState, next_state: ActionState, evidence: ValidatedEvidence
) -> None:
    allowed = ALLOWED_TRANSITIONS.get(current)
    if allowed is None or next_state not in allowed:
        raise ReceiptStateError(f"invalid receipt transition {current.value} -> {next_state.value}")
    if current is ActionState.PREPARED and next_state is ActionState.FAILED:
        if evidence.reason is not None and evidence.reason not in _ABANDON_REASONS:
            raise InvalidEvidenceError("PREPARED abandonment reason is not allowlisted")
        return
    if next_state is ActionState.BLOCKED:
        if evidence.reason is not None and evidence.reason not in _BLOCK_REASONS:
            raise InvalidEvidenceError("BLOCKED reason must require manual reconciliation")
        return
    if next_state in TERMINAL_STATES:
        if current is ActionState.BLOCKED:
            if evidence.evidence_ref is None or not evidence.operator_review:
                raise ManualReconciliationRequired(
                    "BLOCKED receipts require explicit operator review to resolve"
                )
            return
        if current in (ActionState.ISSUING, ActionState.ACK, ActionState.UNCERTAIN):
            if evidence.evidence_ref is None or not evidence.read_back:
                raise IndependentReadBackRequired(
                    "terminal receipt transition requires independent read-back evidence; "
                    "block for manual reconciliation if the target cannot be recovered"
                )
            return


def _receipt_from_row(row: sqlite3.Row) -> Receipt:
    try:
        state = ActionState(str(row["state"]))
    except ValueError as exc:
        raise JournalError("stored receipt has an unknown state") from exc
    return Receipt(
        id=str(row["id"]),
        run_id=str(row["run_id"]),
        seq=int(row["seq"]),
        op=str(row["op"]),
        lane=str(row["lane"]),
        target_ref=str(row["target_ref"]),
        request_digest=None if row["request_digest"] is None else str(row["request_digest"]),
        external_key=None if row["external_key"] is None else str(row["external_key"]),
        state=state,
        check_ref=None if row["check_ref"] is None else str(row["check_ref"]),
        started_ns=int(row["started_ns"]),
        ended_ns=None if row["ended_ns"] is None else int(row["ended_ns"]),
    )


def _usage_from_row(row: sqlite3.Row) -> UsageRecord:
    return UsageRecord(
        run_id=str(row["run_id"]),
        request_id=str(row["request_id"]),
        model=str(row["model"]),
        effort=str(row["effort"]),
        fresh=None if row["fresh"] is None else int(row["fresh"]),
        cache_write_5m=None if row["cache_write_5m"] is None else int(row["cache_write_5m"]),
        cache_read=None if row["cache_read"] is None else int(row["cache_read"]),
        output=None if row["output"] is None else int(row["output"]),
        cost_micro_usd=int(row["cost_micro_usd"]),
        rate_rev=str(row["rate_rev"]),
        estimated=bool(int(row["estimated"])),
    )


def _event_from_row(row: sqlite3.Row) -> JournalEvent:
    try:
        fields = json.loads(str(row["fields_json"]))
    except (TypeError, ValueError) as exc:
        raise JournalError("stored event fields are not valid JSON") from exc
    if not isinstance(fields, dict):
        raise JournalError("stored event fields must be an object")
    return JournalEvent(
        run_id=str(row["run_id"]),
        seq=int(row["seq"]),
        kind=str(row["kind"]),
        offset_ns=int(row["offset_ns"]),
        fields=fields,
    )


def _usage_run_scope(
    usage: Usage | UsageRecord | Mapping[str, Any],
) -> tuple[str, str | None, str]:
    if isinstance(usage, UsageRecord):
        run_id = usage.run_id
        scope_id = None
        request_id = usage.request_id
    elif isinstance(usage, Usage):
        run_id = usage.run_id
        scope_id = usage.scope_id
        request_id = usage.request_id
    elif isinstance(usage, Mapping):
        run_id_raw = usage.get("run_id")
        if not isinstance(run_id_raw, str):
            raise UsageValidationError("run_id must be an opaque identifier")
        run_id = run_id_raw
        scope_raw = usage.get("scope_id")
        scope_id = scope_raw if isinstance(scope_raw, str) else None
        request_raw = usage.get("request_id")
        if not isinstance(request_raw, str):
            raise UsageValidationError("request_id must be an opaque identifier")
        request_id = request_raw
    else:
        raise UsageValidationError("usage must be Usage, UsageRecord or mapping")
    return (
        _safe_identifier(run_id, label="run_id"),
        None if scope_id is None else _safe_identifier(scope_id, label="scope_id"),
        _safe_identifier(request_id, label="request_id"),
    )


def _same_usage_tokens(existing: UsageRecord, candidate: UsageRecord) -> bool:
    return all(
        getattr(existing, name) == getattr(candidate, name)
        for name in ("fresh", "cache_write_5m", "cache_read", "output")
    )


def _coerce_utc(value: datetime | str | None, now_fn: Callable[[], datetime]) -> datetime:
    if value is None:
        current = now_fn()
    elif isinstance(value, str):
        try:
            current = parse_rfc3339_utc(value)
        except ValueError as exc:
            raise JournalError("timestamp must be RFC3339 UTC") from exc
    elif isinstance(value, datetime):
        current = value
    else:
        raise JournalError("timestamp must be a datetime or RFC3339 UTC string")
    if current.tzinfo is None or current.utcoffset() != timedelta(0):
        raise JournalError("timestamp must be timezone-aware UTC")
    return current.astimezone(UTC)


class Journal:
    """Owner-only SQLite recovery journal, usage ledger and budget facade."""

    def __init__(
        self,
        data_dir: str | Path | None = None,
        *,
        db_path: str | Path | None = None,
        db_filename: str = "journal.sqlite3",
        allowed_roots: Sequence[str | Path] = (),
        keychain: Keychain | None = None,
        utc_now: Callable[[], datetime] | None = None,
        mono_ns: Callable[[], int] | None = None,
        budget: BudgetTracker | None = None,
        budget_caps: BudgetCaps | None = None,
        privacy_hardening: bool = True,
        verify_on_write: bool = True,
    ) -> None:
        if db_path is not None:
            path = Path(db_path).expanduser()
            state_dir = prepare_state_directory(
                path.parent if data_dir is None else data_dir,
                allowed_roots=allowed_roots,
                db_filename=path.name,
            )
        else:
            state_dir = prepare_state_directory(
                data_dir, allowed_roots=allowed_roots, db_filename=db_filename
            )
        self._state_dir: StateDirectory = state_dir
        self.data_dir = state_dir.root
        self.db_path = state_dir.db_path
        self.tmp_dir = state_dir.tmp_path
        self._utc_now = utc_now if utc_now is not None else (lambda: datetime.now(UTC))
        self._mono_ns = mono_ns if mono_ns is not None else time.monotonic_ns
        if not callable(self._utc_now) or not callable(self._mono_ns):
            raise JournalError("clocks must be callables")
        self._lock = threading.RLock()
        self._db: Database | None = None
        self._current_run_id: str | None = None
        self.core_dumps_disabled = False
        self._digest_key, self.key_source = _load_digest_key(keychain)
        self.key_available = self._digest_key is not None
        self.cross_run_comparison = self.key_available
        self.keychain = keychain if keychain is not None else SystemKeychain()
        try:
            self._db = Database(state_dir.db_path, lock=self._lock, verify_on_write=verify_on_write)
            if privacy_hardening:
                self.core_dumps_disabled = apply_privacy_defaults()
            self.budget = (
                budget if budget is not None else BudgetTracker(budget_caps, mono_ns=self._mono_ns)
            )
            self._restore_budget()
        except BaseException:
            if self._db is not None:
                with contextlib.suppress(Exception):
                    self._db.close()
            raise

    @property
    def db(self) -> Database:
        if self._db is None:
            raise StorageError("journal is closed")
        return self._db

    def _restore_budget(self) -> None:
        with self.db.read_snapshot() as conn:
            rows = conn.execute("SELECT * FROM usage ORDER BY rowid").fetchall()
        for row in rows:
            record = _usage_from_row(row)
            self.budget.restore_usage(
                record.run_id,
                record.request_id,
                record.cost_micro_usd,
                estimated=record.estimated,
            )

    def close(self) -> None:
        with self._lock:
            if self._db is not None:
                self._db.close()
                self._db = None

    def __enter__(self) -> Journal:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()

    def _now_utc_str(self) -> str:
        return format_rfc3339_utc(_coerce_utc(None, self._utc_now))

    def _now_mono_ns(self) -> int:
        value = self._mono_ns()
        if type(value) is not int or value < 0:
            raise JournalError("monotonic clock must return non-negative integer nanoseconds")
        return value

    def _insert_event(
        self,
        conn: sqlite3.Connection,
        run_id: str,
        kind: str,
        fields: Mapping[str, Any],
        *,
        offset_ns: int | None = None,
    ) -> JournalEvent:
        sanitized = sanitize_event_fields(kind, fields)
        row = conn.execute("SELECT 1 FROM runs WHERE id = ?", (run_id,)).fetchone()
        if row is None:
            raise ReceiptNotFoundError("event run does not exist")
        next_seq_row = conn.execute(
            "SELECT COALESCE(MAX(seq), 0) + 1 FROM events WHERE run_id = ?", (run_id,)
        ).fetchone()
        seq = int(next_seq_row[0]) if next_seq_row is not None else 1
        offset = self._now_mono_ns() if offset_ns is None else offset_ns
        if type(offset) is not int or offset < 0:
            raise JournalError("event offset_ns must be non-negative integer")
        fields_json = canonical_event_json(sanitized)
        conn.execute(
            "INSERT INTO events(run_id, seq, kind, offset_ns, fields_json) VALUES (?, ?, ?, ?, ?)",
            (run_id, seq, kind, offset, fields_json),
        )
        return JournalEvent(run_id=run_id, seq=seq, kind=kind, offset_ns=offset, fields=sanitized)

    def _ensure_run_row(
        self,
        conn: sqlite3.Connection,
        run_id: str,
        *,
        scope_hash: str,
        profile: str = "unknown",
        policy_rev: int = 0,
        epoch: int = 0,
        strict_scope: bool = True,
    ) -> None:
        row = conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        if row is not None:
            if strict_scope and str(row["scope_hash"]) != scope_hash:
                raise StateConflictError("run belongs to a different scope")
            if int(row["epoch"]) < epoch:
                conn.execute("UPDATE runs SET epoch = ? WHERE id = ?", (epoch, run_id))
            return
        conn.execute(
            "INSERT INTO runs(id, scope_hash, profile, policy_rev, state, epoch, started_utc, "
            "ended_utc, terminal_code) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, NULL)",
            (
                run_id,
                scope_hash,
                profile,
                policy_rev,
                "ACTIVE",
                epoch,
                self._now_utc_str(),
            ),
        )

    def ensure_run(
        self,
        run_id: str,
        scope: Scope | str,
        *,
        profile: str = "unknown",
        policy_rev: int = 0,
        epoch: int = 0,
    ) -> None:
        """Ensure the run row exists for *scope* without creating an action.

        Used by the ticket-11 controller so verified no-op runs and recovered
        runs still carry a durable terminal state and code for their scope.
        """
        run = _safe_identifier(run_id, label="run_id")
        if not isinstance(scope, (Scope, str)):
            raise JournalError("ensure_run requires a Scope or scope id")
        if type(policy_rev) is not int or policy_rev < 0:
            raise JournalError("policy_rev must be a non-negative integer")
        if type(epoch) is not int or epoch < 0:
            raise JournalError("epoch must be a non-negative integer")
        profile_id = _safe_identifier(profile, label="profile")
        scope_hash = scope_hash_for(scope)
        with self._lock, self.db.write_transaction() as conn:
            row = conn.execute("SELECT * FROM runs WHERE id = ?", (run,)).fetchone()
            if row is not None:
                if str(row["scope_hash"]) != scope_hash:
                    raise StateConflictError("run belongs to a different scope")
                new_profile = profile_id if profile_id != "unknown" else str(row["profile"])
                new_policy = max(int(row["policy_rev"]), policy_rev)
                new_epoch = max(int(row["epoch"]), epoch)
                conn.execute(
                    "UPDATE runs SET profile = ?, policy_rev = ?, epoch = ? WHERE id = ?",
                    (new_profile, new_policy, new_epoch, run),
                )
                return
            self._ensure_run_row(
                conn,
                run,
                scope_hash=scope_hash,
                profile=profile_id,
                policy_rev=policy_rev,
                epoch=epoch,
                strict_scope=True,
            )

    def begin(
        self,
        intent: Intent,
        *,
        profile: str = "unknown",
        policy_rev: int = 0,
        external_key: str | None = None,
        deduplicate: bool = False,
        scope_id: str | Scope | None = None,
    ) -> Receipt:
        """Transactionally create a PREPARED receipt before any dispatch."""
        if not isinstance(intent, Intent):
            raise JournalError("begin() requires a validated Intent")
        profile_id = _safe_identifier(profile, label="profile")
        if type(policy_rev) is not int or policy_rev < 0:
            raise JournalError("policy_rev must be a non-negative integer")
        key_id: str | None = None
        if external_key is not None:
            key_id = _safe_identifier(external_key, label="external_key")
        if key_id is not None and not deduplicate:
            raise UnsupportedIdempotencyKey(
                "external_key requires documented deduplication (deduplicate=True)"
            )
        if deduplicate and key_id is None:
            raise UnsupportedIdempotencyKey("deduplicate=True requires an external_key")
        request_digest = request_digest_for(intent, self._digest_key)
        scope_ref: str | Scope = scope_id if scope_id is not None else intent.scope_id
        scope_hash = scope_hash_for(scope_ref)
        with self._lock, self.db.write_transaction() as conn:
            existing = conn.execute(
                "SELECT * FROM actions WHERE id = ?", (intent.action_id,)
            ).fetchone()
            if existing is not None:
                receipt = _receipt_from_row(existing)
                if (
                    receipt.run_id != intent.run_id
                    or receipt.op != intent.op.value
                    or receipt.lane != intent.lane.value
                    or receipt.target_ref != intent.target
                    or (
                        receipt.request_digest is not None
                        and request_digest is not None
                        and receipt.request_digest != request_digest
                    )
                ):
                    raise StateConflictError(
                        "action identifier already exists with different request material"
                    )
                self._current_run_id = receipt.run_id
                return receipt
            self._ensure_run_row(
                conn,
                intent.run_id,
                scope_hash=scope_hash,
                profile=profile_id,
                policy_rev=policy_rev,
                epoch=int(intent.epoch),
            )
            if key_id is not None:
                existing_key = conn.execute(
                    "SELECT * FROM actions WHERE run_id = ? AND external_key = ?",
                    (intent.run_id, key_id),
                ).fetchone()
                if existing_key is not None:
                    receipt = _receipt_from_row(existing_key)
                    if (
                        receipt.request_digest is not None
                        and request_digest is not None
                        and receipt.request_digest != request_digest
                    ):
                        raise StateConflictError("idempotency key was used for a different request")
                    self._current_run_id = receipt.run_id
                    return receipt
            unresolved_rows = conn.execute(
                "SELECT * FROM actions WHERE run_id = ? AND state IN "
                "('ISSUING', 'ACK', 'UNCERTAIN', 'BLOCKED')",
                (intent.run_id,),
            ).fetchall()
            for row in unresolved_rows:
                row_receipt = _receipt_from_row(row)
                if (
                    row_receipt.target_ref == intent.target
                    or (request_digest is not None and row_receipt.request_digest == request_digest)
                    or (key_id is not None and row_receipt.external_key == key_id)
                ):
                    raise ConflictingUnresolvedWrite(
                        "unresolved write must be read back or reconciled before "
                        "a conflicting write may begin"
                    )
            seq_row = conn.execute(
                "SELECT COALESCE(MAX(seq), 0) + 1 FROM actions WHERE run_id = ?",
                (intent.run_id,),
            ).fetchone()
            seq = int(seq_row[0]) if seq_row is not None else 1
            started_ns = self._now_mono_ns()
            conn.execute(
                "INSERT INTO actions(id, run_id, seq, op, lane, target_ref, "
                "request_digest, external_key, state, check_ref, started_ns, ended_ns) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'PREPARED', NULL, ?, NULL)",
                (
                    intent.action_id,
                    intent.run_id,
                    seq,
                    intent.op.value,
                    intent.lane.value,
                    _safe_ref(intent.target, label="target_ref"),
                    request_digest,
                    key_id,
                    started_ns,
                ),
            )
            inserted = conn.execute(
                "SELECT * FROM actions WHERE id = ?", (intent.action_id,)
            ).fetchone()
            if inserted is None:  # pragma: no cover - defensive
                raise StorageError("prepared receipt was not persisted")
            receipt = _receipt_from_row(inserted)
            self._current_run_id = receipt.run_id
            return receipt

    def get_receipt(self, action_id: str) -> Receipt:
        action_id = _safe_identifier(action_id, label="action_id")
        with self.db.read_snapshot() as conn:
            row = conn.execute("SELECT * FROM actions WHERE id = ?", (action_id,)).fetchone()
        if row is None:
            raise ReceiptNotFoundError("receipt not found")
        return _receipt_from_row(row)

    def list_receipts(self, run_id: str | None = None) -> list[Receipt]:
        with self.db.read_snapshot() as conn:
            if run_id is None:
                rows = conn.execute("SELECT * FROM actions ORDER BY rowid").fetchall()
            else:
                run = _safe_identifier(run_id, label="run_id")
                rows = conn.execute(
                    "SELECT * FROM actions WHERE run_id = ? ORDER BY seq", (run,)
                ).fetchall()
        return [_receipt_from_row(row) for row in rows]

    def advance(
        self,
        action_id: str,
        expected: ActionState | str,
        next_state: ActionState | str,
        evidence: Mapping[str, Any] | None = None,
    ) -> Receipt:
        """Compare-and-swap one receipt transition, persisting evidence safely."""
        receipt_id = _safe_identifier(action_id, label="action_id")
        expected_state = _coerce_state(expected)
        target_state = _coerce_state(next_state)
        validated = _validate_evidence(evidence)
        _validate_transition(expected_state, target_state, validated)
        with self._lock, self.db.write_transaction() as conn:
            row = conn.execute("SELECT * FROM actions WHERE id = ?", (receipt_id,)).fetchone()
            if row is None:
                raise ReceiptNotFoundError("receipt not found")
            current = _receipt_from_row(row)
            if current.state != expected_state:
                raise StateConflictError(
                    f"receipt is in {current.state.value}, expected {expected_state.value}"
                )
            now_ns = self._now_mono_ns()
            ended_ns = now_ns if target_state in TERMINAL_STATES else current.ended_ns
            check_ref = (
                validated.evidence_ref if validated.evidence_ref is not None else current.check_ref
            )
            cursor = conn.execute(
                "UPDATE actions SET state = ?, check_ref = ?, ended_ns = ? "
                "WHERE id = ? AND state = ?",
                (target_state.value, check_ref, ended_ns, receipt_id, expected_state.value),
            )
            if cursor.rowcount != 1:
                raise StateConflictError("receipt changed concurrently")
            event_fields: dict[str, Any] = {
                "action_id": receipt_id,
                "from_state": current.state.value,
                "to_state": target_state.value,
            }
            if validated.evidence_ref is not None:
                event_fields["evidence_ref"] = validated.evidence_ref
            if validated.reason is not None:
                event_fields["reason"] = validated.reason
            if validated.code is not None:
                event_fields["code"] = validated.code
            if validated.effect is not None:
                event_fields["effect"] = validated.effect
            if validated.outcome is not None:
                event_fields["status"] = validated.outcome
            if validated.read_back:
                event_fields["read_back"] = True
            if validated.operator_review:
                event_fields["operator_review"] = True
            self._insert_event(
                conn,
                current.run_id,
                "action_transition",
                event_fields,
                offset_ns=now_ns,
            )
            updated = conn.execute("SELECT * FROM actions WHERE id = ?", (receipt_id,)).fetchone()
            if updated is None:  # pragma: no cover - defensive
                raise StorageError("updated receipt missing")
            return _receipt_from_row(updated)

    def unresolved(self, scope: str | Scope) -> list[Receipt]:
        """Return receipts in unresolved states for a scope in insertion order."""
        scope_hash = scope_hash_for(scope)
        with self.db.read_snapshot() as conn:
            rows = conn.execute(
                "SELECT a.* FROM actions a JOIN runs r ON a.run_id = r.id "
                "WHERE r.scope_hash = ? AND a.state IN "
                "('ISSUING', 'ACK', 'UNCERTAIN', 'BLOCKED') "
                "ORDER BY r.rowid, a.seq",
                (scope_hash,),
            ).fetchall()
        return [_receipt_from_row(row) for row in rows]

    def recover(self, scope: str | Scope) -> RecoveryReport:
        """Abandon PREPARED receipts on restart; never replay or guess absent effects."""
        scope_id = scope_id_of(scope)
        scope_hash = scope_hash_for(scope)
        with self._lock, self.db.write_transaction() as conn:
            prepared = conn.execute(
                "SELECT a.* FROM actions a JOIN runs r ON a.run_id = r.id "
                "WHERE r.scope_hash = ? AND a.state = 'PREPARED' "
                "ORDER BY r.rowid, a.seq",
                (scope_hash,),
            ).fetchall()
            now_ns = self._now_mono_ns()
            abandoned_ids: list[str] = []
            for row in prepared:
                receipt = _receipt_from_row(row)
                conn.execute(
                    "UPDATE actions SET state = 'FAILED', ended_ns = ? "
                    "WHERE id = ? AND state = 'PREPARED'",
                    (now_ns, receipt.id),
                )
                self._insert_event(
                    conn,
                    receipt.run_id,
                    "action_transition",
                    {
                        "action_id": receipt.id,
                        "from_state": "PREPARED",
                        "to_state": "FAILED",
                        "reason": "abandoned_on_restart",
                    },
                    offset_ns=now_ns,
                )
                abandoned_ids.append(receipt.id)
            abandoned_rows = conn.execute(
                "SELECT * FROM actions WHERE id IN "
                f"({','.join('?' for _ in abandoned_ids)}) ORDER BY rowid"
                if abandoned_ids
                else "SELECT * FROM actions WHERE 0",
                tuple(abandoned_ids),
            ).fetchall()
            unresolved_rows = conn.execute(
                "SELECT a.* FROM actions a JOIN runs r ON a.run_id = r.id "
                "WHERE r.scope_hash = ? AND a.state IN "
                "('ISSUING', 'ACK', 'UNCERTAIN', 'BLOCKED') "
                "ORDER BY r.rowid, a.seq",
                (scope_hash,),
            ).fetchall()
        return RecoveryReport(
            scope_id=scope_id,
            abandoned=tuple(_receipt_from_row(row) for row in abandoned_rows),
            unresolved=tuple(_receipt_from_row(row) for row in unresolved_rows),
        )

    def abandon_prepared(self, scope: str | Scope) -> tuple[Receipt, ...]:
        """Abandon only PREPARED receipts and return them."""
        return self.recover(scope).abandoned

    def emit(
        self,
        kind: str,
        fields: Mapping[str, Any],
        *,
        run_id: str | None = None,
        offset_ns: int | None = None,
    ) -> JournalEvent:
        """Persist one strictly whitelisted sanitized event."""
        if not isinstance(fields, Mapping):
            raise EventValidationError("event fields must be a mapping")
        target_run = run_id
        if target_run is None:
            if isinstance(fields.get("run_id"), str):
                target_run = str(fields["run_id"])
            else:
                target_run = self._current_run_id
        if target_run is None:
            raise JournalError("emit requires run_id or an active run from begin()")
        target_run = _safe_identifier(target_run, label="run_id")
        if "run_id" in fields and fields["run_id"] != target_run:
            raise JournalError("event run_id field disagrees with target run")
        sanitize_event_fields(kind, fields)
        with self._lock, self.db.write_transaction() as conn:
            self._ensure_run_row(
                conn,
                target_run,
                scope_hash=scope_hash_for("unscoped-" + target_run),
                strict_scope=False,
            )
            return self._insert_event(conn, target_run, kind, fields, offset_ns=offset_ns)

    def events(self, run_id: str | None = None) -> list[JournalEvent]:
        with self.db.read_snapshot() as conn:
            if run_id is None:
                rows = conn.execute("SELECT * FROM events ORDER BY run_id, seq").fetchall()
            else:
                run = _safe_identifier(run_id, label="run_id")
                rows = conn.execute(
                    "SELECT * FROM events WHERE run_id = ? ORDER BY seq", (run,)
                ).fetchall()
        return [_event_from_row(row) for row in rows]

    def record_usage(self, usage: Usage | UsageRecord | Mapping[str, Any]) -> UsageRecord:
        """Record exact/estimated usage idempotently by request_id."""
        run_id, scope_id, request_id = _usage_run_scope(usage)
        explicit_bound = explicit_usage_bound(usage)
        budget_action: tuple[str, int, int] | None = None
        result: UsageRecord | None = None
        with self._lock:
            with self.db.write_transaction() as conn:
                scope_hash = (
                    scope_hash_for(scope_id)
                    if scope_id is not None
                    else scope_hash_for("unscoped-" + run_id)
                )
                self._ensure_run_row(
                    conn,
                    run_id,
                    scope_hash=scope_hash,
                    strict_scope=scope_id is not None,
                )
                worst_case = (
                    explicit_bound
                    if explicit_bound is not None
                    else self.budget.worst_case_budget(run_id, request_id)
                )
                record, breakdown = normalize_usage(usage, remaining_micro_usd=worst_case)
                if record.run_id != run_id:
                    raise UsageValidationError("usage run_id mismatch")
                existing_row = conn.execute(
                    "SELECT * FROM usage WHERE request_id = ?", (record.request_id,)
                ).fetchone()
                if existing_row is not None:
                    existing = _usage_from_row(existing_row)
                    derived_missing_duplicate = (
                        not isinstance(usage, UsageRecord) and explicit_bound is None
                    )
                    if existing == record or (
                        existing.estimated
                        and record.estimated
                        and existing.run_id == record.run_id
                        and existing.model == record.model
                        and existing.effort == record.effort
                        and existing.rate_rev == record.rate_rev
                        and _same_usage_tokens(existing, record)
                        and (
                            derived_missing_duplicate
                            or (
                                explicit_bound is not None
                                and explicit_bound == existing.cost_micro_usd
                            )
                        )
                    ):
                        result = existing
                    elif (
                        existing.estimated
                        and not record.estimated
                        and existing.run_id == record.run_id
                        and existing.model == record.model
                        and existing.effort == record.effort
                    ):
                        conn.execute(
                            "UPDATE usage SET fresh = ?, cache_write_5m = ?, cache_read = ?, "
                            "output = ?, cost_micro_usd = ?, rate_rev = ?, estimated = 0 "
                            "WHERE request_id = ?",
                            (
                                record.fresh,
                                record.cache_write_5m,
                                record.cache_read,
                                record.output,
                                record.cost_micro_usd,
                                record.rate_rev,
                                record.request_id,
                            ),
                        )
                        self._emit_usage_events(conn, record, breakdown, reconciled=True)
                        budget_action = (
                            "reconcile",
                            existing.cost_micro_usd,
                            record.cost_micro_usd,
                        )
                        result = record
                    else:
                        raise UsageConflictError(
                            "duplicate usage request_id with conflicting values"
                        )
                else:
                    conn.execute(
                        "INSERT INTO usage(run_id, request_id, model, effort, fresh, "
                        "cache_write_5m, cache_read, output, cost_micro_usd, rate_rev, estimated) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            record.run_id,
                            record.request_id,
                            record.model,
                            record.effort,
                            record.fresh,
                            record.cache_write_5m,
                            record.cache_read,
                            record.output,
                            record.cost_micro_usd,
                            record.rate_rev,
                            1 if record.estimated else 0,
                        ),
                    )
                    self._emit_usage_events(conn, record, breakdown, reconciled=False)
                    budget_action = ("commit", record.cost_micro_usd, int(record.estimated))
                    result = record
            if budget_action is not None and result is not None:
                if budget_action[0] == "reconcile":
                    self.budget.reconcile_estimated(
                        run_id,
                        result.request_id,
                        budget_action[1],
                        budget_action[2],
                    )
                else:
                    self.budget.commit_usage(
                        run_id,
                        result.request_id,
                        budget_action[1],
                        estimated=bool(budget_action[2]),
                        requests=1,
                    )
        if result is None:  # pragma: no cover - defensive
            raise StorageError("usage record was not persisted")
        return result

    def _emit_usage_events(
        self,
        conn: sqlite3.Connection,
        record: UsageRecord,
        breakdown: Any,
        *,
        reconciled: bool,
    ) -> None:
        fields: dict[str, Any] = {
            "request_id": record.request_id,
            "model": record.model,
            "effort": record.effort,
            "cost_micro_usd": record.cost_micro_usd,
            "estimated": record.estimated,
            "rate_rev": record.rate_rev,
            "reconciled": reconciled,
            "invariant_failure": record.invariant_failure,
        }
        for name in ("fresh", "cache_write_5m", "cache_read", "output"):
            value = getattr(record, name)
            if value is not None:
                fields[name] = value
        self._insert_event(conn, record.run_id, "usage_recorded", fields)
        if breakdown is not None and getattr(breakdown, "invariant_failure", False):
            self._insert_event(
                conn,
                record.run_id,
                "invariant_failure",
                {
                    "request_id": record.request_id,
                    "cost_micro_usd": record.cost_micro_usd,
                    "invariant_failure": True,
                    "reason": "long_context_multiplier",
                    "rate_rev": record.rate_rev,
                },
            )

    def reconcile_usage(self, request_id: str, actual: Usage | Mapping[str, Any]) -> UsageRecord:
        """Replace an estimated unknown-usage row with reconciled exact counters."""
        request = _safe_identifier(request_id, label="request_id")
        result: UsageRecord | None = None
        old_cost = 0
        with self._lock:
            with self.db.write_transaction() as conn:
                row = conn.execute(
                    "SELECT * FROM usage WHERE request_id = ?", (request,)
                ).fetchone()
                if row is None:
                    raise ReceiptNotFoundError("usage request_id not found")
                existing = _usage_from_row(row)
                if not existing.estimated:
                    raise UsageConflictError("usage is already reconciled")
                if isinstance(actual, Mapping):
                    merged: dict[str, Any] = dict(actual)
                    merged["request_id"] = request
                    merged.setdefault("run_id", existing.run_id)
                    merged.setdefault("model", existing.model)
                    merged.setdefault("effort", existing.effort)
                    merged["estimated"] = False
                    actual_input: Usage | Mapping[str, Any] = merged
                elif isinstance(actual, Usage):
                    if actual.request_id != request:
                        raise UsageValidationError("reconcile request_id mismatch")
                    actual_input = actual
                else:
                    raise UsageValidationError("actual usage must be Usage or mapping")
                remaining = self.budget.snapshot(existing.run_id).remaining_micro_usd
                record, breakdown = normalize_usage(actual_input, remaining_micro_usd=remaining)
                if record.request_id != request or record.run_id != existing.run_id:
                    raise UsageValidationError("reconciled usage identity mismatch")
                if record.estimated:
                    raise UsageValidationError("reconciled usage must have known counters")
                conn.execute(
                    "UPDATE usage SET fresh = ?, cache_write_5m = ?, cache_read = ?, "
                    "output = ?, cost_micro_usd = ?, rate_rev = ?, estimated = 0, "
                    "model = ?, effort = ? WHERE request_id = ?",
                    (
                        record.fresh,
                        record.cache_write_5m,
                        record.cache_read,
                        record.output,
                        record.cost_micro_usd,
                        record.rate_rev,
                        record.model,
                        record.effort,
                        request,
                    ),
                )
                self._emit_usage_events(conn, record, breakdown, reconciled=True)
                old_cost = existing.cost_micro_usd
                result = record
            if result is not None:
                self.budget.reconcile_estimated(
                    result.run_id, request, old_cost, result.cost_micro_usd
                )
        if result is None:  # pragma: no cover - defensive
            raise StorageError("reconciled usage was not persisted")
        return result

    def get_usage(self, request_id: str) -> UsageRecord | None:
        request = _safe_identifier(request_id, label="request_id")
        with self.db.read_snapshot() as conn:
            row = conn.execute("SELECT * FROM usage WHERE request_id = ?", (request,)).fetchone()
        return None if row is None else _usage_from_row(row)

    def list_usage(self, run_id: str | None = None) -> list[UsageRecord]:
        with self.db.read_snapshot() as conn:
            if run_id is None:
                rows = conn.execute("SELECT * FROM usage ORDER BY rowid").fetchall()
            else:
                run = _safe_identifier(run_id, label="run_id")
                rows = conn.execute(
                    "SELECT * FROM usage WHERE run_id = ? ORDER BY rowid", (run,)
                ).fetchall()
        return [_usage_from_row(row) for row in rows]

    def reserve(
        self,
        run: str,
        upper_bound: int | UpperBound | Mapping[str, Any],
        **kwargs: Any,
    ) -> Reservation:
        """Reserve worst-case budget before a request; refuse if over any cap."""
        return self.budget.reserve(run, upper_bound, **kwargs)

    def finish_run(
        self,
        run_id: str,
        *,
        state: str = "COMPLETED",
        terminal_code: str | None = None,
    ) -> None:
        run = _safe_identifier(run_id, label="run_id")
        if state not in {"ACTIVE", "COMPLETED", "FAILED", "ABORTED"}:
            raise JournalError("unsupported run state")
        code: str | None = None
        if terminal_code is not None:
            if terminal_code not in {item.value for item in ErrorCode}:
                raise JournalError("terminal_code is not in the error vocabulary")
            code = terminal_code
        with self._lock, self.db.write_transaction() as conn:
            row = conn.execute("SELECT 1 FROM runs WHERE id = ?", (run,)).fetchone()
            if row is None:
                raise ReceiptNotFoundError("run not found")
            conn.execute(
                "UPDATE runs SET state = ?, ended_utc = ?, terminal_code = ? WHERE id = ?",
                (state, self._now_utc_str(), code, run),
            )

    def purge(
        self,
        scope: str | Scope,
        *,
        now: datetime | str | None = None,
        review_unresolved: bool | Callable[[tuple[Receipt, ...]], bool] = False,
    ) -> PurgeReport:
        """Delete aged sanitized events (7d) and resolved receipts (30d).

        Unresolved receipts are always preserved. If any exist, purge fails
        closed unless the caller explicitly reviews them via
        ``review_unresolved`` (bool or callback); even reviewed unresolved
        entries remain until operator resolution.
        """
        scope_id = scope_id_of(scope)
        scope_hash = scope_hash_for(scope)
        current = _coerce_utc(now, self._utc_now)
        events_cutoff = format_rfc3339_utc(current - timedelta(days=EVENT_RETENTION_DAYS))
        receipts_cutoff = format_rfc3339_utc(current - timedelta(days=RECEIPT_RETENTION_DAYS))
        with self._lock, self.db.write_transaction() as conn:
            unresolved_rows = conn.execute(
                "SELECT a.* FROM actions a JOIN runs r ON a.run_id = r.id "
                "WHERE r.scope_hash = ? AND a.state IN "
                "('ISSUING', 'ACK', 'UNCERTAIN', 'BLOCKED') "
                "ORDER BY r.rowid, a.seq",
                (scope_hash,),
            ).fetchall()
            unresolved_receipts = tuple(_receipt_from_row(row) for row in unresolved_rows)
            reviewed_ids: tuple[str, ...] = ()
            if unresolved_receipts:
                approved = False
                if callable(review_unresolved):
                    approved = bool(review_unresolved(unresolved_receipts))
                elif review_unresolved is True:
                    approved = True
                if not approved:
                    raise UnresolvedReviewRequired(
                        "purge requires explicit review of unresolved writes",
                        receipt_ids=[item.id for item in unresolved_receipts],
                    )
                reviewed_ids = tuple(item.id for item in unresolved_receipts)
            events_cursor = conn.execute(
                "DELETE FROM events WHERE run_id IN "
                "(SELECT id FROM runs WHERE scope_hash = ? AND started_utc < ?)",
                (scope_hash, events_cutoff),
            )
            events_deleted = int(events_cursor.rowcount)
            actions_cursor = conn.execute(
                "DELETE FROM actions WHERE state IN ('VERIFIED', 'FAILED') AND run_id IN "
                "(SELECT id FROM runs WHERE scope_hash = ? AND started_utc < ?)",
                (scope_hash, receipts_cutoff),
            )
            receipts_deleted = int(actions_cursor.rowcount)
            runs_cursor = conn.execute(
                "DELETE FROM runs WHERE scope_hash = ? AND started_utc < ? AND NOT EXISTS "
                "(SELECT 1 FROM actions WHERE actions.run_id = runs.id)",
                (scope_hash, receipts_cutoff),
            )
            runs_deleted = int(runs_cursor.rowcount)
            remaining_unresolved = conn.execute(
                "SELECT COUNT(*) FROM actions a JOIN runs r ON a.run_id = r.id "
                "WHERE r.scope_hash = ? AND a.state IN "
                "('ISSUING', 'ACK', 'UNCERTAIN', 'BLOCKED')",
                (scope_hash,),
            ).fetchone()
            unresolved_preserved = (
                int(remaining_unresolved[0]) if remaining_unresolved is not None else 0
            )
        self.db.checkpoint()
        return PurgeReport(
            scope_id=scope_id,
            receipts_deleted=receipts_deleted,
            events_deleted=events_deleted,
            runs_deleted=runs_deleted,
            unresolved_preserved=unresolved_preserved,
            reviewed_unresolved=reviewed_ids,
            cutoff_utc=receipts_cutoff,
            events_cutoff_utc=events_cutoff,
        )

    def export_aggregates(
        self, scope: str | Scope, *, now: datetime | str | None = None
    ) -> dict[str, Any]:
        """Return a local-only sanitized aggregate export (no IDs, refs or raw data)."""
        scope_hash = scope_hash_for(scope)
        current = _coerce_utc(now, self._utc_now)
        with self.db.read_snapshot() as conn:
            runs = conn.execute(
                "SELECT state, terminal_code FROM runs WHERE scope_hash = ? ORDER BY rowid",
                (scope_hash,),
            ).fetchall()
            actions = conn.execute(
                "SELECT a.state, a.op, a.lane FROM actions a JOIN runs r ON a.run_id = r.id "
                "WHERE r.scope_hash = ? ORDER BY a.rowid",
                (scope_hash,),
            ).fetchall()
            events = conn.execute(
                "SELECT e.kind, e.fields_json FROM events e JOIN runs r ON e.run_id = r.id "
                "WHERE r.scope_hash = ? ORDER BY r.rowid, e.seq",
                (scope_hash,),
            ).fetchall()
            usage_rows = conn.execute(
                "SELECT u.fresh, u.cache_write_5m, u.cache_read, u.output, "
                "u.cost_micro_usd, u.estimated, u.rate_rev FROM usage u "
                "JOIN runs r ON u.run_id = r.id WHERE r.scope_hash = ? ORDER BY u.rowid",
                (scope_hash,),
            ).fetchall()

        run_state_counts: dict[str, int] = {}
        terminal_counts: dict[str, int] = {}
        for row in runs:
            state = str(row["state"])
            run_state_counts[state] = run_state_counts.get(state, 0) + 1
            code = row["terminal_code"]
            if code is not None:
                terminal_counts[str(code)] = terminal_counts.get(str(code), 0) + 1

        action_state_counts: dict[str, int] = {}
        action_op_counts: dict[str, int] = {}
        action_lane_counts: dict[str, int] = {}
        unresolved_count = 0
        for row in actions:
            state = str(row["state"])
            action_state_counts[state] = action_state_counts.get(state, 0) + 1
            op = str(row["op"])
            action_op_counts[op] = action_op_counts.get(op, 0) + 1
            lane = str(row["lane"])
            action_lane_counts[lane] = action_lane_counts.get(lane, 0) + 1
            if state in {"ISSUING", "ACK", "UNCERTAIN", "BLOCKED"}:
                unresolved_count += 1

        event_kind_counts: dict[str, int] = {}
        stage_totals: dict[str, int] = {}
        for row in events:
            kind = str(row["kind"])
            event_kind_counts[kind] = event_kind_counts.get(kind, 0) + 1
            try:
                fields = json.loads(str(row["fields_json"]))
            except ValueError:
                fields = {}
            if isinstance(fields, dict):
                duration = fields.get("duration_ns")
                if type(duration) is int and duration >= 0:
                    stage_totals[kind] = stage_totals.get(kind, 0) + duration

        confirmed_count = 0
        estimated_count = 0
        confirmed_cost = 0
        estimated_cost = 0
        tokens = {"fresh": 0, "cache_write_5m": 0, "cache_read": 0, "output": 0}
        long_context_failures = 0
        for row in usage_rows:
            cost = int(row["cost_micro_usd"])
            estimated = bool(int(row["estimated"]))
            if estimated:
                estimated_count += 1
                estimated_cost += cost
            else:
                confirmed_count += 1
                confirmed_cost += cost
            for token_name in tokens:
                value = row[token_name]
                if value is not None:
                    tokens[token_name] += int(value)
            if str(row["rate_rev"]).endswith("+long-context-5x"):
                long_context_failures += 1
        return {
            "v": 1,
            "local_only": True,
            "generated_utc": format_rfc3339_utc(current),
            "retention": {
                "receipts_days": RECEIPT_RETENTION_DAYS,
                "events_days": EVENT_RETENTION_DAYS,
            },
            "runs": {
                "count": len(runs),
                "state_counts": dict(sorted(run_state_counts.items())),
                "terminal_code_counts": dict(sorted(terminal_counts.items())),
            },
            "actions": {
                "count": len(actions),
                "state_counts": dict(sorted(action_state_counts.items())),
                "op_counts": dict(sorted(action_op_counts.items())),
                "lane_counts": dict(sorted(action_lane_counts.items())),
                "unresolved_count": unresolved_count,
                "verified_count": action_state_counts.get("VERIFIED", 0),
                "failed_count": action_state_counts.get("FAILED", 0),
            },
            "events": {
                "count": len(events),
                "kind_counts": dict(sorted(event_kind_counts.items())),
                "stage_totals_ns": dict(sorted(stage_totals.items())),
            },
            "usage": {
                "count": len(usage_rows),
                "confirmed_count": confirmed_count,
                "estimated_count": estimated_count,
                "confirmed_cost_micro_usd": confirmed_cost,
                "estimated_cost_micro_usd": estimated_cost,
                "total_cost_micro_usd": confirmed_cost + estimated_cost,
                "tokens": tokens,
                "long_context_invariant_failures": long_context_failures,
            },
            "unresolved_count": unresolved_count,
        }

    def export_sanitized(
        self, scope: str | Scope, *, now: datetime | str | None = None
    ) -> dict[str, Any]:
        """Alias for :meth:`export_aggregates`."""
        return self.export_aggregates(scope, now=now)
