"""Immutable scoped bundle store, SQLite active pointer and recovery actions.

Bundles are written once as canonical UTF-8 JSON under
``<knowledge root>/<scope_hash>/<app>/<version_digest>/`` and indexed in an
owner-only SQLite database (WAL, synchronous FULL, single writer, foreign keys
and ``BEGIN IMMEDIATE`` transitions).  Every load re-verifies canonical bytes,
file digests, the manifest digest, the database row and the local scope before
returning a bundle.  No planner/model API writes here: mutation requires an
explicit local :class:`KnowledgeOperator` capability, while automatic
quarantine/disable uses a scope-bound :class:`RuntimeGuard`.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import re
import sqlite3
import threading
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

from ..contracts.ports import Registry
from ..contracts.types import Scope, format_rfc3339_utc, is_opaque_id
from ..resources import resource_path
from ..state.db import (
    DIR_MODE,
    FILE_MODE,
    _ensure_secure_file,
    _make_secure_directory,
    _require_secure_stat,
    default_data_dir,
)
from .schema import (
    BundleManifest,
    MapDocument,
    Rule,
    Skill,
    canonical_json_bytes,
)
from .validate import (
    KnowledgeConflictError,
    KnowledgeDisabledError,
    KnowledgeError,
    KnowledgeIntegrityError,
    KnowledgeNotFoundError,
    KnowledgePermissionError,
    KnowledgeQuarantinedError,
    KnowledgeRuleError,
    KnowledgeScopeError,
    KnowledgeValidationError,
    canonical_rule_file_bytes,
    file_digests_for,
    parse_map,
    parse_rules,
    parse_skill,
    parse_strict_json,
    rules_expired,
    validate_bundle,
)

__all__ = [
    "BUNDLED_SKILL_NAMES",
    "BUNDLE_FILES",
    "BundleStatus",
    "KnowledgeOperator",
    "KnowledgeRegistry",
    "LoadedBundle",
    "RuntimeGuard",
    "ScopeHash",
    "active_pointer_digest",
    "bundle_directory",
    "compute_bundle_digest",
    "default_knowledge_root",
    "load_builtin_sources",
    "local_operator",
    "scope_hash",
    "scope_hash_of",
]

BUNDLE_FILES = ("map.json", "rules.json", "skill.json", "manifest.json")
BUNDLED_SKILL_NAMES = ("orders.search", "workspace.create_draft")
_SCOPE_HASH_RE = re.compile(r"^[0-9a-f]{64}$")
_SAFE_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/-]{0,255}$")


class _UnsetActive:
    """Sentinel for activation calls that do not request compare-and-swap."""


_UNSET_ACTIVE = _UnsetActive()


class BundleStatus(StrEnum):
    VERIFIED = "VERIFIED"
    ACTIVE = "ACTIVE"
    SUPERSEDED = "SUPERSEDED"
    DISABLED = "DISABLED"
    QUARANTINED = "QUARANTINED"


class KnowledgeOperator:
    """Opaque local operator capability; cannot be serialized, copied or built from JSON."""

    __slots__ = ("_token",)

    def __init__(self) -> None:
        object.__setattr__(self, "_token", uuid.uuid4().hex)

    def __setattr__(self, name: str, value: Any) -> None:
        del name, value
        raise TypeError("KnowledgeOperator is immutable")

    def __copy__(self) -> KnowledgeOperator:
        raise TypeError("KnowledgeOperator cannot be copied")

    def __deepcopy__(self, memo: object) -> KnowledgeOperator:
        del memo
        raise TypeError("KnowledgeOperator cannot be copied")

    def __reduce__(self) -> Any:
        raise TypeError("KnowledgeOperator cannot be serialized")

    def __repr__(self) -> str:
        return "<KnowledgeOperator local>"


def local_operator() -> KnowledgeOperator:
    """Create a local operator capability for explicit CLI/operator code only."""
    return KnowledgeOperator()


class RuntimeGuard:
    """Scope-bound capability for automatic runtime disable/quarantine only."""

    __slots__ = ("_scope_hash",)
    _scope_hash: str

    def __init__(self, scope_hash_value: str) -> None:
        if _SCOPE_HASH_RE.fullmatch(scope_hash_value) is None:
            raise KnowledgeValidationError("RuntimeGuard requires a concrete scope hash")
        object.__setattr__(self, "_scope_hash", scope_hash_value)

    @property
    def scope_hash(self) -> str:
        return str(object.__getattribute__(self, "_scope_hash"))

    def __setattr__(self, name: str, value: Any) -> None:
        del name, value
        raise TypeError("RuntimeGuard is immutable")

    def __reduce__(self) -> Any:
        raise TypeError("RuntimeGuard cannot be serialized")

    def __repr__(self) -> str:
        return "<RuntimeGuard scope-bound>"


def scope_hash(scope: Scope) -> str:
    """Stable isolation hash binding scope id, account, destinations and policy revision."""
    if not isinstance(scope, Scope):
        raise KnowledgeScopeError("scope hash requires a validated Scope")
    return hashlib.sha256(
        b"deskagent.knowledge.scope.v1\x00" + canonical_json_bytes(scope.model_dump(mode="json"))
    ).hexdigest()


def scope_hash_of(scope: Scope | str) -> str:
    if isinstance(scope, Scope):
        return scope_hash(scope)
    if isinstance(scope, str) and _SCOPE_HASH_RE.fullmatch(scope):
        return scope
    raise KnowledgeScopeError("expected a validated Scope or concrete scope hash")


def default_knowledge_root() -> Path:
    return default_data_dir() / "knowledge"


def bundle_directory(root: Path, scope_hash_value: str, app: str, digest: str) -> Path:
    if _SCOPE_HASH_RE.fullmatch(scope_hash_value) is None:
        raise KnowledgeValidationError("scope hash must be lowercase sha256")
    if not is_opaque_id(app):
        raise KnowledgeValidationError("app must be an opaque identifier")
    if _SCOPE_HASH_RE.fullmatch(digest) is None:
        raise KnowledgeValidationError("bundle digest must be lowercase sha256")
    return root / scope_hash_value / app / digest


def compute_bundle_digest(
    *,
    scope_hash_value: str,
    app: str,
    name: str,
    version: int,
    files: Mapping[str, str],
) -> str:
    return hashlib.sha256(
        b"deskagent.knowledge.bundle.v1\x00"
        + canonical_json_bytes(
            {
                "v": 1,
                "scope_hash": scope_hash_value,
                "app": app,
                "name": name,
                "version": version,
                "files": dict(sorted(files.items())),
            }
        )
    ).hexdigest()


@dataclass(frozen=True)
class LoadedBundle:
    """Integrity-checked, validated bundle loaded from the immutable store."""

    digest: str
    scope_hash: str
    app: str
    name: str
    version: int
    map: MapDocument
    rules: tuple[Rule, ...]
    skill: Skill
    manifest: BundleManifest
    review_ref: str
    prior_digest: str | None
    status: BundleStatus
    created: str
    path: Path

    @property
    def capability(self) -> str:
        return self.name

    def description(self) -> str:
        return (
            f"{self.app}.{self.name} v{self.version}: "
            f"{len(self.skill.steps)} reviewed step(s), entry {self.skill.entry}"
        )


ScopeHash = str


def _safe_ref(value: object, *, label: str) -> str:
    if not isinstance(value, str) or _SAFE_REF_RE.fullmatch(value) is None:
        raise KnowledgeValidationError(f"{label} must be a safe local reference")
    return value


def _canonical_model_bytes(model: Any) -> bytes:
    return canonical_json_bytes(model.model_dump(mode="json"))


def _check_secure_tree(path: Path, *, directory: bool) -> None:
    try:
        _require_secure_stat(path, directory=directory)
    except Exception as exc:
        raise KnowledgeIntegrityError("knowledge store path failed security verification") from exc


def _ensure_bundle_dirs(root: Path, scope_value: str, app: str, digest: str) -> Path:
    for part, path in (
        ("scope", root / scope_value),
        ("app", root / scope_value / app),
        ("digest", root / scope_value / app / digest),
    ):
        if path.is_symlink():
            raise KnowledgeIntegrityError(f"knowledge {part} path must not be a symlink")
    _make_secure_directory(root / scope_value)
    _make_secure_directory(root / scope_value / app)
    return root / scope_value / app / digest


def _write_file_exclusive(path: Path, payload: bytes) -> None:
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
    try:
        fd = os.open(path, flags, FILE_MODE)
    except FileExistsError as exc:
        raise KnowledgeIntegrityError("immutable bundle file already exists") from exc
    try:
        try:
            os.write(fd, payload)
            os.fsync(fd)
            os.fchmod(fd, FILE_MODE)
        finally:
            os.close(fd)
    except OSError as exc:
        raise KnowledgeError("unable to persist immutable bundle file") from exc


def _write_bundle_tree(
    root: Path,
    scope_value: str,
    app: str,
    digest: str,
    files: Mapping[str, bytes],
) -> Path:
    scope_dir = root / scope_value
    app_dir = scope_dir / app
    final_dir = app_dir / digest
    if os.path.lexists(final_dir):
        _check_secure_tree(scope_dir, directory=True)
        _check_secure_tree(app_dir, directory=True)
        _verify_existing_bundle_files(final_dir, files)
        return final_dir
    _make_secure_directory(scope_dir)
    _make_secure_directory(app_dir)
    temp_dir = app_dir / f".tmp-{uuid.uuid4().hex}"
    try:
        os.mkdir(temp_dir, DIR_MODE)
        os.chmod(temp_dir, DIR_MODE)
        for name in ("map.json", "rules.json", "skill.json", "manifest.json"):
            _write_file_exclusive(temp_dir / name, files[name])
        dir_fd = os.open(temp_dir, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
        try:
            os.rename(temp_dir, final_dir)
        except OSError:
            if os.path.lexists(final_dir):
                _verify_existing_bundle_files(final_dir, files)
                _remove_known_temp(temp_dir)
                return final_dir
            raise KnowledgeIntegrityError("unable to publish immutable bundle directory") from None
        app_fd = os.open(app_dir, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(app_fd)
        finally:
            os.close(app_fd)
        _check_secure_tree(final_dir, directory=True)
        return final_dir
    except BaseException:
        _remove_known_temp(temp_dir)
        raise


def _remove_known_temp(temp_dir: Path) -> None:
    try:
        if not temp_dir.parent.is_dir():
            return
        if not temp_dir.name.startswith(".tmp-"):
            return
        if temp_dir.is_symlink() or not temp_dir.is_dir():
            return
        for child in temp_dir.iterdir():
            if child.name not in BUNDLE_FILES or child.is_symlink() or not child.is_file():
                return
            child.unlink()
        temp_dir.rmdir()
    except OSError:
        pass


def _read_secure_file(path: Path, *, max_bytes: int = 256 * 1024) -> bytes:
    if path.is_symlink():
        raise KnowledgeIntegrityError("knowledge bundle file must not be a symlink")
    _check_secure_tree(path, directory=False)
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise KnowledgeIntegrityError("unable to read knowledge bundle file") from exc
    if len(raw) > max_bytes:
        raise KnowledgeIntegrityError("knowledge bundle file exceeds size limit")
    return raw


def _verify_existing_bundle_files(final_dir: Path, expected: Mapping[str, bytes]) -> None:
    _check_secure_tree(final_dir, directory=True)
    for name in BUNDLE_FILES:
        path = final_dir / name
        if not path.exists():
            raise KnowledgeIntegrityError("immutable bundle is missing a required file")
        if _read_secure_file(path) != expected[name]:
            raise KnowledgeIntegrityError("immutable bundle content differs from approved bytes")


@dataclass(frozen=True)
class _BundleRow:
    digest: str
    scope: str
    app: str
    version: int
    status: str
    created: str
    review_ref: str
    prior_digest: str | None


class KnowledgeRegistry:
    """Owner-only immutable bundle store plus atomic SQLite activation pointer."""

    def __init__(
        self,
        data_dir: str | Path | None = None,
        *,
        knowledge_root: str | Path | None = None,
        clock: Callable[[], datetime] | None = None,
        utc_now: Callable[[], datetime] | None = None,
    ) -> None:
        if clock is not None and utc_now is not None:
            raise KnowledgeValidationError("specify clock or utc_now, not both")
        now_fn = clock or utc_now
        if now_fn is None:
            self._clock: Callable[[], datetime] = lambda: datetime.now(UTC)
        else:
            if not callable(now_fn):
                raise KnowledgeValidationError("clock must be callable")
            self._clock = now_fn
        if knowledge_root is not None and data_dir is not None:
            raise KnowledgeValidationError("specify data_dir or knowledge_root, not both")
        if knowledge_root is not None:
            root = Path(knowledge_root)
        elif data_dir is not None:
            root = Path(data_dir) / "knowledge"
        else:
            root = default_knowledge_root()
        self.root = root
        self._lock = threading.RLock()
        self._closed = False
        if self.root.is_symlink():
            raise KnowledgeIntegrityError("knowledge root must not be a symlink")
        _make_secure_directory(self.root)
        _check_secure_tree(self.root, directory=True)
        self.db_path = self.root / "index.sqlite3"
        if self.db_path.is_symlink():
            raise KnowledgeIntegrityError("knowledge database must not be a symlink")
        _ensure_secure_file(self.db_path)
        self._connection = sqlite3.connect(
            str(self.db_path),
            timeout=1.0,
            isolation_level=None,
            check_same_thread=False,
        )
        self._connection.row_factory = sqlite3.Row
        try:
            self._configure()
            self._migrate()
            self._secure_sidecars()
        except BaseException:
            self._connection.close()
            self._closed = True
            raise

    # -- database lifecycle -------------------------------------------------

    @property
    def closed(self) -> bool:
        return self._closed

    def _require_open(self) -> None:
        if self._closed:
            raise KnowledgeError("knowledge registry is closed")

    def _configure(self) -> None:
        try:
            self._connection.execute("PRAGMA busy_timeout = 1000")
            self._connection.execute("PRAGMA foreign_keys = ON")
            row = self._connection.execute("PRAGMA journal_mode = WAL").fetchone()
            if row is None or str(row[0]).lower() != "wal":
                raise KnowledgeIntegrityError("unable to enable WAL mode on knowledge index")
            self._connection.execute("PRAGMA synchronous = FULL")
            self._connection.execute("PRAGMA temp_store = MEMORY")
            self._connection.execute("PRAGMA secure_delete = ON")
        except sqlite3.Error as exc:
            raise KnowledgeError("knowledge index configuration failed") from exc

    def _secure_sidecars(self) -> None:
        base = self.db_path.name
        for suffix in ("", "-wal", "-shm", "-journal"):
            path = self.root / f"{base}{suffix}"
            if not os.path.lexists(path):
                continue
            if path.is_symlink():
                raise KnowledgeIntegrityError("knowledge database sidecar must not be a symlink")
            try:
                if suffix:
                    os.chmod(path, FILE_MODE)
            except OSError as exc:
                raise KnowledgeError("unable to secure knowledge database sidecar") from exc
            _check_secure_tree(path, directory=False)

    def _migrate(self) -> None:
        with self._lock:
            try:
                version_row = self._connection.execute("PRAGMA user_version").fetchone()
                version = int(version_row[0]) if version_row is not None else 0
                if version > 1:
                    raise KnowledgeIntegrityError("knowledge index schema version is unsupported")
                if version == 0:
                    self._connection.execute("BEGIN IMMEDIATE")
                    try:
                        self._connection.execute(
                            """
                            CREATE TABLE IF NOT EXISTS bundles (
                                digest TEXT PRIMARY KEY,
                                scope TEXT NOT NULL,
                                app TEXT NOT NULL,
                                version INTEGER NOT NULL,
                                status TEXT NOT NULL CHECK(status IN
                                    ('VERIFIED','ACTIVE','SUPERSEDED','DISABLED','QUARANTINED')),
                                created TEXT NOT NULL,
                                review_ref TEXT NOT NULL,
                                prior_digest TEXT
                            )
                            """
                        )
                        self._connection.execute(
                            "CREATE INDEX IF NOT EXISTS idx_bundles_scope_app "
                            "ON bundles(scope, app)"
                        )
                        self._connection.execute(
                            """
                            CREATE TABLE IF NOT EXISTS active (
                                scope TEXT NOT NULL,
                                app TEXT NOT NULL,
                                name TEXT NOT NULL,
                                digest TEXT NOT NULL,
                                UNIQUE(scope, app, name),
                                FOREIGN KEY(digest) REFERENCES bundles(digest)
                            )
                            """
                        )
                        self._connection.execute("PRAGMA user_version = 1")
                        self._connection.execute("COMMIT")
                    except BaseException:
                        if self._connection.in_transaction:
                            self._connection.execute("ROLLBACK")
                        raise
                self._verify_schema()
            except sqlite3.Error as exc:
                raise KnowledgeError("unable to migrate knowledge index") from exc

    def _verify_schema(self) -> None:
        bundles_cols = [
            str(row["name"])
            for row in self._connection.execute("PRAGMA table_info(bundles)").fetchall()
        ]
        active_cols = [
            str(row["name"])
            for row in self._connection.execute("PRAGMA table_info(active)").fetchall()
        ]
        if bundles_cols != [
            "digest",
            "scope",
            "app",
            "version",
            "status",
            "created",
            "review_ref",
            "prior_digest",
        ]:
            raise KnowledgeIntegrityError("knowledge bundles table schema differs from v1")
        if active_cols != ["scope", "app", "name", "digest"]:
            raise KnowledgeIntegrityError("knowledge active table schema differs from v1")

    @contextlib.contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        self._require_open()
        with self._lock:
            _check_secure_tree(self.root, directory=True)
            _check_secure_tree(self.db_path, directory=False)
            self._secure_sidecars()
            try:
                self._connection.execute("BEGIN IMMEDIATE")
            except sqlite3.Error as exc:
                raise KnowledgeError("knowledge index is busy or unavailable") from exc
            try:
                yield self._connection
            except BaseException:
                if self._connection.in_transaction:
                    with contextlib.suppress(sqlite3.Error):
                        self._connection.execute("ROLLBACK")
                raise
            try:
                self._connection.execute("COMMIT")
            except BaseException:
                if self._connection.in_transaction:
                    with contextlib.suppress(sqlite3.Error):
                        self._connection.execute("ROLLBACK")
                raise

    def _row_from_sql(self, row: sqlite3.Row) -> _BundleRow:
        return _BundleRow(
            digest=str(row["digest"]),
            scope=str(row["scope"]),
            app=str(row["app"]),
            version=int(row["version"]),
            status=str(row["status"]),
            created=str(row["created"]),
            review_ref=str(row["review_ref"]),
            prior_digest=cast_optional_str(row["prior_digest"]),
        )

    def _select_row(
        self, digest: str, scope_value: str, *, conn: sqlite3.Connection | None = None
    ) -> _BundleRow | None:
        connection = conn if conn is not None else self._connection
        row = connection.execute(
            "SELECT * FROM bundles WHERE digest = ? AND scope = ?",
            (digest, scope_value),
        ).fetchone()
        return self._row_from_sql(row) if row is not None else None

    def _rows(self, scope_value: str, app: str | None = None) -> list[_BundleRow]:
        self._require_open()
        with self._lock:
            if app is None:
                rows = self._connection.execute(
                    "SELECT * FROM bundles WHERE scope = ? ORDER BY rowid", (scope_value,)
                ).fetchall()
            else:
                rows = self._connection.execute(
                    "SELECT * FROM bundles WHERE scope = ? AND app = ? ORDER BY rowid",
                    (scope_value, app),
                ).fetchall()
        return [self._row_from_sql(row) for row in rows]

    def _now(self) -> datetime:
        value = self._clock()
        if not isinstance(value, datetime) or value.tzinfo is None:
            raise KnowledgeValidationError("knowledge clock must return timezone-aware UTC")
        if value.utcoffset() != UTC.utcoffset(value):
            raise KnowledgeValidationError("knowledge clock must return UTC")
        return value.astimezone(UTC)

    def _now_text(self) -> str:
        return format_rfc3339_utc(self._now())

    # -- bundle file rendering and verification ----------------------------

    def _render_bundle_files(
        self,
        map_doc: MapDocument,
        rules: Sequence[Rule],
        skill: Skill,
        *,
        scope_value: str,
        review_ref: str,
        prior_digest: str | None,
    ) -> tuple[dict[str, bytes], BundleManifest, str]:
        map_bytes = _canonical_model_bytes(map_doc)
        rules_bytes = canonical_rule_file_bytes(rules)
        skill_bytes = _canonical_model_bytes(skill)
        file_digests = file_digests_for(map_doc, rules, skill)
        digest = compute_bundle_digest(
            scope_hash_value=scope_value,
            app=map_doc.app,
            name=skill.name,
            version=skill.version,
            files=file_digests,
        )
        manifest = BundleManifest(
            v=1,
            format="deskagent.knowledge.bundle.v1",
            scope_hash=scope_value,
            app=map_doc.app,
            name=skill.name,
            version=skill.version,
            files=file_digests,
            digest=digest,
            review_ref=_safe_ref(review_ref, label="review_ref"),
            prior_digest=prior_digest,
        )
        manifest_bytes = _canonical_model_bytes(manifest)
        files = {
            "map.json": map_bytes,
            "rules.json": rules_bytes,
            "skill.json": skill_bytes,
            "manifest.json": manifest_bytes,
        }
        return files, manifest, digest

    def _load_verified(
        self,
        digest: str,
        scope_value: str,
        row: _BundleRow,
        *,
        expected_app: str | None = None,
        expected_name: str | None = None,
    ) -> LoadedBundle:
        if row.scope != scope_value:
            raise KnowledgeScopeError("bundle row belongs to another scope")
        if row.digest != digest:
            raise KnowledgeIntegrityError("bundle digest row mismatch")
        path = bundle_directory(self.root, scope_value, row.app, digest)
        for directory in (self.root / scope_value, path.parent, path):
            if directory.is_symlink():
                raise KnowledgeIntegrityError("knowledge bundle directory must not be a symlink")
            _check_secure_tree(directory, directory=True)
        if not path.is_dir():
            raise KnowledgeIntegrityError("knowledge bundle directory is missing")
        raw_map = _read_secure_file(path / "map.json")
        raw_rules = _read_secure_file(path / "rules.json")
        raw_skill = _read_secure_file(path / "skill.json")
        raw_manifest = _read_secure_file(path / "manifest.json")

        try:
            map_doc = parse_map(raw_map)
            rules_doc = parse_rules(raw_rules)
            skill = parse_skill(raw_skill)
        except KnowledgeError as exc:
            raise KnowledgeIntegrityError("stored bundle JSON failed strict validation") from exc
        try:
            manifest_data = parse_strict_json(raw_manifest, label="manifest")
            if not isinstance(manifest_data, dict):
                raise KnowledgeValidationError("manifest must be an object")
            manifest = BundleManifest.model_validate(manifest_data)
        except KnowledgeValidationError as exc:
            raise KnowledgeIntegrityError("manifest failed strict JSON validation") from exc
        except Exception as exc:
            raise KnowledgeIntegrityError("manifest failed strict validation") from exc

        if _canonical_model_bytes(map_doc) != raw_map:
            raise KnowledgeIntegrityError("map.json is not canonical UTF-8 JSON")
        if canonical_rule_file_bytes(rules_doc) != raw_rules:
            raise KnowledgeIntegrityError("rules.json is not canonical UTF-8 JSON")
        if _canonical_model_bytes(skill) != raw_skill:
            raise KnowledgeIntegrityError("skill.json is not canonical UTF-8 JSON")
        if _canonical_model_bytes(manifest) != raw_manifest:
            raise KnowledgeIntegrityError("manifest.json is not canonical UTF-8 JSON")
        computed_files = file_digests_for(map_doc, rules_doc, skill)
        if dict(manifest.files) != computed_files:
            raise KnowledgeIntegrityError("bundle file digests do not match the manifest")
        if manifest.digest != digest or manifest.scope_hash != scope_value:
            raise KnowledgeIntegrityError("bundle manifest identity or digest mismatch")
        if manifest.app != row.app or manifest.version != row.version:
            raise KnowledgeIntegrityError("bundle manifest does not match the index row")
        if manifest.name != skill.name or map_doc.app != manifest.app:
            raise KnowledgeIntegrityError("bundle manifest name/app mismatch")
        if manifest.review_ref != row.review_ref or manifest.prior_digest != row.prior_digest:
            raise KnowledgeIntegrityError("bundle manifest review metadata differs from index")
        if expected_app is not None and row.app != expected_app:
            raise KnowledgeScopeError("bundle app differs from the active pointer app")
        if expected_name is not None and manifest.name != expected_name:
            raise KnowledgeIntegrityError("bundle name differs from the active pointer name")
        computed_digest = compute_bundle_digest(
            scope_hash_value=scope_value,
            app=manifest.app,
            name=manifest.name,
            version=manifest.version,
            files=computed_files,
        )
        if computed_digest != digest:
            raise KnowledgeIntegrityError("version digest does not match bundle content")

        try:
            validate_bundle(
                map_doc,
                rules_doc,
                skill,
                app=manifest.app,
                name=skill.name,
                version=manifest.version,
                scope_hash=scope_value,
                now_utc=self._now(),
                reject_expired=False,
            )
        except KnowledgeError as exc:
            if isinstance(exc, KnowledgeIntegrityError):
                raise
            raise KnowledgeIntegrityError("stored bundle content failed validation") from exc
        expired = rules_expired(rules_doc, self._now())
        if expired:
            raise KnowledgeRuleError("bundle contains an expired rule")
        return LoadedBundle(
            digest=digest,
            scope_hash=scope_value,
            app=row.app,
            name=manifest.name,
            version=row.version,
            map=map_doc,
            rules=rules_doc,
            skill=skill,
            manifest=manifest,
            review_ref=row.review_ref,
            prior_digest=row.prior_digest,
            status=BundleStatus(row.status),
            created=row.created,
            path=path,
        )

    def _mark_disabled(
        self, digest: str, scope_value: str, *, allow_quarantine_preserve: bool = True
    ) -> None:
        try:
            with self._transaction() as conn:
                if allow_quarantine_preserve:
                    conn.execute(
                        "UPDATE bundles SET status = 'DISABLED' "
                        "WHERE digest = ? AND scope = ? AND status != 'QUARANTINED'",
                        (digest, scope_value),
                    )
                else:
                    conn.execute(
                        "UPDATE bundles SET status = 'DISABLED' WHERE digest = ? AND scope = ?",
                        (digest, scope_value),
                    )
        except KnowledgeError:
            pass

    def _load_row(
        self,
        digest: str,
        scope_value: str,
        *,
        require_status: str | None = None,
        update_state: bool = True,
    ) -> LoadedBundle:
        row = self._select_row(digest, scope_value)
        if row is None:
            raise KnowledgeNotFoundError("bundle digest is not registered in this scope")
        status = row.status
        if status == BundleStatus.QUARANTINED.value:
            raise KnowledgeQuarantinedError("bundle version is quarantined for this scope")
        if status == BundleStatus.DISABLED.value:
            raise KnowledgeDisabledError("bundle version is disabled for this scope")
        if require_status is not None and status != require_status:
            raise KnowledgeDisabledError("bundle version is not active for this scope")
        try:
            loaded = self._load_verified(digest, scope_value, row)
        except KnowledgeRuleError:
            if update_state:
                self._mark_disabled(digest, scope_value)
            raise KnowledgeDisabledError("bundle version is disabled by expired rules") from None
        except KnowledgeScopeError:
            raise
        except KnowledgeIntegrityError:
            if update_state:
                self._mark_disabled(digest, scope_value)
            raise
        if loaded.status == BundleStatus.QUARANTINED:
            raise KnowledgeQuarantinedError("bundle version is quarantined for this scope")
        if loaded.status == BundleStatus.DISABLED:
            raise KnowledgeDisabledError("bundle version is disabled for this scope")
        if require_status is not None and loaded.status != BundleStatus(require_status):
            raise KnowledgeDisabledError("bundle version is not active for this scope")
        return loaded

    # -- public read API ---------------------------------------------------

    def load(self, digest: str, scope: Scope, *, update_state: bool = True) -> LoadedBundle:
        self._require_open()
        if not isinstance(scope, Scope):
            raise KnowledgeScopeError("load requires a validated Scope")
        if not isinstance(digest, str) or _SCOPE_HASH_RE.fullmatch(digest) is None:
            raise KnowledgeValidationError("bundle digest must be lowercase sha256")
        return self._load_row(digest, scope_hash(scope), update_state=update_state)

    def active(
        self, scope: Scope, app: str, name: str, *, update_state: bool = True
    ) -> LoadedBundle | None:
        self._require_open()
        if not isinstance(scope, Scope):
            raise KnowledgeScopeError("active lookup requires a validated Scope")
        scope_value = scope_hash(scope)
        with self._lock:
            row = self._connection.execute(
                "SELECT digest FROM active WHERE scope = ? AND app = ? AND name = ?",
                (scope_value, app, name),
            ).fetchone()
        if row is None:
            return None
        try:
            loaded = self._load_row(
                str(row["digest"]),
                scope_value,
                require_status=BundleStatus.ACTIVE.value,
                update_state=update_state,
            )
        except KnowledgeQuarantinedError:
            raise
        except KnowledgeDisabledError:
            raise
        if loaded.name != name or loaded.app != app:
            raise KnowledgeIntegrityError("active pointer name/app mismatch")
        return loaded

    def active_bundles(self, scope: Scope, *, app: str | None = None) -> list[LoadedBundle]:
        """Load and verify every active bundle for *scope*, disabling tampered ones."""
        self._require_open()
        if not isinstance(scope, Scope):
            raise KnowledgeScopeError("active listing requires a validated Scope")
        scope_value = scope_hash(scope)
        with self._lock:
            if app is None:
                rows = self._connection.execute(
                    "SELECT app, name, digest FROM active WHERE scope = ? ORDER BY app, name",
                    (scope_value,),
                ).fetchall()
            else:
                rows = self._connection.execute(
                    "SELECT app, name, digest FROM active WHERE scope = ? AND app = ? "
                    "ORDER BY app, name",
                    (scope_value, app),
                ).fetchall()
        loaded: list[LoadedBundle] = []
        for row in rows:
            try:
                bundle = self._load_row(
                    str(row["digest"]),
                    scope_value,
                    require_status=BundleStatus.ACTIVE.value,
                    update_state=True,
                )
            except (KnowledgeDisabledError, KnowledgeQuarantinedError, KnowledgeIntegrityError):
                continue
            except KnowledgeRuleError:
                continue
            if bundle.name == str(row["name"]) and bundle.app == str(row["app"]):
                loaded.append(bundle)
        return loaded

    def status(self, digest: str, scope: Scope) -> BundleStatus:
        self._require_open()
        if not isinstance(scope, Scope):
            raise KnowledgeScopeError("status requires a validated Scope")
        row = self._select_row(digest, scope_hash(scope))
        if row is None:
            raise KnowledgeNotFoundError("bundle digest is not registered in this scope")
        return BundleStatus(row.status)

    def history(self, scope: Scope, app: str, name: str | None = None) -> list[LoadedBundle]:
        self._require_open()
        if not isinstance(scope, Scope):
            raise KnowledgeScopeError("history requires a validated Scope")
        scope_value = scope_hash(scope)
        results: list[LoadedBundle] = []
        for row in self._rows(scope_value, app):
            if row.status in (BundleStatus.QUARANTINED.value, BundleStatus.DISABLED.value):
                # Include metadata for audit without reading tampered content.
                path = root_bundle_path = bundle_directory(
                    self.root, scope_value, row.app, row.digest
                )
                del root_bundle_path
                if not path.is_dir():
                    continue
            try:
                loaded = self._load_verified(row.digest, scope_value, row)
            except KnowledgeError:
                continue
            if name is not None and loaded.name != name:
                continue
            results.append(loaded)
        return results

    # -- installation and activation --------------------------------------

    def install_bundle(
        self,
        map_doc: MapDocument,
        rules: Sequence[Rule],
        skill: Skill,
        *,
        scope: Scope,
        operator: KnowledgeOperator,
        review_ref: str,
        prior_digest: str | None = None,
        contract_registry: Registry | None = None,
        known_checks: Mapping[str, Sequence[str]] | Sequence[str] | Registry | None = None,
    ) -> LoadedBundle:
        self._require_open()
        if not isinstance(operator, KnowledgeOperator):
            raise KnowledgePermissionError("bundle installation requires a local operator")
        if not isinstance(scope, Scope):
            raise KnowledgeScopeError("bundle installation requires a validated Scope")
        if not isinstance(map_doc, MapDocument):
            raise KnowledgeValidationError("install requires a parsed MapDocument")
        if not isinstance(skill, Skill):
            raise KnowledgeValidationError("install requires a parsed Skill")
        scope_value = scope_hash(scope)
        if prior_digest is not None and _SCOPE_HASH_RE.fullmatch(prior_digest) is None:
            raise KnowledgeValidationError("prior_digest must be lowercase sha256 or null")
        reviewed_ref = _safe_ref(review_ref, label="review_ref")
        validated = validate_bundle(
            map_doc,
            rules,
            skill,
            app=map_doc.app,
            name=skill.name,
            version=skill.version,
            scope_hash=scope_value,
            now_utc=self._now(),
            registry=contract_registry,
            known_checks=known_checks,
            reject_expired=False,
        )
        files, manifest, digest = self._render_bundle_files(
            validated.map,
            validated.rules,
            validated.skill,
            scope_value=scope_value,
            review_ref=reviewed_ref,
            prior_digest=prior_digest,
        )
        path = _write_bundle_tree(self.root, scope_value, map_doc.app, digest, files)
        created = self._now_text()
        try:
            with self._transaction() as conn:
                existing = self._select_row(digest, scope_value, conn=conn)
                if existing is not None:
                    if (
                        existing.app != manifest.app
                        or existing.version != manifest.version
                        or existing.review_ref != manifest.review_ref
                        or existing.prior_digest != manifest.prior_digest
                    ):
                        raise KnowledgeIntegrityError(
                            "existing digest has conflicting approval metadata"
                        )
                    row = existing
                else:
                    conn.execute(
                        "INSERT INTO bundles(digest, scope, app, version, status, created, "
                        "review_ref, prior_digest) VALUES(?,?,?,?,?,?,?,?)",
                        (
                            digest,
                            scope_value,
                            manifest.app,
                            manifest.version,
                            BundleStatus.VERIFIED.value,
                            created,
                            manifest.review_ref,
                            manifest.prior_digest,
                        ),
                    )
                    row = _BundleRow(
                        digest=digest,
                        scope=scope_value,
                        app=manifest.app,
                        version=manifest.version,
                        status=BundleStatus.VERIFIED.value,
                        created=created,
                        review_ref=manifest.review_ref,
                        prior_digest=manifest.prior_digest,
                    )
        except KnowledgeError:
            raise
        except Exception as exc:
            raise KnowledgeError("unable to register bundle in the local index") from exc
        if manifest.review_ref != row.review_ref or manifest.prior_digest != row.prior_digest:
            raise KnowledgeIntegrityError("existing bundle approval metadata differs")
        loaded = self._load_verified(digest, scope_value, row)
        if loaded.path != path:
            raise KnowledgeIntegrityError("loaded bundle path differs from the installed path")
        return loaded

    def activate(
        self,
        digest: str,
        *,
        scope: Scope,
        operator: KnowledgeOperator,
        expected_active: str | _UnsetActive | None = _UNSET_ACTIVE,
    ) -> LoadedBundle:
        self._require_open()
        if not isinstance(operator, KnowledgeOperator):
            raise KnowledgePermissionError("bundle activation requires a local operator")
        if not isinstance(scope, Scope):
            raise KnowledgeScopeError("bundle activation requires a validated Scope")
        if not isinstance(digest, str) or _SCOPE_HASH_RE.fullmatch(digest) is None:
            raise KnowledgeValidationError("bundle digest must be lowercase sha256")
        if (
            not isinstance(expected_active, _UnsetActive)
            and expected_active is not None
            and (
                not isinstance(expected_active, str)
                or _SCOPE_HASH_RE.fullmatch(expected_active) is None
            )
        ):
            raise KnowledgeValidationError("expected_active must be lowercase sha256 or null")
        scope_value = scope_hash(scope)
        with self._transaction() as conn:
            row = self._select_row(digest, scope_value, conn=conn)
            if row is None:
                raise KnowledgeNotFoundError("bundle digest is not registered in this scope")
            if row.status in (BundleStatus.DISABLED.value, BundleStatus.QUARANTINED.value):
                raise KnowledgeDisabledError("disabled or quarantined bundle cannot be activated")
            try:
                loaded = self._load_verified(digest, scope_value, row)
            except KnowledgeRuleError as exc:
                conn.execute(
                    "UPDATE bundles SET status = 'DISABLED' WHERE digest = ? AND scope = ?",
                    (digest, scope_value),
                )
                raise KnowledgeDisabledError("expired-rule bundle cannot be activated") from exc
            current_row = conn.execute(
                "SELECT digest FROM active WHERE scope = ? AND app = ? AND name = ?",
                (scope_value, row.app, loaded.name),
            ).fetchone()
            current_active = None if current_row is None else str(current_row["digest"])
            if not isinstance(expected_active, _UnsetActive) and current_active != expected_active:
                raise KnowledgeConflictError(
                    "active pointer changed concurrently before activation"
                )
            if current_row is not None and str(current_row["digest"]) != digest:
                old_digest = str(current_row["digest"])
                conn.execute(
                    "UPDATE bundles SET status = 'SUPERSEDED' "
                    "WHERE digest = ? AND scope = ? AND status = 'ACTIVE'",
                    (old_digest, scope_value),
                )
            conn.execute(
                "UPDATE bundles SET status = 'ACTIVE' WHERE digest = ? AND scope = ?",
                (digest, scope_value),
            )
            conn.execute(
                "INSERT INTO active(scope, app, name, digest) VALUES(?,?,?,?) "
                "ON CONFLICT(scope, app, name) DO UPDATE SET digest = excluded.digest",
                (scope_value, row.app, loaded.name, digest),
            )
            updated_row = self._select_row(digest, scope_value, conn=conn)
            assert updated_row is not None
            loaded = self._load_verified(digest, scope_value, updated_row)
            return loaded

    def rollback(
        self,
        *,
        scope: Scope,
        app: str,
        name: str,
        operator: KnowledgeOperator,
        to_digest: str | None = None,
    ) -> LoadedBundle:
        self._require_open()
        if not isinstance(operator, KnowledgeOperator):
            raise KnowledgePermissionError("bundle rollback requires a local operator")
        if not isinstance(scope, Scope):
            raise KnowledgeScopeError("bundle rollback requires a validated Scope")
        if not is_opaque_id(app):
            raise KnowledgeValidationError("app must be an opaque identifier")
        if not isinstance(name, str) or "." not in name:
            raise KnowledgeValidationError("name must be an app-qualified skill identifier")
        if to_digest is not None and _SCOPE_HASH_RE.fullmatch(to_digest) is None:
            raise KnowledgeValidationError("rollback digest must be lowercase sha256")
        scope_value = scope_hash(scope)
        with self._transaction() as conn:
            active_row = conn.execute(
                "SELECT digest FROM active WHERE scope = ? AND app = ? AND name = ?",
                (scope_value, app, name),
            ).fetchone()
            if active_row is None:
                raise KnowledgeNotFoundError("no active bundle exists for this skill scope")
            current_digest = str(active_row["digest"])
            current_bundle: LoadedBundle | None = None
            try:
                current_row = self._select_row(current_digest, scope_value, conn=conn)
                if current_row is not None:
                    current_bundle = self._load_verified(current_digest, scope_value, current_row)
            except KnowledgeError:
                current_bundle = None
            target_digest = to_digest
            if target_digest is None:
                if current_row is not None and current_row.prior_digest is not None:
                    target_digest = current_row.prior_digest
                else:
                    candidates = conn.execute(
                        "SELECT digest FROM bundles WHERE scope = ? AND app = ? "
                        "AND status = 'SUPERSEDED' ORDER BY rowid DESC",
                        (scope_value, app),
                    ).fetchall()
                    for candidate in candidates:
                        if str(candidate["digest"]) == current_digest:
                            continue
                        candidate_row = self._select_row(
                            str(candidate["digest"]), scope_value, conn=conn
                        )
                        if candidate_row is None:
                            continue
                        try:
                            candidate_bundle = self._load_verified(
                                candidate_row.digest, scope_value, candidate_row
                            )
                        except KnowledgeError:
                            continue
                        if candidate_bundle.name == name:
                            target_digest = candidate_row.digest
                            break
            if target_digest is None:
                raise KnowledgeNotFoundError("no previously reviewed digest is available")
            if target_digest == current_digest:
                current = self._load_row(current_digest, scope_value)
                return current
            target_row = self._select_row(target_digest, scope_value, conn=conn)
            if target_row is None:
                raise KnowledgeNotFoundError("rollback target digest is not registered")
            if target_row.app != app or target_row.status in (
                BundleStatus.DISABLED.value,
                BundleStatus.QUARANTINED.value,
            ):
                raise KnowledgeDisabledError("rollback target is not a previously reviewed digest")
            try:
                target_bundle = self._load_verified(target_digest, scope_value, target_row)
            except KnowledgeRuleError as exc:
                conn.execute(
                    "UPDATE bundles SET status = 'DISABLED' WHERE digest = ? AND scope = ?",
                    (target_digest, scope_value),
                )
                raise KnowledgeDisabledError("rollback target rules are expired") from exc
            if target_bundle.name != name or target_bundle.app != app:
                raise KnowledgeScopeError("rollback target does not match skill name/app")
            if current_bundle is not None and not _fingerprints_compatible(
                current_bundle.map, target_bundle.map
            ):
                raise KnowledgeScopeError("rollback target fingerprint is incompatible")
            if current_bundle is not None and current_digest != target_digest:
                conn.execute(
                    "UPDATE bundles SET status = 'SUPERSEDED' "
                    "WHERE digest = ? AND scope = ? AND status = 'ACTIVE'",
                    (current_digest, scope_value),
                )
            conn.execute(
                "UPDATE bundles SET status = 'ACTIVE' WHERE digest = ? AND scope = ?",
                (target_digest, scope_value),
            )
            conn.execute(
                "UPDATE active SET digest = ? WHERE scope = ? AND app = ? AND name = ?",
                (target_digest, scope_value, app, name),
            )
            updated_row = self._select_row(target_digest, scope_value, conn=conn)
            assert updated_row is not None
            return self._load_verified(target_digest, scope_value, updated_row)

    # -- runtime and operator transitions ---------------------------------

    def quarantine(
        self,
        digest: str,
        *,
        scope: Scope,
        reason: str,
        capability: KnowledgeOperator | RuntimeGuard,
    ) -> BundleStatus:
        self._require_open()
        if not isinstance(scope, Scope):
            raise KnowledgeScopeError("quarantine requires a validated Scope")
        scope_value = scope_hash(scope)
        if isinstance(capability, RuntimeGuard):
            if capability.scope_hash != scope_value:
                raise KnowledgePermissionError("runtime guard belongs to another scope")
        elif not isinstance(capability, KnowledgeOperator):
            raise KnowledgePermissionError("quarantine requires operator or runtime capability")
        _safe_ref(reason, label="quarantine reason")
        if not isinstance(digest, str) or _SCOPE_HASH_RE.fullmatch(digest) is None:
            raise KnowledgeValidationError("bundle digest must be lowercase sha256")
        with self._transaction() as conn:
            row = self._select_row(digest, scope_value, conn=conn)
            if row is None:
                raise KnowledgeNotFoundError("bundle digest is not registered in this scope")
            conn.execute(
                "UPDATE bundles SET status = 'QUARANTINED' "
                "WHERE digest = ? AND scope = ? AND status != 'DISABLED'",
                (digest, scope_value),
            )
            updated = self._select_row(digest, scope_value, conn=conn)
            assert updated is not None
            return BundleStatus(updated.status)

    def disable(
        self,
        digest: str,
        *,
        scope: Scope,
        reason: str,
        capability: KnowledgeOperator | RuntimeGuard,
    ) -> BundleStatus:
        self._require_open()
        if not isinstance(scope, Scope):
            raise KnowledgeScopeError("disable requires a validated Scope")
        scope_value = scope_hash(scope)
        if isinstance(capability, RuntimeGuard):
            if capability.scope_hash != scope_value:
                raise KnowledgePermissionError("runtime guard belongs to another scope")
        elif not isinstance(capability, KnowledgeOperator):
            raise KnowledgePermissionError("disable requires operator or runtime capability")
        _safe_ref(reason, label="disable reason")
        if not isinstance(digest, str) or _SCOPE_HASH_RE.fullmatch(digest) is None:
            raise KnowledgeValidationError("bundle digest must be lowercase sha256")
        with self._transaction() as conn:
            row = self._select_row(digest, scope_value, conn=conn)
            if row is None:
                raise KnowledgeNotFoundError("bundle digest is not registered in this scope")
            conn.execute(
                "UPDATE bundles SET status = 'DISABLED' "
                "WHERE digest = ? AND scope = ? AND status != 'QUARANTINED'",
                (digest, scope_value),
            )
            updated = self._select_row(digest, scope_value, conn=conn)
            assert updated is not None
            return BundleStatus(updated.status)

    def new_runtime_guard(self, scope: Scope) -> RuntimeGuard:
        self._require_open()
        if not isinstance(scope, Scope):
            raise KnowledgeScopeError("runtime guard requires a validated Scope")
        return RuntimeGuard(scope_hash(scope))

    # -- reviewed builtins -------------------------------------------------

    def install_builtin(
        self,
        name: str,
        *,
        scope: Scope,
        operator: KnowledgeOperator,
        activate: bool = False,
        review_ref: str | None = None,
        prior_digest: str | None = None,
        contract_registry: Registry | None = None,
        known_checks: Mapping[str, Sequence[str]] | Sequence[str] | Registry | None = None,
    ) -> LoadedBundle:
        map_doc, rules, skill = load_builtin_sources(name)
        ref = review_ref or f"builtin:{name}:v{skill.version}"
        installed = self.install_bundle(
            map_doc,
            rules,
            skill,
            scope=scope,
            operator=operator,
            review_ref=ref,
            prior_digest=prior_digest,
            contract_registry=contract_registry,
            known_checks=known_checks,
        )
        if activate:
            return self.activate(installed.digest, scope=scope, operator=operator)
        return installed

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            try:
                self._connection.close()
            except sqlite3.Error as exc:
                raise KnowledgeError("unable to close knowledge index") from exc
            finally:
                self._closed = True


def cast_optional_str(value: Any) -> str | None:
    if value is None:
        return None
    return str(value)


def _fingerprints_compatible(old: MapDocument, new: MapDocument) -> bool:
    a = old.fingerprint
    b = new.fingerprint
    return (
        a.profile_version == b.profile_version
        and a.origin == b.origin
        and a.bundle_id == b.bundle_id
        and a.account_scope == b.account_scope
        and a.locale == b.locale
    )


def active_pointer_digest(
    registry: KnowledgeRegistry, scope: Scope, app: str, name: str
) -> str | None:
    registry._require_open()
    if not isinstance(scope, Scope):
        raise KnowledgeScopeError("active pointer lookup requires a validated Scope")
    scope_value = scope_hash(scope)
    with registry._lock:
        row = registry._connection.execute(
            "SELECT digest FROM active WHERE scope = ? AND app = ? AND name = ?",
            (scope_value, app, name),
        ).fetchone()
    return str(row["digest"]) if row is not None else None


def load_builtin_sources(name: str) -> tuple[MapDocument, tuple[Rule, ...], Skill]:
    """Load reviewed builtin sources from checkout canonical files or bundled wheel data."""
    if name not in BUNDLED_SKILL_NAMES:
        raise KnowledgeNotFoundError("unknown reviewed builtin skill name")
    base = f"skills/builtin/{name}"
    try:
        map_bytes = resource_path(f"{base}/map.json").read_bytes()
        rules_bytes = resource_path(f"{base}/rules.json").read_bytes()
        skill_bytes = resource_path(f"{base}/skill.json").read_bytes()
    except (OSError, ValueError) as exc:
        raise KnowledgeNotFoundError("reviewed builtin skill resources are unavailable") from exc
    map_doc = parse_map(map_bytes)
    rules = parse_rules(rules_bytes)
    skill = parse_skill(skill_bytes)
    validate_bundle(
        map_doc,
        rules,
        skill,
        app=map_doc.app,
        name=skill.name,
        version=skill.version,
        reject_expired=False,
    )
    if skill.name != name:
        raise KnowledgeValidationError("builtin directory name differs from skill name")
    return map_doc, rules, skill
