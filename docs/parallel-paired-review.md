# DN-015 paired evaluation review

Status: REVIEW; partial implementation of F08/F11 and T20–T23. G4/G8 not certified.
V3 §7.3, V2 phase P04. No model trained or financial performance inferred.

- Strict comparison on identical origin timestamps, actual labels and preassigned session IDs; mismatches and duplicate origins rejected.
- Deterministic greedy non-overlap of forecast cutoffs with strict 60m + matching tolerance spacing. Real base/target quote interval overlap and session eligibility must still be checked in the upstream cohort builder.
- Paired absolute log-loss improvement = control loss minus candidate loss; whole contiguous session/day blocks sampled with replacement; origin-weighted replicate mean, percentile interval, explicit seed and sample counts. Configurable 10-block screening default is an engineering choice, not a statistical guarantee. Intervals withheld below configured minimum; inter-block dependence and actual power require independent review.
- No silent intersection, label-based subset selection or financial publication.

Local verification on CPython 3.13.5, isolated files (not complete repository):
PYTHONPATH=src python -m pytest -q tests/unit --cov=deepnull.evaluation.paired --cov-branch --cov-report=term-missing
Exit 0: 35 passed (8 new); 101/101 paired module statements and 34/34 branches.
Tested git blobs: paired c2438537a3c60f56684c0d0337a9995a46943c9e; tests 8e339374d1fff13a94126ff58f953f98b0651ae5; metrics 10e042cbf423cdb01ef86c40f2f90af20ee67dc7.
Previous PR CI run 48167100449 reported two formatter differences in metrics.py; applied the displayed diff and reran focused tests. Locked Ruff, mypy, integration and CI remain to be verified.

Concurrency: work only on feat/chronological-split-review, expected parent a17e27f07dee818b3d02dff6bdb543501bbb1119; checked dev tree for collisions. No shared migrations, CI configuration, central state files or dev/main edits. Dev run 48166740326 passed static/integration, deployment smoke and dependency audit; image scan failed after execution. Separate contributor owns DevOps.

Next: review with active Dot, integrate actual causal cohort and artifact manifests; add preregistered baseline controls and independent calibration only if no conflicting file ownership; verify locked checks and CI before merge. No release gate marked PASS.
