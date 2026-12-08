# Codex Cloud for PAPER/SIM development

Select `aikongen2026/Trading-remote` in the Codex environment settings. Start development on a separate branch. The setup and test entry points are on `codex/cloud-paper-sim-dev`. Runtime code comes from `main`. The [project knowledge index](https://github.com/aikongen2026/Trading-remote/blob/project-knowledge/docs/project-knowledge/README.md) is on `project-knowledge`.

## Setup and maintenance

From the checkout, run the same command for initial setup and maintenance after a cached environment resumes.

```sh
bash scripts/codex-dev.sh setup
```

The Linux environment needs Python 3.12 or 3.13, pip 22.3+ or uv, Bash, Git and Node.js. The script installs the checkout's `requirements.txt` and the Ruff tool used by CI into `.venv`. The JavaScript tests use Node.js built-ins and local modules. Use the existing package-manager network preset for setup. Leave broker credentials, secret files and deploy hooks unconfigured.

For environments checking out a revision that lacks the script, the setup field can load it from the development branch while installing dependencies from the checkout being tested.

```bash
set -eu
helper=$(mktemp)
trap 'rm -f -- "$helper"' EXIT
git fetch --no-tags origin refs/heads/codex/cloud-paper-sim-dev
git show FETCH_HEAD:scripts/codex-dev.sh > "$helper"
bash "$helper" setup
install -m 0644 "$helper" .venv/codex-dev.sh
```

## Test and review

```sh
bash scripts/codex-dev.sh test
```

For a branch using the fallback setup above, run `bash .venv/codex-dev.sh test`. The cached helper works with agent networking disabled.

The test command gives each run a temporary home and state directory, sets the PAPER guards, and disables the Saxo client. It checks Python syntax and the CI lint rules, then runs unittest discovery, the top-level regression suites used by CI, the execution-guard checks and the JavaScript suites. PowerShell-dependent tests can skip on Linux. Check the diff and the branch's GitHub Actions before any merge.

When configuring the GitHub integration, verify that its selected environment points to this repository and that the connector can push a development branch. Check Legacy separately in the workspace's Codex settings. Save or publish the environment there and start a fresh task to verify that the saved setup runs.
