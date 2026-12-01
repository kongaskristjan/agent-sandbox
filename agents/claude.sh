#!/bin/bash
# Native binary (has built-in audio for voice mode).
set -euo pipefail
curl -fsSL https://claude.ai/install.sh | bash
cp /root/.local/share/claude/versions/* /usr/local/bin/claude

# Auto-approve: a bare `claude` starts in bypass mode without its confirmation
# dialog, like `claude --dangerously-skip-permissions`. Managed settings leave
# the user's own settings in the claude-config volume alone.
mkdir -p /etc/claude-code
cat > /etc/claude-code/managed-settings.json <<'EOF'
{
  "permissions": {"defaultMode": "bypassPermissions"},
  "skipDangerousModePermissionPrompt": true
}
EOF
