# macOS packaging (ticket 09)

Release scripts for the Apple silicon macOS 14+ DeskAgent host. Run from the
repository root on macOS arm64. Every script fails safely (`exit 2`,
`BLOCKED: ...`) when a prerequisite is missing.

- `build_app.sh` (`make mac-package`)
- `sign_app.sh` (`make mac-sign`)
- `notarize.sh` (`make mac-notarize`)
- `build_dmg.sh` (`make mac-dmg`)
- `verify_release.sh`
- `install.sh` / `uninstall.sh`
- `INSTALL.txt`, `licenses/`, `worker_entry.py`

See `docs/macos.md` for the release flow, environment variables, permission
revocation and local-data removal. Signing/notarization credentials must stay
outside the repository.
