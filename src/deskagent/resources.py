"""Safe resolution of bundled runtime resources.

Canonical sources stay at the repository root (``prompts/v1.txt`` and
``profiles/base.json``). Source checkouts resolve those canonical files
explicitly. Installed wheels carry the same canonical files under the
``deskagent/_resources`` package directory (mapped by Hatch) and resolve them
through :mod:`importlib.resources` with package-containment checks so an
installed client never walks arbitrary parent directories or reads an
unrelated file.
"""

from __future__ import annotations

from importlib import resources
from pathlib import Path, PurePosixPath

__all__ = [
    "BUILTIN_SKILLS_RESOURCE_PREFIX",
    "BUNDLED_RESOURCE_DIR",
    "ORDERS_PROFILE_RESOURCE",
    "PROFILE_BASE_RESOURCE",
    "PROFILE_DESKTOP_RESOURCE",
    "PROFILE_ORDERS_RESOURCE",
    "PROFILE_TOOLS_RESOURCE",
    "PROMPT_V1_RESOURCE",
    "resource_path",
    "source_checkout_root",
]

PROMPT_V1_RESOURCE = "prompts/v1.txt"
PROFILE_BASE_RESOURCE = "profiles/base.json"
PROFILE_DESKTOP_RESOURCE = "profiles/desktop.json"
PROFILE_ORDERS_RESOURCE = "profiles/orders.json"
PROFILE_TOOLS_RESOURCE = "profiles/tools.json"
ORDERS_PROFILE_RESOURCE = PROFILE_ORDERS_RESOURCE
BUILTIN_SKILLS_RESOURCE_PREFIX = "skills/builtin"
BUNDLED_RESOURCE_DIR = "_resources"
_PACKAGE_NAME = "deskagent"


def _validate_relative(relative: str) -> PurePosixPath:
    if not isinstance(relative, str) or not relative:
        raise ValueError("resource name must be a non-empty relative path")
    if "\x00" in relative or "\\" in relative or relative.startswith("/"):
        raise ValueError("resource name must be a safe POSIX relative path")
    raw_parts = relative.split("/")
    if any(part in ("", ".", "..") for part in raw_parts):
        raise ValueError("resource name must not contain traversal components")
    pure = PurePosixPath(relative)
    if pure.is_absolute() or any(part in ("", ".", "..") for part in pure.parts):
        raise ValueError("resource name must not contain traversal components")
    if not pure.parts:
        raise ValueError("resource name must contain a path")
    return pure


def source_checkout_root() -> Path | None:
    """Return the repository root only in an explicit source-checkout layout."""
    module_file = Path(__file__).resolve()
    candidate = module_file.parents[2]
    marker = candidate / "src" / _PACKAGE_NAME / "resources.py"
    pyproject = candidate / "pyproject.toml"
    if marker.is_file() and marker.resolve() == module_file and pyproject.is_file():
        return candidate
    return None


def _bundled_resource_path(pure: PurePosixPath) -> Path:
    package_root = Path(__file__).resolve().parent
    resource_dir = (package_root / BUNDLED_RESOURCE_DIR).resolve()
    traversable = resources.files(_PACKAGE_NAME).joinpath(BUNDLED_RESOURCE_DIR, *pure.parts)
    if not traversable.is_file():
        raise FileNotFoundError(f"bundled resource is missing: {pure.as_posix()}")
    try:
        resolved = Path(str(traversable)).resolve(strict=True)
        resource_dir_resolved = resource_dir.resolve(strict=True)
    except OSError as exc:
        raise FileNotFoundError(f"bundled resource is unavailable: {pure.as_posix()}") from exc
    if not resolved.is_relative_to(resource_dir_resolved):
        raise FileNotFoundError(f"bundled resource escaped package data: {pure.as_posix()}")
    if not resolved.is_file():
        raise FileNotFoundError(f"bundled resource is not a regular file: {pure.as_posix()}")
    return resolved


def resource_path(relative: str) -> Path:
    """Resolve a canonical checkout resource or an installed wheel resource.

    Resolution is deliberately explicit: a source checkout uses the canonical
    root file; an installed wheel uses only package-bundled ``_resources`` data
    and rejects traversal, missing files and paths escaping the package data
    directory.
    """
    pure = _validate_relative(relative)
    checkout = source_checkout_root()
    if checkout is not None:
        canonical = checkout.joinpath(*pure.parts)
        if not canonical.is_file():
            raise FileNotFoundError(
                f"canonical source-checkout resource is missing: {pure.as_posix()}"
            )
        return canonical
    return _bundled_resource_path(pure)
