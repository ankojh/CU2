#!/usr/bin/env bash
# Build the arm64 DeskAgent.app bundle with bundled arm64 Python 3.12 worker,
# locked Python core, pinned browser assets and licenses.
# Fails safely (exit 2) when any required macOS build prerequisite is absent.
set -euo pipefail

fail() {
  printf 'BLOCKED: %s\n' "$*" >&2
  exit 2
}

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$repo_root"

[ "$(uname -s)" = "Darwin" ] || fail "build_app.sh must run on macOS (current: $(uname -s))"
[ "$(uname -m)" = "arm64" ] || fail "release build requires Apple silicon arm64"
command -v xcodebuild >/dev/null 2>&1 || fail "xcodebuild is required (install Xcode)"
command -v uv >/dev/null 2>&1 || fail "uv is required"
command -v lipo >/dev/null 2>&1 || fail "lipo is required"
os_major="$(sw_vers -productVersion | cut -d. -f1)"
[ "$os_major" -ge 14 ] || fail "macOS 14 or newer is required (found $(sw_vers -productVersion))"

python_root="${DESKAGENT_MACOS_PYTHON_ROOT:-}"
[ -n "$python_root" ] || fail "set DESKAGENT_MACOS_PYTHON_ROOT to an arm64 Python 3.12 distribution (bin/python3.12 + stdlib)"
[ -x "$python_root/bin/python3.12" ] || fail "DESKAGENT_MACOS_PYTHON_ROOT/bin/python3.12 is missing"
archs="$(lipo -archs "$python_root/bin/python3.12" 2>/dev/null || true)"
case " $archs " in
  *" arm64 "*) ;;
  *) fail "bundled Python 3.12 is not arm64 (lipo: $archs)" ;;
esac
"$python_root/bin/python3.12" -c 'import sys; assert sys.version_info[:2] == (3, 12), sys.version' \
  || fail "bundled Python must be exactly 3.12"

browsers_dir="${DESKAGENT_PLAYWRIGHT_BROWSERS:-}"
[ -n "$browsers_dir" ] || fail "set DESKAGENT_PLAYWRIGHT_BROWSERS to the pinned Playwright Chromium assets directory"
[ -d "$browsers_dir" ] || fail "Playwright browser assets directory does not exist: $browsers_dir"
[ -d "$browsers_dir/chromium-1260" ] || fail "pinned Playwright Chromium revision 1260 is missing from $browsers_dir"
[ -d "$browsers_dir/chromium_headless_shell-1260" ] || fail "pinned Playwright Chromium headless shell revision 1260 is missing from $browsers_dir"
[ -f packaging/macos/licenses/CuaDriver-LICENSE.txt ] || fail "Cua Driver license file is missing"
[ -f packaging/macos/licenses/CuaDriver-THIRD_PARTY_NOTICES.md ] || fail "Cua Driver third-party notices are missing"

configuration="${CONFIGURATION:-Release}"
build_root="${DESKAGENT_MACOS_BUILD_DIR:-$repo_root/build/macos}"
derived="$build_root/DerivedData"
products="$build_root/products"
rm -rf "$products"
mkdir -p "$products"

xcodebuild \
  -project mac/DeskAgent.xcodeproj \
  -scheme DeskAgent \
  -configuration "$configuration" \
  -derivedDataPath "$derived" \
  -destination 'platform=macOS,arch=arm64' \
  CONFIGURATION_BUILD_DIR="$products" \
  CODE_SIGNING_ALLOWED=NO \
  build

app_src="$products/DeskAgent.app"
app_out="$build_root/DeskAgent.app"
[ -d "$app_src" ] || fail "xcodebuild did not produce DeskAgent.app"
rm -rf "$app_out"
ditto "$app_src" "$app_out"

# Stamp clean hex Git source SHA into Info.plist for telemetry revision attribution.
# Skip when git is unavailable, HEAD is unknown, or the worktree is dirty.
if command -v git >/dev/null 2>&1 \
  && git -C "$repo_root" rev-parse --is-inside-work-tree >/dev/null 2>&1 \
  && [ -z "$(git -C "$repo_root" status --porcelain)" ]; then
  source_rev="$(git -C "$repo_root" rev-parse --verify --short=12 HEAD 2>/dev/null || true)"
  if [[ "$source_rev" =~ ^[0-9a-f]{7,40}$ ]]; then
    /usr/libexec/PlistBuddy -c "Delete :DeskAgentSourceRevision" "$app_out/Contents/Info.plist" >/dev/null 2>&1 || true
    /usr/libexec/PlistBuddy -c "Add :DeskAgentSourceRevision string $source_rev" "$app_out/Contents/Info.plist"
  fi
fi

# Bundle the arm64 Python 3.12 runtime, locked core and worker bootstrap.
resources="$app_out/Contents/Resources"
mkdir -p "$resources/python" "$resources/site-packages" "$resources/worker" "$resources/licenses" "$resources/browser"
ditto "$python_root/" "$resources/python/"
cp packaging/macos/worker_entry.py "$resources/worker/worker.py"
cp packaging/macos/licenses/CuaDriver-LICENSE.txt "$resources/licenses/"
cp packaging/macos/licenses/CuaDriver-THIRD_PARTY_NOTICES.md "$resources/licenses/"
cp packaging/macos/licenses/LocalSpeech-NOTICES.txt "$resources/licenses/"
ln -sf python3.12 "$resources/python/bin/python3" 2>/dev/null || true

wheel_tmp="$build_root/wheel"
rm -rf "$wheel_tmp"
mkdir -p "$wheel_tmp/dist"
uv build --wheel --clear --out-dir "$wheel_tmp/dist" --build-constraints tests/fixtures/build-constraints.txt . >/dev/null
uv export --locked --no-dev --no-emit-project --format requirements-txt --output-file "$wheel_tmp/requirements.txt" >/dev/null
uv pip install --python "$resources/python/bin/python3.12" --target "$resources/site-packages" --require-hashes --no-deps -r "$wheel_tmp/requirements.txt" >/dev/null
uv pip install --python "$resources/python/bin/python3.12" --target "$resources/site-packages" --no-deps --offline "$wheel_tmp"/dist/deskagent-*.whl >/dev/null
# Bundle the guarded evaluation harness and native disposable fixture for the
# signed host worker's explicit live-qualification action (never a public CLI).
cp -R bench "$resources/site-packages/bench"
find "$resources/site-packages/bench" -type d -name '__pycache__' -prune -exec rm -rf {} +
# Stage every manifest-pinned input (profiles, prompts, skills, lockfile,
# manifests) and the clean git build identity for installed live evaluation.
PYTHONPATH="$repo_root/src:$repo_root:$resources/site-packages" "$resources/python/bin/python3.12" \
  scripts/stage_macos_bundle.py --destination "$resources/site-packages" \
  || fail "failed to stage frozen build inputs and build identity"
fixture_products="$build_root/fixture-products"
rm -rf "$fixture_products"
mkdir -p "$fixture_products"
xcodebuild \
  -project mac/DeskAgent.xcodeproj \
  -scheme Fixture \
  -configuration Release \
  -derivedDataPath "$derived" \
  -destination 'platform=macOS,arch=arm64' \
  CONFIGURATION_BUILD_DIR="$fixture_products" \
  CODE_SIGNING_ALLOWED=NO \
  build
fixture_src="$fixture_products/DeskAgentFixture.app"
[ -d "$fixture_src" ] || fail "xcodebuild did not produce DeskAgentFixture.app"
mkdir -p "$resources/site-packages/mac/Fixture"
ditto "$fixture_src" "$resources/site-packages/mac/Fixture/DeskAgentFixture.app"
cp mac/Fixture/run_fixture.sh "$resources/site-packages/mac/Fixture/run_fixture.sh"
chmod 0755 "$resources/site-packages/mac/Fixture/run_fixture.sh"
cp pyproject.toml "$wheel_tmp/" >/dev/null 2>&1 || true
# Verify the installed locked Playwright package matches 1.66.1 / Chromium 1260.
"$resources/python/bin/python3.12" - "$resources/site-packages/playwright/driver/package/browsers.json" <<'PY'
import json, pathlib, sys
browsers = json.loads(pathlib.Path(sys.argv[1]).read_text(encoding="utf-8"))
chromium = next(b for b in browsers["browsers"] if b["name"] == "chromium")
assert chromium["revision"] == "1260", chromium
PY
# Playwright Chromium assets and their license files are copied read-only into
# the bundle; the app never downloads browser assets at runtime and the host
# sets PLAYWRIGHT_BROWSERS_PATH to Contents/Resources/browser for the worker.
ditto "$browsers_dir/" "$resources/browser/"
mkdir -p "$resources/licenses/playwright"
for license_file in \
  "$resources/site-packages/playwright/driver/package/LICENSE" \
  "$resources/site-packages/playwright/driver/package/NOTICE"; do
  if [ -f "$license_file" ]; then
    cp "$license_file" "$resources/licenses/playwright/"
  fi
done
if [ -d "$browsers_dir/LICENSE" ]; then
  cp -R "$browsers_dir/LICENSE" "$resources/licenses/playwright/browser-licenses"
fi

# Inspect bundled executables and dylibs: Mach-O files must contain arm64;
# shebang scripts (pip/Playwright shims) are treated separately and rewritten
# to the bundled python3 on PATH rather than passed to lipo.
# Imported Python sources and WebAssembly modules are data, not launchers.
find "$resources/python/lib" "$resources/site-packages" -type f \( -name "*.py" -o -name "*.wasm" \) -perm -111 -exec chmod a-x {} +
script_count=0
macho_count=0
while IFS= read -r -d '' candidate; do
  kind="$(file -b "$candidate" || true)"
  case "$kind" in
    *Mach-O*)
      bin_archs="$(lipo -archs "$candidate" 2>/dev/null || true)"
      case " $bin_archs " in
        *" arm64 "*) macho_count=$((macho_count + 1)) ;;
        *) fail "bundled Mach-O is not arm64: $candidate ($bin_archs)" ;;
      esac
      ;;
    *)
      if [ "$(head -c 2 "$candidate" 2>/dev/null || true)" = "#!" ]; then
        script_count=$((script_count + 1))
        if LC_ALL=C grep -aq 'python' "$candidate"; then
          tmp_script="$(mktemp)"
          { printf '#!/usr/bin/env python3\n'; tail -n +2 "$candidate"; } > "$tmp_script"
          chmod --reference="$candidate" "$tmp_script" 2>/dev/null || chmod 0755 "$tmp_script"
          mv "$tmp_script" "$candidate"
        else
          shebang="$(head -n 1 "$candidate")"
          case "$shebang" in
            "#!/bin/sh"*|"#!/bin/bash"*|"#!/usr/bin/env "*) ;;
            *) fail "unsupported script shebang in bundle: $candidate" ;;
          esac
        fi
      else
        fail "bundled executable is neither Mach-O nor a shebang script: $candidate"
      fi
      ;;
  esac
done < <(find "$app_out/Contents" -type f \( -perm -111 -o -name '*.dylib' -o -name '*.so' \) -print0)
[ "$macho_count" -gt 0 ] || fail "no Mach-O executables were found in the built app bundle"
printf 'Verified %d arm64 Mach-O binaries and %d scripts\n' "$macho_count" "$script_count"

plutil -lint "$app_out/Contents/Info.plist" >/dev/null || fail "built Info.plist is invalid"
printf 'Built %s\n' "$app_out"
