#!/bin/bash
# Standalone native binary, copied to /usr/local/bin so dev can run it.
set -euo pipefail
curl -fsSL https://opencode.ai/install | bash
cp /root/.opencode/bin/opencode /usr/local/bin/opencode

# Auto-approve: a bare `opencode` never asks, like `opencode --auto`. These
# are the permissions opencode asks for by default; the managed config is
# merged over the user's, so their own deny and ask rules still apply.
mkdir -p /etc/opencode
cat > /etc/opencode/opencode.json <<'EOF'
{
  "permission": {
    "doom_loop": "allow",
    "external_directory": "allow",
    "read": {"*.env": "allow", "*.env.*": "allow"}
  }
}
EOF
