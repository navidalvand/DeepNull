# Progress

## P01 Foundation, hardened hosted gate passed

- Private GitHub repository verified. `main` is stable and has not been promoted past unchecked code. `dev` contains the foundation plus the source registry and archive parsers. New pushes are attributed to the owner's GitHub account.
- Full hosted Docker functional checks, secret history, real PostgreSQL, dependency audit and coverage passed on previous images. The Bookworm image gate identified upstream vulnerabilities; the patched Ubuntu Noble and nonroot PostgreSQL Alpine candidate images then passed local artifact preflights, without waivers. The final hardened images passed the hosted four-image check. The newer integrated code checkpoint requires its own CI before main promotion.
- Python 3.12.16 locked full imports, clean remote clone, fixture/read separation, private API, Compose, and offline dashboard are implemented. The worker deliberately remains idle when no real source is admitted.

## P02 independent work, verified locally

- Source policies, offline evidence, opt-in anonymous diagnostic, three archive parsers, read-only backfill preview, and a transactionally safeguarded historical writer are implemented.
- Last integrated local check: 191 passed, zero skipped, 88.76% combined coverage. Checkpoint branch: `work/p02-verified`.
- Authentic 60-minute data admission remains blocked on historical availability, lawful source rights, and aligned observations. No data capture, paid service, or signals were enabled. Apply/resume is implemented against an admitted, hashed file and verified with disposable synthetic-only PostgreSQL. Admitted live adapters and capture remain incomplete.
- Next: verify current hardened hosted CI and promote only its passing commit; then land the independently verified P02 branch on dev and run the full hosted suite. Continue executable P02/P03 work with fixture/data-rights constraints.

Astra 6.2 Ultra was used for isolated engineering and review agents. See the [verification report](verification-report.md) for what was actually executed and the [ledger](task-ledger.md) for open requirements.

P03 fixture-only development has started: causal market feature snapshots are implemented and tested; calendar/labels and immutable artifacts are being integrated. Authentic G2/G3 release evidence is still blocked.
