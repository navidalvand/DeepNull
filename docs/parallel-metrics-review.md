# DN-015 offline metric contribution

Status: REVIEW (partial contribution to F08/F11; T20–T23). G4 and G8 remain blocked.
V3 §7.3 and §14.2; V2 phase P04. No live forecasts or trained-model claims.

Implemented in src/deepnull/evaluation/metrics.py: three-class log loss (metric-only epsilon 1e-15), unscaled Brier, confusion matrix, class support, per-class precision/recall, balanced accuracy, macro F1, top-label ECE with reliability counts, tie count and offline selective threshold risk/coverage with explicit denominator. Standard library only, input is validated serialized three-class vectors.

Decisions for review: fixed class ordering UP/FLAT/DOWN; ties use first index for offline classification metrics only and always abstain in threshold sweeps. Undefined class metrics are null, macro scores null if any actual class absent. Decimal spelling defines exact ECE bin and margin boundaries. Coverage here is accepted resolved scores divided by all eligible origins, not actual live signal coverage; actual accepted but unresolved counts need separate ledger integration. The caller must guarantee unique, matched and causally eligible resolved origins.

Verification (local CPython 3.13.5, not locked 3.12):
- PYTHONPATH=src python -m pytest -q tests/unit/test_offline_metrics.py tests/unit/test_chronological_splits.py --cov=deepnull.evaluation.metrics --cov-branch --cov-report=term-missing
- Exit 0: 27 passed (17 metrics, 10 splits); metrics only 106/106 statements and 22/22 branches.
- Separate inline scikit-learn check on six synthetic probability vectors confirmed log loss, macro F1, balanced accuracy, and confusion matrix within 1e-12 or exact. Not a real market benchmark.
- Tested git blobs: metrics 7d7580982d2ca923ab16f5c69a8fa187421680ef; tests a93d5e8af55d384e590a21ab9c1e4284dc1f0c00.

Remaining: align numeric validation and serialization with domain Probabilities; run full locked lint, mypy, integration and CI; add common-origin pairing, per-regime reports, non-overlap selection and session-block bootstrap; persist versioned evaluation manifests and enforce locked holdout access. No task or gate marked DONE or PASS. No edits to active dev or its shared task ledger. Continue in PR #1 until reviewed and verified.

## CI follow-up

PR run 48165827723 failed in Ruff on three RUF007 findings in the earlier split commit. Replaced adjacent zip iteration with pairwise; the validation fold sequence deliberately excludes holdout boundary (`pairwise(times[:-1])`). Re-ran the 27 focused tests: exit 0. Tested fixed split blob 1d5724af51003bb9c006bd083178aed8dda92c3c. Full CI remains pending. Dev run 48165779302 passed static checks, PostgreSQL, smoke and dependency audit but failed in the image scanner; shared DevOps remains owned by the active dev contributor.
