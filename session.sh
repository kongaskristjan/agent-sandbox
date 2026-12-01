#!/bin/bash
# Runs as dev, as the container's main process: starts the tmux session and
# stays alive until it ends, so the sandbox outlives terminals that detach
# and stops when the last window exits. The first window prints a hint above
# its prompt.

if [ "${1:-}" = hint ]; then
    agents="${SANDBOX_AGENTS:-}"
    cat <<EOF
agent-sandbox: your project is mounted at /workspace/project.
Agents: ${agents// /, } (run one by name; approvals are already off).
Ctrl-b d detaches and leaves everything running; Ctrl-b c opens a window.
Exiting the last window stops the sandbox.

EOF
    exec bash
fi

tmux new-session -d -s main -c /workspace/project "$0 hint"
# `docker stop` ends the session instead of waiting to be killed.
trap 'tmux kill-server 2>/dev/null' TERM INT
while tmux has-session 2>/dev/null; do
    sleep 1
done
