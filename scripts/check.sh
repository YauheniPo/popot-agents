#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."

mode="${1---fast}"
if (( $# > 1 )); then
  echo "Expected one check mode" >&2
  exit 2
fi
case "$mode" in
  --runtime) exec python3 -m ax_local.preflight --runtime ;;
  --adaptive)
    mode="$(python3 -m scripts.testmon_cache)"
    echo "Adaptive checks selected $mode"
    export TESTMON_DATAFILE=.testmondata.ax
    ;;
  --fast|--affected) ;;
  --full)
    if [[ "${AGENT_TEST_POSTGRES:-}" != 1 || -z "${PGHOST:-}" || -z "${PGDATABASE:-}" ]]; then
      echo "Use an isolated test database with AGENT_TEST_POSTGRES=1, PGHOST and PGDATABASE" >&2
      exit 2
    fi
    ;;
  *) echo "Usage: bash scripts/check.sh [--fast|--adaptive|--affected|--full|--runtime]" >&2; exit 2 ;;
esac

ruff check popot_agents ax_local evals memory scripts --exclude tests
ruff check --select E9,F821,F822,F823 tests ax_local/tests
for prefix in scripts popot_agents/worker/pi; do
  if ! npm ls --prefix "$prefix" --depth=0 --offline >/dev/null; then
    echo "Install dependencies: npm ci --prefix $prefix --omit=optional --ignore-scripts --no-audit --no-fund" >&2
    exit 1
  fi
done
python3 -m mypy
shellcheck --severity=warning compose.sh ax_local/*.sh evals/*.sh memory/*.sh .github/scripts/*.sh scripts/*.sh
scripts/node_modules/.bin/eslint --config scripts/eslint.config.mjs \
  ax_local/*.mjs evals/*.mjs popot_agents/worker/pi/*.mjs tests/*.mjs scripts/*.mjs
python3 -m ax_local.preflight --config

if [[ "$mode" == --affected ]]; then
  exec python3 -m pytest -q --testmon
fi

if [[ "$mode" == --fast ]]; then
  exec python3 -m pytest -q tests/test_work_evidence_receipts.py tests/test_session_outcomes.py \
    tests/test_pi_git_checks.py tests/test_verification_selection.py tests/test_pr_readiness.py tests/test_publication_journal_coverage.py \
    tests/test_run_checks.py::test_run_checks_replaces_shared_cache_only_with_fresh_reports \
    tests/test_agent_reliability.py::AgentReliabilityTests::test_readback_that_evicts_an_earlier_push_receipt_still_reaches_the_model \
    tests/test_agent_reliability.py::AgentReliabilityTests::test_completed_child_result_survives_parent_checkpoint \
    ax_local/tests/test_workflow_cards.py ax_local/tests/test_preflight.py \
    ax_local/tests/test_up.py::UpScriptTests::test_preflight_failure_stops_before_starting_any_service
fi

mkdir -p reports
if python3 -c 'import importlib.util, sys; sys.exit(importlib.util.find_spec("testmon") is None)'; then
  # Capture test dependencies and branch coverage in the same pytest process.
  python3 -m coverage run --source=popot_agents,ax_local,memory,tests,evals,scripts \
    --omit='*/node_modules/*' -m pytest -p scripts.testmon_cache -q --junitxml=reports/python.xml
  python3 -m coverage xml --include='popot_agents/*,ax_local/*,memory/*' --omit='*/tests/*'
else
  python3 -m coverage run -m pytest -q --junitxml=reports/python.xml
  python3 -m coverage xml
fi
python3 -m evals.incidents --output reports/incidents/report.json
node --test --experimental-test-coverage --test-coverage-exclude='tests/**' \
  --test-reporter=spec --test-reporter-destination=stdout \
  --test-reporter=junit --test-reporter-destination=reports/node.xml \
  --test-reporter=lcov --test-reporter-destination=reports/graph.lcov tests/*.mjs
