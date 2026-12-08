#!/usr/bin/env bash
# Run from a checkout of Trading-remote, including a linked worktree.
set -euo pipefail
repo_root=$(git rev-parse --show-toplevel)
cd "$repo_root"

case "${1:-}" in
  setup)
    node --version
    if [[ ! -x .venv/bin/python ]]; then
      python3 -m venv --without-pip .venv
    fi
    # A restored or activated venv may lack pip even when its base interpreter has it.
    base_python=$(.venv/bin/python -c 'import sys; print(sys._base_executable)')
    installer=()
    for interpreter in python3 "$base_python"; do
      if "$interpreter" -m pip --python .venv --version >/dev/null 2>&1; then
        installer=("$interpreter" -m pip --python .venv)
        break
      fi
    done
    if (( ${#installer[@]} )); then
      "${installer[@]}" install -r requirements.txt ruff
      "${installer[@]}" check
    elif command -v uv >/dev/null; then
      uv pip install --python .venv/bin/python -r requirements.txt ruff
      uv pip check --python .venv/bin/python
    else
      echo 'Setup requires pip >= 22.3 or uv.' >&2
      exit 1
    fi
    .venv/bin/python --version
    .venv/bin/ruff --version
    ;;
  test)
    if [[ ! -x .venv/bin/python ]]; then
      echo 'First run bash scripts/codex-dev.sh setup.' >&2
      exit 1
    fi
    # These files are loaded at import time even when the process has a clean environment.
    for config in .env tradingbot.env ALPACA_KEYS.env /etc/secrets/{tradingbot,alpaca_keys}.env; do
      if [[ -e "$config" ]]; then
        echo 'Use a development checkout without mounted or local broker configuration files.' >&2
        exit 1
      fi
    done
    scratch=$(mktemp -d)
    trap 'rm -rf -- "$scratch"' EXIT
    mkdir -p "$scratch/home" "$scratch/state"
    run() {
      env -i PATH="$PWD/.venv/bin:$PATH" HOME="$scratch/home" LANG=C.UTF-8 \
        TRADINGBOT_STATE_DIR="$scratch/state" ALPACA_PAPER=true TRADINGBOT_PAPER_ONLY=true \
        SAXO_SIM_ENABLED=false PYTHONDONTWRITEBYTECODE=1 "$@"
    }
    run python -X pycache_prefix="$scratch/pycache" -m compileall -q -x '/(\.git|\.venv)/' .
    # Fatal diagnostics on the same modules as .github/workflows/stability.yml.
    run ruff check --no-cache --select E9,F63,F7,F82 \
      corporate_backoff.py saxo_sim.py runtime_audit.py trading_bot.py alpaca_v49.py \
      intelligence_engine.py control_server.py market_chart.py market_chart_cache.py \
      market_discovery.py market_discovery_integration.py resource_policy.py cloud_app.py \
      onedrive_backup.py google_drive_rclone.py saxo_oauth.py saxo_oauth_flow_test.py v414_test.py
    run python -m unittest discover -s tests
    run python -m unittest saxo_oauth_test saxo_oauth_flow_test onedrive_backup_test v414_test export_memory_test
    run python v442_test.py
    run python safety_test.py
    run node --check static/paper-research.js
    for suite in ./*_test.js; do
      run node "$suite"
    done
    ;;
  *)
    echo 'Usage: bash scripts/codex-dev.sh {setup|test}' >&2
    exit 2
    ;;
esac
