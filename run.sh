#!/usr/bin/env zsh
# DoubleNaught task runner. The machinery lives in ForgeTools/forge-run.zsh; this
# file is DN's configuration and its few project-specific hooks.
#
# DN needs SegForge's backend too: `up` also starts it (SegForge's own run.sh,
# backend only), `dn` stops it (never its app), `status` reports it.
#
# Ports: DoubleNaught 8400 (override DOUBLE_TOUCH_PORT), SegForge 8401, Whetstone 8402.
# Extra over the shared commands:  up --no-sf
set -e

FORGE_ROOT="${0:A:h}"
FORGE_PROG="${0:t}"
FORGE_NAME=DoubleNaught
FORGE_SLUG=dn
FORGE_LABEL=com.populi.dn-backend
FORGE_PORT="${DOUBLE_TOUCH_PORT:-8400}"
FORGE_BE_DIR="$FORGE_ROOT/backend"
FORGE_BE_CMD=("$FORGE_ROOT/backend/.venv/bin/python" -m double_touch)
FORGE_FE_DIR="$FORGE_ROOT/frontend"
FORGE_FE_DEFINES=(--dart-define=DN_STORAGE_DIR="$FORGE_ROOT/storage")
FORGE_HEALTH_TIMEOUT=60
FORGE_COMPANIONS=("${FORGE_ROOT:h}/SegForge")

# D4M.jl is reached through juliacall, which must find julia and DN's project.
JULIA_EXE="$(command -v julia 2>/dev/null || true)"
FORGE_BE_ENV=(
  DOUBLE_TOUCH_PORT "$FORGE_PORT"
  PYTHON_JULIACALL_EXE "$JULIA_EXE"
  JULIA_PROJECT "$FORGE_ROOT"
  PYTHON_JULIACALL_PROJECT "$FORGE_ROOT"
)

forge_hook_prepare() {
  if [[ ! -x "$FORGE_ROOT/backend/.venv/bin/python" ]]; then
    print -u2 "backend/.venv not found. Create it with:"
    print -u2 "  python3 -m venv backend/.venv"
    print -u2 "  backend/.venv/bin/pip install -e 'backend[dev]'"
    exit 1
  fi
  [[ -n "$JULIA_EXE" ]] || print -u2 "Warning: no julia on PATH; PYTHON_JULIACALL_EXE will be empty."
}

# Foreground BE and `all`: the same Julia settings the launchd agent bakes in.
forge_hook_be_env() {
  export DOUBLE_TOUCH_PORT="$FORGE_PORT"
  export PYTHON_JULIACALL_EXE="$JULIA_EXE"
  export JULIA_PROJECT="$FORGE_ROOT"
  export PYTHON_JULIACALL_PROJECT="$FORGE_ROOT"
}

# up --no-sf: DN's backend only.
forge_hook_up_arg() {
  [[ "$1" == --no-sf ]] || return 1
  FORGE_COMPANIONS=()
}

source "${FORGETOOLS:-${FORGE_ROOT:h}/ForgeTools}/forge-run.zsh"
forge_main "$@"
