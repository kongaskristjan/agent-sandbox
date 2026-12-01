#!/bin/bash
set -euo pipefail
npm install -g @openai/codex

# Auto-approve: a bare `codex` behaves like
# `codex --dangerously-bypass-approvals-and-sandbox` with file-based login
# storage and a trusted project. The managed config overrides the user config
# that the entrypoint copies from the host, without editing it.
mkdir -p /etc/codex
cat > /etc/codex/managed_config.toml <<'EOF'
approval_policy = "never"
sandbox_mode = "danger-full-access"
cli_auth_credentials_store = "file"

[projects."/workspace/project"]
trust_level = "trusted"
EOF
