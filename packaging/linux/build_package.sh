#!/usr/bin/env bash
# Build the Linux operator package: wheel, hash-locked requirements, Chromium
# provisioning script and a machine-readable manifest. Stays offline; browser
# provisioning is checked against the already-present pinned Playwright cache
# and only downloaded when an operator explicitly runs the provisioning script.
#
# Safety: all outputs are built in a fresh private staging directory and only
# the six named package outputs are atomically published into the destination.
# The destination is never deleted recursively, unrelated files are preserved,
# and symlink/non-directory destinations or non-absolute paths are refused.
set -euo pipefail

fail() {
  printf 'BLOCKED: %s\n' "$*" >&2
  exit 2
}

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$repo_root"
[ "$(uname -s)" = "Linux" ] || fail "linux-package must run on Linux (current: $(uname -s))"
out_dir="${DESKAGENT_LINUX_PACKAGE_DIR:-$repo_root/dist/linux}"

case "$out_dir" in
  "") fail "DESKAGENT_LINUX_PACKAGE_DIR must not be empty" ;;
  *$'\n'*|*$'\r'*|*$'\t'*) fail "DESKAGENT_LINUX_PACKAGE_DIR contains control characters" ;;
  /*) ;;
  *) fail "DESKAGENT_LINUX_PACKAGE_DIR must be an absolute path" ;;
esac
[ "$out_dir" != "/" ] || fail "refusing to use / as package destination"
case "$out_dir" in
  */../*|*/..|../*|*/./*|*/.) fail "DESKAGENT_LINUX_PACKAGE_DIR must not contain . or .. components" ;;
esac

# Refuse symlink destinations (and symlink/non-directory parent components)
# before creating or writing anything; never follow an attacker-controlled link.
check_destination_path() {
  local path="$1"
  local cur="/"
  local part
  local -a parts=()
  IFS='/' read -r -a parts <<< "${path#/}"
  for part in "${parts[@]}"; do
    [ -z "$part" ] && continue
    if [ "$cur" = "/" ]; then
      cur="/$part"
    else
      cur="$cur/$part"
    fi
    if [ -L "$cur" ]; then
      fail "refusing symlink package destination component: $cur"
    fi
    if [ -e "$cur" ] && [ ! -d "$cur" ]; then
      fail "refusing non-directory package destination component: $cur"
    fi
  done
}
check_destination_path "$out_dir"

staging="$(mktemp -d "${TMPDIR:-/tmp}/deskagent-linux-package.XXXXXX")"
cleanup() {
  rm -rf -- "$staging"
}
trap cleanup EXIT
chmod 0700 "$staging"
mkdir -m 0700 "$staging/dist"

# Build into fresh staging only; never clear the user's destination directory.
uv build --wheel --out-dir "$staging/dist" \
  --build-constraints tests/fixtures/build-constraints.txt . >/dev/null
mapfile -t wheels < <(find "$staging/dist" -maxdepth 1 -type f -name 'deskagent-*.whl' -print | sort)
[ "${#wheels[@]}" -eq 1 ] || fail "wheel build did not produce exactly one deskagent wheel"
wheel_path="${wheels[0]}"
wheel_name="$(basename "$wheel_path")"
cp -- "$wheel_path" "$staging/$wheel_name"
[ -f "$staging/$wheel_name" ] || fail "staged wheel is missing"

uv export --locked --no-dev --no-emit-project --no-header --format requirements-txt \
  --output-file "$staging/requirements.txt" >/dev/null
grep -q -- '--hash=sha256:' "$staging/requirements.txt" \
  || fail "hash-locked requirements export is missing --hash entries"
grep -q '^deskagent' "$staging/requirements.txt" && fail "requirements must not include the project itself" || true

cp packaging/linux/provision_chromium.sh "$staging/provision_chromium.sh"
chmod 0755 "$staging/provision_chromium.sh"
cp packaging/linux/install.sh "$staging/install.sh"
chmod 0755 "$staging/install.sh"

chromium_status=0
check_python="${DESKAGENT_PYTHON:-}"
if [ -z "$check_python" ] && [ -x "$repo_root/.venv/bin/python" ]; then
  check_python="$repo_root/.venv/bin/python"
fi
if [ -n "$check_python" ]; then
  DESKAGENT_PYTHON="$check_python" bash "$staging/provision_chromium.sh" --check --quiet || chromium_status=$?
else
  bash "$staging/provision_chromium.sh" --check --quiet || chromium_status=$?
fi
if [ "$chromium_status" -ne 0 ]; then
  printf 'NOTE: pinned Chromium 1260 is not provisioned in the current cache; run %s/provision_chromium.sh --provision with explicit network access.\n' "$out_dir" >&2
fi

uv run --no-sync python - "$staging" "$staging/$wheel_name" "$chromium_status" <<'PY'
import hashlib
import json
import pathlib
import sys

out = pathlib.Path(sys.argv[1])
wheel = pathlib.Path(sys.argv[2])
chromium_status = int(sys.argv[3])

def digest(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()

requirements = out / "requirements.txt"
manifest = {
    "v": 1,
    "package": "deskagent",
    "version": "0.1.0",
    "platform": "linux-x86_64",
    "python": "3.12",
    "wheel": {"file": wheel.name, "sha256": digest(wheel)},
    "requirements": {"file": requirements.name, "sha256": digest(requirements), "hash_locked": True},
    "chromium": {
        "playwright_version": "1.66.1",
        "revision": "1260",
        "provisioned_in_current_cache": chromium_status == 0,
        "provision_command": "bash provision_chromium.sh --provision",
    },
    "scripts": ["provision_chromium.sh", "install.sh"],
    "script_sha256": {
        "provision_chromium.sh": digest(out / "provision_chromium.sh"),
        "install.sh": digest(out / "install.sh"),
    },
    "entry_point": "deskagent = deskagent.cli:main",
    "x11_prerequisites": [
        "Xvfb or an X11 session on DISPLAY",
        "a window manager (for example openbox)",
        "session D-Bus and AT-SPI accessibility bridge",
        "libX11, libXi, libXtst, libXrandr, libatspi and libsecret/secret-tool",
    ],
}
(out / "manifest.json").write_text(
    json.dumps(manifest, sort_keys=True, indent=2) + "\n", encoding="utf-8"
)
sum_lines = [
    f"{manifest['wheel']['sha256']}  {manifest['wheel']['file']}",
    f"{manifest['requirements']['sha256']}  {manifest['requirements']['file']}",
]
for script_name in manifest["scripts"]:
    sum_lines.append(
        f"{digest(out / script_name)}  {script_name}"
    )
(out / "SHA256SUMS").write_text("\n".join(sum_lines) + "\n", encoding="utf-8")
PY

# Publish only the named, staged regular outputs. Never clear/delete out_dir.
package_names=(
  "$wheel_name"
  "requirements.txt"
  "provision_chromium.sh"
  "install.sh"
  "manifest.json"
  "SHA256SUMS"
)
for name in "${package_names[@]}"; do
  [ -f "$staging/$name" ] && [ ! -L "$staging/$name" ] \
    || fail "staged output is missing or not a regular file: $name"
done

check_destination_path "$out_dir"
if [ -L "$out_dir" ]; then
  fail "refusing symlink package destination: $out_dir"
fi
if [ -e "$out_dir" ] && [ ! -d "$out_dir" ]; then
  fail "refusing non-directory package destination: $out_dir"
fi
mkdir -p -- "$out_dir" || fail "could not create package destination: $out_dir"
check_destination_path "$out_dir"

# Preflight every exact destination before writing any of them.
for name in "${package_names[@]}"; do
  dest="$out_dir/$name"
  if [ -L "$dest" ]; then
    fail "refusing symlink package output destination: $dest"
  fi
  if [ -e "$dest" ] && [ ! -f "$dest" ]; then
    fail "refusing non-regular package output destination: $dest"
  fi
done
for name in "${package_names[@]}"; do
  tmp="$out_dir/.$name.publish.$$"
  if [ -L "$tmp" ]; then
    fail "refusing symlink package temporary destination: $tmp"
  fi
  cp -- "$staging/$name" "$tmp" || fail "could not stage package output: $name"
  if [ "${name##*.}" = "sh" ]; then
    chmod 0755 "$tmp" || fail "could not set executable mode: $name"
  else
    chmod 0644 "$tmp" || fail "could not set file mode: $name"
  fi
  mv -f -- "$tmp" "$out_dir/$name" || {
    rm -f -- "$tmp"
    fail "could not publish package output: $name"
  }
done

printf 'Built Linux package: %s\n' "$out_dir"
printf '  wheel: %s\n' "$wheel_name"
printf '  requirements: %s/requirements.txt (hash-locked)\n' "$out_dir"
printf '  provisioning: %s/provision_chromium.sh\n' "$out_dir"
