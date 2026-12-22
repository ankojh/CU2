"""Out-of-checkout smoke check for a built deskagent wheel.

Run by ``make wheel-smoke`` with the extracted/installed wheel first on
``sys.path`` from a temporary working directory outside the source checkout.
It loads the bundled prompt, strict tool schema and reviewed policy with no
provider credentials and no network, and verifies the loaded paths come from
the installed wheel package rather than the repository.
"""

from __future__ import annotations

import importlib.metadata
import json
import os
import sys
from pathlib import Path
from typing import Any

import deskagent
import deskagent.cli as cli_module
from deskagent.drivers.browser import (
    load_orders_profile,
    site_profile_path,
)
from deskagent.drivers.desktop import (
    DEFAULT_DESKTOP_PROFILE,
    PINNED_CUA_DRIVER_VERSION,
    default_desktop_profile_path,
    load_desktop_profile,
)
from deskagent.drivers.tools import (
    PINNED_MCP_SDK,
    default_tools_profile_path,
    load_tools_profile,
    mcp_schema_digest,
)
from deskagent.knowledge import load_builtin_sources
from deskagent.planner import (
    STANDARD_API_BASE_URL,
    TOOL_DESCRIPTION,
    TOOL_NAME,
    build_stream_params,
    load_system_prompt,
    propose_tool,
    stable_prefix_fingerprint,
    verify_provider_schema,
)
from deskagent.planner.prompt import SYSTEM_PROMPT_PATH
from deskagent.resources import (
    BUILTIN_SKILLS_RESOURCE_PREFIX,
    PROFILE_BASE_RESOURCE,
    PROFILE_DESKTOP_RESOURCE,
    PROFILE_ORDERS_RESOURCE,
    PROFILE_TOOLS_RESOURCE,
    PROMPT_V1_RESOURCE,
    resource_path,
)
from deskagent.safety import (
    IMMUTABLE_PROHIBITIONS,
    default_profile_path,
    load_profile,
)


def _under(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def castAny(value: Any) -> Any:
    return value


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        print("usage: wheel_smoke.py <installed-site-root> <repo-root>", file=sys.stderr)
        return 2
    site_root = Path(argv[1]).resolve()
    repo_root = Path(argv[2]).resolve()

    # This smoke check must not need provider credentials.
    for key in (
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "ANTHROPIC_BASE_URL",
        "ANTHROPIC_CUSTOM_HEADERS",
        "ANTHROPIC_PROFILE",
    ):
        if os.environ.get(key):
            raise AssertionError(f"credential/override environment present: {key}")

    module_file = Path(str(deskagent.__file__)).resolve()
    if not _under(module_file, site_root) or _under(module_file, repo_root):
        raise AssertionError(f"deskagent imported outside installed wheel: {module_file}")

    # Prompt resource is loaded from installed wheel package data, matching the
    # canonical source bytes that Hatch included.
    resolved_prompt = Path(SYSTEM_PROMPT_PATH).resolve()
    resolved_prompt = Path(SYSTEM_PROMPT_PATH).resolve()
    expected_prompt_path = (site_root / "deskagent" / "_resources" / "prompts" / "v1.txt").resolve()
    if resolved_prompt != expected_prompt_path:
        raise AssertionError(f"prompt path is not bundled wheel data: {resolved_prompt}")
    if _under(resolved_prompt, repo_root):
        raise AssertionError("prompt resolved inside the source checkout")
    prompt_text = load_system_prompt()
    canonical_prompt = (repo_root / PROMPT_V1_RESOURCE).read_text(encoding="utf-8")
    if prompt_text != canonical_prompt:
        raise AssertionError("bundled prompt bytes differ from canonical source")
    if len(prompt_text.split()) < 512:
        raise AssertionError("prompt is unexpectedly short")

    # Tool schema loads and request shaping works with bundled prompt bytes.
    tool = verify_provider_schema()
    fixture = json.loads(
        (repo_root / "tests" / "fixtures" / "provider_propose_tool.json").read_text(
            encoding="utf-8"
        )
    )
    if tool != fixture or propose_tool() != fixture:
        raise AssertionError("strict tool definition differs from fixture")
    if (
        tool["name"] != TOOL_NAME
        or tool["description"] != TOOL_DESCRIPTION
        or tool["strict"] is not True
    ):
        raise AssertionError("strict tool metadata is invalid")
    schema = tool["input_schema"]
    if schema.get("additionalProperties") is not False or schema.get("type") != "object":
        raise AssertionError("strict schema root is not closed")
    params = build_stream_params(
        system_text=prompt_text,
        messages=[{"role": "user", "content": [{"type": "text", "text": "smoke"}]}],
        effort="low",
    )
    if (
        params["model"] != "claude-haiku-5-5"
        or STANDARD_API_BASE_URL != "https://api.anthropic.com"
    ):
        raise AssertionError("provider request defaults changed")
    fingerprint = stable_prefix_fingerprint(prompt_text)

    # Reviewed policy is loaded from bundled wheel package data, matching the
    # canonical profile bytes.
    resolved_profile = Path(default_profile_path()).resolve()
    expected_profile_path = (
        site_root / "deskagent" / "_resources" / "profiles" / "base.json"
    ).resolve()
    if resolved_profile != expected_profile_path:
        raise AssertionError(f"profile path is not bundled wheel data: {resolved_profile}")
    if _under(resolved_profile, repo_root):
        raise AssertionError("profile resolved inside the source checkout")
    profile_text = resolved_profile.read_text(encoding="utf-8")
    canonical_profile = (repo_root / PROFILE_BASE_RESOURCE).read_text(encoding="utf-8")
    if profile_text != canonical_profile:
        raise AssertionError("bundled policy bytes differ from canonical source")
    profile = load_profile()
    if profile.id != "base" or profile.policy_revision != 1 or profile.default != "deny":
        raise AssertionError("bundled base profile metadata is wrong")
    if not profile.immutable_prohibitions >= IMMUTABLE_PROHIBITIONS:
        raise AssertionError("bundled profile lost immutable prohibitions")
    if profile.path is None or Path(profile.path).resolve() != resolved_profile:
        raise AssertionError("loaded policy path does not match bundled resource")
    if "secrets_entry_by_model" not in profile.immutable_prohibitions:
        raise AssertionError("bundled policy is missing an immutable prohibition")

    # The packaged orders site/policy profile is loaded from bundled wheel data
    # and carries the trusted search/select target definitions.
    if "playwright" in sys.modules:
        raise AssertionError("importing the browser package eagerly imported playwright")
    resolved_orders = Path(site_profile_path("orders")).resolve()
    expected_orders_path = (
        site_root / "deskagent" / "_resources" / "profiles" / "orders.json"
    ).resolve()
    if resolved_orders != expected_orders_path:
        raise AssertionError(f"orders profile path is not bundled wheel data: {resolved_orders}")
    if _under(resolved_orders, repo_root):
        raise AssertionError("orders profile resolved inside the source checkout")
    canonical_orders = (repo_root / PROFILE_ORDERS_RESOURCE).read_text(encoding="utf-8")
    if resolved_orders.read_text(encoding="utf-8") != canonical_orders:
        raise AssertionError("bundled orders profile bytes differ from canonical source")
    orders = load_orders_profile()
    if orders.id != "orders":
        raise AssertionError("bundled orders profile id is wrong")
    target_roles = {(target.role, target.name) for target in orders.targets}
    if ("textbox", "Search orders") not in target_roles or ("button", "Search") not in target_roles:
        raise AssertionError("bundled orders profile lost trusted search targets")
    if set(orders.operations) != {"orders.search", "orders.select"}:
        raise AssertionError("bundled orders profile lost registered operations")
    if "orders_reader" not in orders.readers:
        raise AssertionError("bundled orders profile lost orders reader")
    if "orders_search_reader" not in orders.readers:
        raise AssertionError("bundled orders profile lost search reader")
    orders_policy = load_profile(site_profile_path("orders"))
    if orders_policy.id != "orders" or "orders.search" not in orders_policy.aliases:
        raise AssertionError("bundled orders policy profile metadata is wrong")
    if "playwright" in sys.modules:
        raise AssertionError("loading the orders profile imported playwright")

    # Ticket 07 tools profile is bundled wheel data, disabled by default and
    # pinned to the reviewed operations and local MCP schema manifest.
    resolved_tools = Path(default_tools_profile_path()).resolve()
    expected_tools_path = (
        site_root / "deskagent" / "_resources" / "profiles" / "tools.json"
    ).resolve()
    if resolved_tools != expected_tools_path:
        raise AssertionError(f"tools profile path is not bundled wheel data: {resolved_tools}")
    if _under(resolved_tools, repo_root):
        raise AssertionError("tools profile resolved inside the source checkout")
    canonical_tools = (repo_root / PROFILE_TOOLS_RESOURCE).read_text(encoding="utf-8")
    if resolved_tools.read_text(encoding="utf-8") != canonical_tools:
        raise AssertionError("bundled tools profile bytes differ from canonical source")
    if "playwright" in sys.modules or "mcp" in sys.modules:
        raise AssertionError("loading the tools profile imported optional SDK modules")
    tools_profile = load_tools_profile()
    if tools_profile.enabled or not tools_profile.production:
        raise AssertionError("production tools profile must be disabled by default")
    if tools_profile.config.process.enabled or tools_profile.config.mcp.enabled:
        raise AssertionError("production process and MCP backends must be disabled")
    expected_operations = {
        "workspace.read_text",
        "workspace.find_text",
        "workspace.create_draft",
        "process.echo",
        "orders.lookup",
    }
    if set(tools_profile.operations) != expected_operations:
        raise AssertionError("bundled tools profile lost reviewed operations")
    if "workspace_reader" not in tools_profile.readers:
        raise AssertionError("bundled tools profile lost workspace reader")
    if tools_profile.config.mcp.sdk_version != PINNED_MCP_SDK:
        raise AssertionError("bundled tools profile lost pinned MCP SDK version")
    if (
        mcp_schema_digest(tools_profile.config.mcp.schema_manifest)
        != tools_profile.config.mcp.schema_sha256
    ):
        raise AssertionError("bundled tools profile MCP schema digest does not match manifest")

    # Ticket 08 desktop profile is bundled wheel data with the pinned CUA
    # Driver release/executable digest and checked-in MCP tool schemas.
    if DEFAULT_DESKTOP_PROFILE != PROFILE_DESKTOP_RESOURCE:
        raise AssertionError("desktop profile resource constant changed")
    resolved_desktop = Path(default_desktop_profile_path()).resolve()
    expected_desktop_path = (
        site_root / "deskagent" / "_resources" / "profiles" / "desktop.json"
    ).resolve()
    if resolved_desktop != expected_desktop_path:
        raise AssertionError(f"desktop profile path is not bundled wheel data: {resolved_desktop}")
    if _under(resolved_desktop, repo_root):
        raise AssertionError("desktop profile resolved inside the source checkout")
    canonical_desktop = (repo_root / PROFILE_DESKTOP_RESOURCE).read_text(encoding="utf-8")
    if resolved_desktop.read_text(encoding="utf-8") != canonical_desktop:
        raise AssertionError("bundled desktop profile bytes differ from canonical source")
    desktop_profile = load_desktop_profile()
    if desktop_profile.id != "desktop" or "desktop.records" not in desktop_profile.aliases:
        raise AssertionError("bundled desktop profile metadata is wrong")
    if set(desktop_profile.operations) != {
        "desktop.observe",
        "desktop.search",
        "desktop.select",
        "desktop.note",
    }:
        raise AssertionError("bundled desktop profile lost registered operations")
    if "desktop_reader" not in desktop_profile.readers:
        raise AssertionError("bundled desktop profile lost desktop reader")
    target_names = {(target.role, target.name) for target in desktop_profile.targets}
    if ("button", "Search") not in target_names or ("text", "") not in target_names:
        raise AssertionError("bundled desktop profile lost trusted target definitions")
    manifest = desktop_profile.manifest
    if manifest.name != "cua-driver" or manifest.version != PINNED_CUA_DRIVER_VERSION:
        raise AssertionError("bundled desktop manifest lost pinned CUA Driver release")
    if manifest.release_tag != "cua-driver-rs-v0.55.0":
        raise AssertionError("bundled desktop manifest release tag changed")
    if manifest.executable_sha256 != (
        "5d7ff450488e6a3e796d5c69c6d835dda71933c15c572097bc3bc6707212f826"
    ):
        raise AssertionError("bundled desktop manifest executable digest changed")
    if manifest.asset_sha256 != (
        "1cb8aa6d30e5cdf5bf4d222cb3693a50af2c178073a49dc59e88737c5f7807e6"
    ):
        raise AssertionError("bundled desktop manifest asset digest changed")
    allowed = {
        "list_windows",
        "get_window_state",
        "click",
        "type_text",
        "press_key",
        "scroll",
        "zoom",
    }
    if set(manifest.allowed_tools) != allowed or set(manifest.tool_schemas) != allowed:
        raise AssertionError("bundled desktop manifest lost allowed CUA tools")
    click_params = set(manifest.tool_schemas["click"].parameters)
    if not {"element_token", "pid", "window_id", "x", "y"} <= click_params:
        raise AssertionError("bundled desktop click schema lost discovered parameters")
    if "playwright" in sys.modules or "mcp" in sys.modules:
        raise AssertionError("loading the desktop profile imported optional drivers")

    # Ticket 10 reviewed builtins are bundled wheel data under
    # deskagent/_resources/skills/builtin and load without the checkout.
    builtin_summary: dict[str, dict[str, object]] = {}
    for skill_name in ("orders.search", "workspace.create_draft"):
        for filename in ("map.json", "rules.json", "skill.json", "fixtures.json"):
            relative = f"{BUILTIN_SKILLS_RESOURCE_PREFIX}/{skill_name}/{filename}"
            resolved = Path(resource_path(relative)).resolve()
            expected = (
                site_root
                / "deskagent"
                / "_resources"
                / "skills"
                / "builtin"
                / skill_name
                / filename
            ).resolve()
            if resolved != expected:
                raise AssertionError(
                    f"builtin resource is not bundled wheel data: {relative} -> {resolved}"
                )
            if _under(resolved, repo_root):
                raise AssertionError(f"builtin resource resolved inside checkout: {relative}")
            canonical = (repo_root / relative).read_text(encoding="utf-8")
            if resolved.read_text(encoding="utf-8") != canonical:
                raise AssertionError(f"bundled builtin bytes differ from canonical: {relative}")
        map_doc, rules_doc, skill_doc = load_builtin_sources(skill_name)
        if skill_doc.name != skill_name or map_doc.app != skill_name.split(".", 1)[0]:
            raise AssertionError(f"bundled builtin identity is wrong: {skill_name}")
        if not rules_doc or len(skill_doc.steps) > 12:
            raise AssertionError(f"bundled builtin rules/steps are invalid: {skill_name}")
        builtin_summary[skill_name] = {
            "version": skill_doc.version,
            "steps": len(skill_doc.steps),
            "anchors": sorted(anchor.id for screen in map_doc.screens for anchor in screen.anchors),
        }

    for bad in (
        "../profiles/base.json",
        "../profiles/orders.json",
        "/etc/passwd",
        "prompts/../../x",
    ):
        try:
            resource_path(bad)
        except ValueError:
            pass
        else:
            raise AssertionError(f"resource traversal was not rejected: {bad}")

    # Ticket 12 operator package: CLI entry point and bundled example resources.
    cli_file = Path(str(cli_module.__file__)).resolve()
    if not _under(cli_file, site_root) or _under(cli_file, repo_root):
        raise AssertionError(f"operator CLI imported outside installed wheel: {cli_file}")
    if not callable(cli_module.main):
        raise AssertionError("operator CLI main is not callable")
    workspace = {}
    for example_name in ("orders.json", "workspace.json"):
        resolved_example = Path(resource_path(f"examples/{example_name}")).resolve()
        expected_example = (
            site_root / "deskagent" / "_resources" / "examples" / example_name
        ).resolve()
        if resolved_example != expected_example:
            raise AssertionError(f"bundled example is not wheel data: {example_name}")
        canonical_example = (repo_root / "examples" / example_name).read_text(encoding="utf-8")
        if resolved_example.read_text(encoding="utf-8") != canonical_example:
            raise AssertionError(f"bundled example bytes differ: {example_name}")
        parsed_example = json.loads(canonical_example)
        if parsed_example.get("v") != 1 or parsed_example.get("profile") not in (
            "orders",
            "workspace",
        ):
            raise AssertionError(f"bundled example profile is invalid: {example_name}")
        workspace[example_name] = str(resolved_example)
    try:
        distribution = importlib.metadata.distribution("deskagent")
    except importlib.metadata.PackageNotFoundError:
        distribution = None
    if distribution is not None:
        scripts = {
            entry.name: entry.value
            for entry in distribution.entry_points
            if entry.group == "console_scripts"
        }
        if scripts.get("deskagent") != "deskagent.cli:main":
            raise AssertionError(f"deskagent console script entry point is wrong: {scripts}")
    if "playwright" in sys.modules:
        raise AssertionError("importing operator CLI eagerly imported Playwright")

    # Ticket 14 learning wiring and disposable replay backend are included in
    # the installed wheel and stay lazy at import/parse time.
    import deskagent.operator.learning as operator_learning
    import deskagent.operator.learning_replay as operator_learning_replay
    from deskagent.learning import commands as learning_commands

    if not callable(learning_commands.register_commands):
        raise AssertionError("learning command registration is missing from the wheel")
    if not callable(
        operator_learning_parse := getattr(operator_learning, "parse_learning_intent", None)
    ):
        raise AssertionError("learning worker intent parser is missing from the wheel")
    if not callable(getattr(operator_learning_replay, "DisposableReplayBackend", None)):
        raise AssertionError("disposable replay backend is missing from the wheel")
    parser: Any = cli_module._build_parser()
    top_sub = next(action for action in parser._actions if getattr(action, "dest", "") == "command")
    top_choices = castAny(top_sub.choices)
    if top_choices is None or "learn" not in top_choices:
        raise AssertionError("learn command is not registered in the installed wheel CLI")
    learn_parser: Any = top_choices["learn"]
    learn_sub = next(
        action for action in learn_parser._actions if getattr(action, "dest", "") == "learn_command"
    )
    subcommands = castAny(learn_sub.choices)
    if subcommands is None:
        raise AssertionError("learn subcommands are missing from the installed wheel CLI")
    for required in ("capture", "candidates", "test", "approve", "disable", "rollback"):
        if required not in subcommands:
            raise AssertionError(f"learn subcommand missing from wheel: {required}")
    if "playwright" in sys.modules:
        raise AssertionError("building the learning CLI parser eagerly imported Playwright")
    del operator_learning, operator_learning_replay, operator_learning_parse

    print(
        json.dumps(
            {
                "module": str(module_file),
                "prompt_path": str(resolved_prompt),
                "profile_path": str(resolved_profile),
                "prompt_sha_fingerprint": fingerprint,
                "tool": tool["name"],
                "profile": profile.id,
                "orders_profile": str(resolved_orders),
                "tools_profile": str(resolved_tools),
                "tools_enabled": tools_profile.enabled,
                "desktop_profile": str(resolved_desktop),
                "desktop_manifest_version": manifest.version,
                "desktop_allowed_tools": sorted(manifest.allowed_tools),
                "knowledge_builtins": builtin_summary,
                "operator_cli": str(cli_file),
                "operator_examples": workspace,
                "learning_commands": sorted(subcommands),
                "credentials_used": False,
            },
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
