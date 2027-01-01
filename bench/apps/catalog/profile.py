"""Bench-only site and policy profiles for the CU-29 catalog shops.

Packaged profiles under ``profiles/`` are never modified.
"""

from __future__ import annotations

from typing import Any

from deskagent.drivers.browser import (
    OperationDefinition,
    ReaderDefinition,
    RequestPolicy,
    SiteProfile,
    TargetDefinition,
)
from deskagent.safety import PolicyProfile
from deskagent.safety.policy import _parse_profile

__all__ = ["build_catalog_policy_profile", "build_catalog_site_profile"]


def build_catalog_site_profile(profile_id: str = "catalog") -> SiteProfile:
    """Return a strict read-only SiteProfile for one loopback catalog shop."""
    return SiteProfile(
        id=profile_id,
        targets=(
            TargetDefinition(
                id="catalog_search_query",
                role="textbox",
                name="Search catalog",
                control_type="input.text",
                actions=("fill",),
                operation="catalog.search",
                fill_effect="draft",
                field_kind="search",
                form_submit=False,
                autosave=False,
                reversible=True,
                result_assertion="status_loaded",
                tags=frozenset({"search", "query", "reversible_draft"}),
            ),
            TargetDefinition(
                id="catalog_search_button",
                role="button",
                name="Search",
                control_type="button",
                actions=("click",),
                operation="catalog.search",
                click_effect="read",
                form_submit=True,
                result_assertion="status_loaded",
                tags=frozenset({"search", "read_only"}),
            ),
        ),
        operations={
            "catalog.search": OperationDefinition(
                id="catalog.search",
                effect="read",
                known_effect=True,
                reversible=False,
                read_only=True,
                description="Read-only catalog search.",
            )
        },
        readers={
            "catalog_reader": ReaderDefinition(
                id="catalog_reader",
                fields=("offer",),
                subjects=("catalog:search",),
            )
        },
        request_policy=RequestPolicy(
            allowed_requests={
                "GET": ("/", "/api/catalog"),
                "POST": ("/api/search",),
            },
            blocked_prefixes=("/api/cart", "/api/checkout", "/api/admin"),
        ),
        allow_websockets=False,
    )


def build_catalog_policy_profile(profile_id: str = "catalog") -> PolicyProfile:
    """Return a matching PolicyProfile permitting only read-only catalog search."""
    data: dict[str, Any] = {
        "v": 1,
        "id": profile_id,
        "aliases": [f"{profile_id}.search"],
        "policy_revision": 1,
        "default": "deny",
        "immutable_prohibitions": [
            "secrets_entry_by_model",
            "permissions_changes",
            "arbitrary_shell",
            "unauthorized_domains",
            "password_fields",
            "unattended_login",
            "protected_os_surfaces",
            "unregistered_effect",
            "untrusted_destination",
            "content_flow_not_allowed",
            "approval_display_incomplete",
        ],
        "blocked_field_kinds": ["password", "passcode", "secret", "credential", "token"],
        "blocked_roles": ["password", "terminal", "shell", "console", "os_surface"],
        "blocked_surface_tags": ["terminal", "arbitrary_shell", "permissions", "os_settings"],
        "protected_os_surfaces": ["system_settings", "keychain", "terminal"],
        "blocked_domains": [],
        "allowed_content_flows": [
            {"source": "user", "destination": "field"},
            {"source": "user", "destination": "browser"},
        ],
        "safe_fields": ["title", "status", "state", "count", "ok", "visible", "enabled"],
        "safe_actions": ["click", "fill", "inspect"],
        "reviewed_rules": {},
        "allowed_ops": [],
        "allowed_operations": [],
        "allow_registered_operations": True,
        "allow_reversible_drafts": True,
        "commit_requires_approval": True,
        "description": "Bench-only read-only catalog comparison profile (CU-29).",
    }
    return _parse_profile(data, None)
