# Ticket 07 — Typed local operations and a restricted MCP adapter

Ticket 07 adds the reviewed local tool registry, scoped workspace operations,
fixture-only fixed process adapter, official-SDK stdio MCP adapter and
independent workspace reader under `src/deskagent/drivers/tools/`, the
disabled-by-default `profiles/tools.json`, and the named integration test
`tests/integration/test_tools.py` (fixtures include
`tests/fixtures/mcp_stdio.py` and `tests/fixtures/process_fixture.py`).

## Layout and commands

- `src/deskagent/drivers/tools/registry.py` — immutable `ToolOperation`
  entries, `LocalSlotStore`, `ToolRegistry.resolve_operation`, `Toolkit`
  (`observe`, `resolve`, `policy_surface`, `resolve_operation`, `invoke`,
  `dispatch`, `reconcile`, `read`, `close`) and profile loader. Every operation
  entry records id, version, backend, closed input/output JSON schema, scope,
  required capabilities, effect, `timeout_ms`, idempotence, verifier id and
  input/output byte limits. No executable path, command verb, arbitrary flag,
  URL or environment can come from a planner proposal.
- `src/deskagent/drivers/tools/workspace.py` — Python functions for scoped file
  work over an immutable `WorkspaceDescriptor` and a pinned root directory FD.
  All paths are validated relative resources; absolute paths, `~`, parent
  traversal, drive prefixes, empty components and control/NUL characters are
  refused. Every parent is opened component-wise with `openat`/`dir_fd` and
  `O_NOFOLLOW|O_DIRECTORY`; files use `O_NOFOLLOW` after `fstatat`, require
  current-user ownership, no group/world write bits, exactly one hard link and
  a regular inode (special devices/FIFOs are rejected before read). Reads cap
  at 32 KiB, strictly decode UTF-8, reject NUL/binary and re-traverse parent
  and file identities before and after reading so symlink/path/inode swaps or
  root-path replacement raise `STALE` instead of returning data. `find_text`
  searches a scoped directory for a literal UTF-8 query, skips symlinks, hard
  links, special files, oversized/binary/invalid-UTF-8 files and returns up to
  20 relative `{ref, line}` matches without line contents. `create_draft`
  only writes below the descriptor's designated draft directory, requires a
  new file, writes an exclusive 0600 temporary file, fsyncs, atomically links
  without replacement, unlinks the temporary name, fsyncs the directory,
  re-opens and compares exact bytes by SHA-256, and never deletes/overwrites
  an existing or unknown file. Published identity is the original pinned
  temporary-fd inode identity, verified against every path operation; a
  same-bytes substituted destination or swapped temp path is never accepted as
  the published draft. Before link, the root identity, current parent chain,
  temp path identity and destination absence are revalidated after the final
  stop/deadline guard. Once linked, any verification/cleanup error raises
  `WorkspacePublishedError` carrying the immutable published identity so the
  toolkit reports `UNKNOWN/POSSIBLE`, leaves the journal `UNCERTAIN` and can
  reconcile independently; temp unlink never removes a path belonging to a
  different inode. If directories were created and the operation later stops
  or fails, `WorkspacePartialSideEffectError` reports the uncertain directory
  side effect honestly. A failed create-only race leaves sibling files
  untouched.
- `src/deskagent/drivers/tools/process.py` — fixture-only fixed process adapter:
  pinned absolute executable identity (resolved target inode/size/mtime/SHA-256
  checked again before every spawn), immutable argv template with each
  validated value as a separate argv element (no shell interpolation, no
  planner flag/verb/path), `asyncio.create_subprocess_exec`, minimal fixed
  child environment with no inherited credentials, per-invocation owner-only
  private cwd under the fixture sandbox root, 64 KiB combined stdout/stderr cap,
  2 s deadline and `SIGTERM`/`SIGKILL` process-group termination. Private cwd
  is always removed.
- `src/deskagent/drivers/tools/mcp.py` — official locked MCP Python SDK
  (`mcp==2.4.0`, `mcp-types==2.4.0`) over stdio only. Validates pinned
  absolute executable identity/digest and approved arguments, runs in a private
  owner-only cwd with fixed non-inherited environment values, initializes once
  per connection, pins the fixture `orders.lookup(id:int)` input/output schema
  digest from `profiles/tools.json`, maps only that tool to a read, ignores
  server prose, validates `isError`/`structuredContent`, declines sampling,
  elicitation and roots by not advertising capabilities (SDK default error
  callbacks), invalidates on `notifications/tools/list_changed`, closes the
  transport/process group on timeout and allows at most one retry for reads.
  The server is launched in its own session and bridged to the official
  `ClientSession` over stdio framing; close/timeout explicitly kills the whole
  process group so descendants do not survive even if the server leader exits
  on stdin EOF. Any server lacking an approved sandboxed profile is refused.
- `src/deskagent/drivers/tools/readers.py` — trusted `workspace_reader`
  independent read-back for `workspace:draft`/`workspace:file` content/exists/
  SHA-256 and `workspace:search` reported-results checks.
- `profiles/tools.json` — reviewed tools profile and disabled-by-default
  production manifest (`toolkit.enabled=false`, `sandboxed=false`,
  `production=true`, process/MCP disabled, no servers/workspaces configured).
  It bundles the pinned MCP schema manifest digest and reviewed operations.
- `tests/integration/test_tools.py` — offline acceptance suite for ticket 07.
  Fixtures use isolated temporary directories and loopback-free local children
  only. Run `make tools-test`. `make check` runs the same tests as part of the
  default offline selection.

```sh
make tools-test
make check
make wheel-smoke
```

## Safety integration and permit flow

`Toolkit` implements the ticket-01 `Driver` shape (`observe`, `resolve`,
`dispatch`, `read`, `close`) and uses real ticket-03 safety contracts:
`classify(intent, task, toolkit.policy_surface(obs, scope, intent, task))`,
then `authorize(...)` obtains a 250 ms one-shot `Permit`; `invoke` consumes it
atomically through `DispatchGate` before any workspace write or child launch
and rechecks the stop epoch/latch at boundaries. A stopped/tampered/reused
permit returns a refused contract `Result` without side effects. Process and
MCP backends only run in a profile explicitly marked `sandboxed=true`,
`enabled=true`, with the matching profile name in `allowed_profiles` and
configured fixture adapters; the production manifest refuses them.

When a ticket-04 `Journal` is supplied, `invoke` creates `PREPARED`, persists
`ISSUING` before external dispatch, then records `ACK` and `VERIFIED` with
independent read-back evidence on success (`FAILED` for local refusals,
`UNCERTAIN` for uncertain effects). Journal rows carry only opaque local refs,
action ids and digests, never raw file text, draft bodies, process output,
server prose or secrets. `Toolkit.reconcile(receipt)` resolves an uncertain
create-only write only when the current destination still matches the
in-memory attributable target `(dev, ino)`, exact size and SHA-256 digest
captured at commit; a missing/replaced/unsafe target is moved to `BLOCKED` for
operator review and is never overwritten, deleted or inferred absent. If a
crash loses the in-memory attribution, reconciliation fails closed to
`BLOCKED` rather than deleting an unknown file.

## Isolated demo and production manifest

`load_tools_profile()` loads the packaged production manifest and returns a
profile whose `enabled`/`sandboxed` flags are false. Tests create an isolated
demo with `profile.isolated_demo(workspaces=[WorkspaceDescriptor(...)],
profile_name="isolated-demo", enable_process=..., enable_mcp=...)`, an
owner-only temporary workspace root/draft directory and a sandbox root outside
the workspace. The demo is never enabled by the production manifest and never
uses public network, an ambient workspace or operator credentials. The wheel
bundles `profiles/tools.json`; `make wheel-smoke` verifies the installed path,
canonical bytes, disabled-by-default flags, reviewed operations/readers, SDK
pin and schema digest.

## Platform and verification notes

- Linux x86-64 (Debian) and macOS 14+ Apple silicon are both release targets.
  The workspace code uses only POSIX APIs available on both (`os.open` with
  `dir_fd`/`O_NOFOLLOW`/`O_DIRECTORY`, `os.link` with directory fds, `fsync`,
  `listdir(fd)`); no Linux-specific paths are used in production code.
- Tests use temporary owner-only directories (`0700`) and files (`0600`);
  files with group/world write bits are intentionally refused by the workspace
  permission check. Tests never touch an operator's home, profile, display,
  browser profile or credentials.
- MCP timeout/stop cleanup terminates the server process group explicitly
  (`SIGTERM`, short wait, `SIGKILL` sweep) before returning; no skip is counted
  as a pass. Platform checks not run on this host are reported as
  BLOCKED/not run in the ticket handoff.

## Local verification

Run on this Linux x86-64 (Debian macmini) development host with CPython 3.12.16
and isolated disposable fixtures only, offline:

```sh
make tools-test   # 97 passed, 0 skipped
make check        # Ruff/mypy/schema checks; 735 passed, 130 deselected, 0 failed
make wheel-smoke  # installed wheel outside checkout; bundled tools profile verified
```

Post-publication injected regressions cover `_verify_chain` failure,
temp-cleanup failure, temp-path swap to a different same-bytes inode,
same-bytes destination substitution, created-directory side effects on
interrupt, parent/root swap on the final pre-link guard, and racing preexisting
destinations (including end-to-end Toolkit journal receipt tests). Initial
test-writing findings were fixed and re-verified: a symlink swap during a
pinned read reports `STALE`, and MCP timeout cleanup kills the entire process
group including grandchildren. macOS 14+ Apple silicon platform execution is
not available on this host and is reported as BLOCKED/not run; the workspace
code uses POSIX `dir_fd`/`O_NOFOLLOW`/`O_DIRECTORY`, `linkat`, `fsync`,
`killpg` and `start_new_session` APIs shared by Linux and macOS.
