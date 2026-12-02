#!/bin/bash
# Antigravity CLI: a standalone native binary, installed where dev can run it
# but not write, so it does not update itself (use `agent-sandbox --update`).
set -euo pipefail
curl -fsSL https://antigravity.google/cli/install.sh | bash -s -- --dir /usr/local/bin

# Auto-approve: agy has no managed settings that could turn approvals off
# (/etc/antigravity/admin_settings.json only restricts), so the entrypoint
# sets them in the user's settings.json on every start.
