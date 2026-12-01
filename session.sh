#!/bin/bash
# Runs as dev: the tmux session every sandbox boots into. Its first window
# prints a hint above the prompt; the sandbox ends with the session.

if [ "${1:-}" = hint ]; then
    agents="${SANDBOX_AGENTS:-}"
    cat <<EOF
agent-sandbox: your project is mounted at /workspace/project.
Agents: ${agents// /, } (run one by name; approvals are already off).
Ctrl-b c opens another window. Exiting the last window stops the sandbox.

EOF
    exec bash
fi

exec tmux new-session -s main -c /workspace/project "$0 hint"
