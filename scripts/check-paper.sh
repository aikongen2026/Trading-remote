#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."

# trading_bot.py can load these files even when the environment is empty.
for file in .env tradingbot.env ALPACA_KEYS.env /etc/secrets/tradingbot.env /etc/secrets/alpaca_keys.env; do
  if [[ -e "$file" || -L "$file" ]]; then
    echo "Run PAPER checks from a clean checkout without broker secret files." >&2
    exit 1
  fi
done

state="$(mktemp -d)"
trap 'rm -rf -- "$state"' EXIT
env -i PATH="$PATH" TRADINGBOT_STATE_DIR="$state" \
  ALPACA_PAPER=true TRADINGBOT_PAPER_ONLY=true SAXO_SIM_ENABLED=false bash -eu <<'CHECKS'
python -m compileall -q -x '(^|/)(\.git|\.venv)/' .
python -m unittest discover -s tests -v
python -m unittest onedrive_backup_test saxo_oauth_test saxo_oauth_flow_test v414_test export_memory_test -v
python v442_test.py
python safety_test.py
node sw_test.js
node --check static/paper-research.js
ruff check --select E9,F63,F7,F82 corporate_backoff.py saxo_sim.py runtime_audit.py trading_bot.py alpaca_v49.py control_server.py saxo_oauth.py saxo_oauth_flow_test.py v414_test.py
CHECKS
