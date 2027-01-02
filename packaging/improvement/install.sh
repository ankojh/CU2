#!/usr/bin/env bash
# Dry-run installer reference for CU2 recurring improvement loop templates.
# This script NEVER installs services, touches SSH keys, or modifies live logs.
set -euo pipefail

cat <<'EOF'
CU2 Improvement Loop — Manual Deployment Commands (dry-run only)
================================================================

1. Mac mini receiver (authorized_keys)
   - Ensure owner-only dirs:
       mkdir -p -m 0700 "$HOME/.local/share/cu2-improvement/inbox"
       mkdir -p -m 0700 "$HOME/.local/share/cu2-improvement/digest"
   - Copy scripts/improvement_receiver.py + src/deskagent/improvement/{__init__,schema,receiver}.py
     into an installed dir separate from the dedicated Git clone (~/.local/share/cu2-improvement/source)
     accessible to a standalone Python 3.12 interpreter.
   - Add one unique per-host key line from packaging/improvement/ssh/authorized_keys.example
     to ~/.ssh/authorized_keys (mode 0600), replacing placeholders and fixing --host bmbp.

2. Mac mini scheduler (systemd user timer + path trigger, Linux mini)
   - Copy templates to ~/.config/systemd/user/:
       mkdir -p "$HOME/.config/systemd/user"
       cp packaging/improvement/systemd/deskagent-improvement.service "$HOME/.config/systemd/user/"
       cp packaging/improvement/systemd/deskagent-improvement.timer "$HOME/.config/systemd/user/"
       cp packaging/improvement/systemd/deskagent-improvement.path "$HOME/.config/systemd/user/"
   - Verify python3.12 path and dedicated repo clone path in the .service file.
   - Enable timer and path unit:
       systemctl --user daemon-reload
       systemctl --user enable --now deskagent-improvement.timer deskagent-improvement.path
   - Inspect status:
       systemctl --user status deskagent-improvement.timer deskagent-improvement.path
       journalctl --user -u deskagent-improvement.service -n 50

3. BMBP sender (macOS LaunchAgent)
   - Generate a dedicated keypair ONLY for bmbp telemetry ingest:
       ssh-keygen -t ed25519 -N "" -f "/Users/ankojh/.config/cu2-improvement/id_ed25519_cu2_ingest_bmbp" -C "bmbp-cu2-telemetry"
   - Pin the mini host key into /Users/ankojh/.config/cu2-improvement/known_hosts (mode 0600)
     after out-of-band fingerprint verification.
   - Copy packaging/improvement/ssh/config.bmbp.example to /Users/ankojh/.config/cu2-improvement/ssh_config (mode 0600)
     and fill in HostName / User.
   - Ensure separate sender state dir (mode 0700):
       mkdir -p -m 0700 "$HOME/Library/Application Support/DeskAgent/improvement-sender-state"
   - Copy packaging/improvement/launchd/com.deskagent.improvement.sender.plist to
     ~/Library/LaunchAgents/, replace placeholders, and load:
       launchctl bootstrap "gui/$(id -u)" "$HOME/Library/LaunchAgents/com.deskagent.improvement.sender.plist"

4. Pause / disable / remove / revoke
   - Pause mini loop cleanly (persistent flag + sentinel):
       PYTHONPATH=src python3.12 -m deskagent.improvement.cli disable
   - Re-enable mini loop:
       PYTHONPATH=src python3.12 -m deskagent.improvement.cli enable
   - Stop mini timer and path unit:
       systemctl --user disable --now deskagent-improvement.timer deskagent-improvement.path
   - Stop BMBP sender:
       launchctl bootout "gui/$(id -u)/com.deskagent.improvement.sender"
   - Revoke a host:
       Remove that host's line from ~/.ssh/authorized_keys on the mini.
EOF
