#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
PYTHONPATH=. python -m pytest -q -c /dev/null -p no:cacheprovider \
  tests/test_six_university_golden_regression.py \
  tests/test_stage1_unified_pipeline.py \
  tests/test_stage2_latest_year_and_eligibility.py \
  tests/test_stage3_agnostic_extractors_and_autoconfig.py \
  tests/test_application_eligibility_policy.py
