#!/usr/bin/env bash
# Create (once) the self-signed local code-signing identity used for DeskAgent
# development builds. It lives in its own keychain file with a generated
# password kept beside it (0600). Safe to run twice. Never touches the login
# keychain, any other app's identity, or system trust settings.
set -euo pipefail
umask 077

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=dev_sign_lib.sh
source "$script_dir/dev_sign_lib.sh"

identity="$dev_identity_name"
support_dir="$dev_support_dir"
signing_dir="$dev_signing_dir"
keychain="$dev_keychain"
password_file="$dev_password_file"

fail() {
  printf 'dev_identity.sh: %s\n' "$*" >&2
  exit 1
}

has_identity() {
  local listing
  if ! listing="$(run_security 10 security find-identity -p codesigning "$keychain")"; then
    return 2
  fi
  printf '%s\n' "$listing" | grep -F "\"$identity\"" >/dev/null
}

mkdir -p "$signing_dir"
chmod 0700 "$signing_dir"

openssl_bin="$(command -v openssl || true)"
[ -n "$openssl_bin" ] || fail "openssl is required"

# If our keychain already exists it is never deleted. Unlock it with the
# stored password; if it cannot be unlocked, stop with an error.
keychain_exists=0
if [ -e "$keychain" ]; then
  keychain_exists=1
  [ -f "$password_file" ] || fail "keychain exists but $password_file is missing; not touching it"
  pw="$(cat "$password_file")"
  [ -n "$pw" ] || fail "the signing password file is empty; not touching the keychain"
  run_security 10 security unlock-keychain -p "$pw" "$keychain" \
    || fail "could not unlock the existing signing keychain; not touching it"
  identity_status=0
  has_identity || identity_status=$?
  if [ "$identity_status" -eq 0 ]; then
    printf 'Signing identity %s already present in %s\n' "$identity" "$keychain"
    exit 0
  fi
  if [ "$identity_status" -ne 1 ]; then
    fail "could not list identities in the existing signing keychain; not touching it"
  fi
fi

if [ ! -f "$password_file" ]; then
  "$openssl_bin" rand -hex 24 > "$password_file"
  chmod 0600 "$password_file"
fi
pw="$(cat "$password_file")"
[ -n "$pw" ] || fail "empty signing password"

tmp="$(mktemp -d "${TMPDIR:-/tmp}/deskagent-identity.XXXXXX")"
cleanup() { rm -rf "$tmp"; }
trap cleanup EXIT
chmod 0700 "$tmp"

cat > "$tmp/req.cnf" <<'EOF'
[ req ]
distinguished_name = dn
x509_extensions = v3_codesign
prompt = no

[ dn ]
CN = DeskAgent Local Signing

[ v3_codesign ]
basicConstraints = critical, CA:false
keyUsage = critical, digitalSignature
extendedKeyUsage = codeSigning
subjectKeyIdentifier = hash
EOF

if ! "$openssl_bin" req -x509 -newkey rsa:2048 -nodes -sha256 -days 3650 \
  -keyout "$tmp/key.pem" -out "$tmp/cert.pem" -config "$tmp/req.cnf" >"$tmp/req.log" 2>&1; then
  cat "$tmp/req.log" >&2
  fail "failed to create the self-signed certificate"
fi

if [ "$keychain_exists" -eq 0 ]; then
  run_security 10 security create-keychain -p "$pw" "$keychain" >/dev/null \
    || fail "failed to create the signing keychain"
fi
run_security 10 security unlock-keychain -p "$pw" "$keychain" \
  || fail "failed to unlock the signing keychain"

# OpenSSL 3+ needs -legacy for the PKCS#12 algorithms macOS imports cleanly.
p12_flags=""
if "$openssl_bin" pkcs12 -export -help 2>&1 | grep -q -- '-legacy'; then
  p12_flags="-legacy"
fi
# Keep the passphrase in files rather than on openssl's command line.
printf '%s' "$pw" > "$tmp/pass"
if ! "$openssl_bin" pkcs12 -export $p12_flags -inkey "$tmp/key.pem" -in "$tmp/cert.pem" \
  -out "$tmp/id.p12" -name "$identity" -passout "file:$tmp/pass" >"$tmp/p12.log" 2>&1; then
  cat "$tmp/p12.log" >&2
  fail "failed to export the signing identity"
fi

run_security 15 security import "$tmp/id.p12" -k "$keychain" -P "$pw" -T /usr/bin/codesign >/dev/null \
  || fail "failed to import the signing identity"
run_security 15 security set-key-partition-list -S apple-tool:,apple:,codesign: -s -k "$pw" "$keychain" \
  || fail "failed to set the key partition list"

if ! has_identity; then
  fail "the signing identity was not created"
fi

chmod 0600 "$keychain"
chmod 0700 "$signing_dir"
printf 'Created %s in %s\n' "$identity" "$keychain"
