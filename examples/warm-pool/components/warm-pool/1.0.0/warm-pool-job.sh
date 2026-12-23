#!/bin/bash
# One job in a worker, run over SSH as the unprivileged user `job`: stdin is the model token on its first line, then
# the prompt; stdout is the answer. The token is only ever in this process's and Claude Code's environment, never in an
# argument or a file. That hides it from nobody inside the worker: the job runs as the same user, so it can read it.
# bypassPermissions: Claude Code runs any command the job asks for without a prompt, which is what the VM is for.
# Never --bare, which doesn't read CLAUDE_CODE_OAUTH_TOKEN.
set -euo pipefail
IFS= read -r CLAUDE_CODE_OAUTH_TOKEN
export CLAUDE_CODE_OAUTH_TOKEN DISABLE_UPDATES=1
mkdir -p ~/work
cd ~/work
exec claude -p --permission-mode bypassPermissions --no-session-persistence
