# DN-012 / DN-015 independent split contribution

Status: REVIEW (partial contribution only). G3 and G4 remain blocked.

- Base: a6489e9fc901f3efa3685939e59914d272a80aee.
- Requirements: F11; V3 sections 7.3, 14.2 (T05–T09, T20–T23) and V2 phases P03/P04.
- Implementation: src/deepnull/training/splits.py; tests/unit/test_chronological_splits.py.
- Local command: PYTHONPATH=src python -m pytest -q tests/unit/test_chronological_splits.py
- Local Python: 3.13.5 (not the locked 3.12 project runtime). Result: 10 passed, exit 0.
- Tested git blob IDs: 9ad67783342c6024edbddc639a1e0c7df61a1f9e and 399fd77a3e559e8f0d9e6aea807ab9c09806311d.
- Scope: isolated pure module; no market data, no model performance claims. Explicit cutoffs, strict 60-minute horizon, matching-tolerance purge, expanding chronological folds, separate calibration and final holdout indices.
- Review: boundary equality is excluded conservatively. Future appends cannot alter earlier partition indices. Input must already be eligible and deduplicated. Actual label availability including delayed outcomes, frozen dataset/split hashes, artifact persistence, one-time holdout access control, and model integration remain outstanding. This helper alone does not establish leakage freedom.
- Blockers: direct git clone fails DNS in this sandbox; Docker/PostgreSQL and locked environment unavailable. GitHub API used for isolated commit. Full suite, lint, type-check and CI not certified.
- Next: review against active dev, integrate with dataset manifests and label availability, run locked 3.12 checks and CI, update central task ledger after review. Do not mark DN-012 or DN-015 DONE.
- No changes to publication mode, paid access, or shared execution-state documents; active parallel implementation owns those files.
