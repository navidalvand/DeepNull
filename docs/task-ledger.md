# DeepNull task ledger

Acceptance and dependencies will be refined against V3 as tickets are implemented. Status is separate from the release gate. Evidence carries the real command, output, exit code, and time.

| ID | Phase | Requirements | Dependencies | Acceptance | Status | Paths | Test/command/exit | Commit | Artifacts | Review | Blocker |
|---|---|---|---|---|---|---|---|---|---|---|---|
| DN-001 | P01 | F10–F14 | — | repo, lock, CI and engineering rules; V3 §§14,16 | REVIEW | pyproject.toml, uv.lock, AGENTS.md, Dockerfile, Compose, workflow, Makefile, ADRs | make check: 191 passed/0 skipped; 4 local runtime image preflight scans clean; hosted rebuild pending | 097f46b, f55fb72 | — | Approved local; hosted strict image gate pending | See blockers and verification report
| DN-002 | P01 | F10–F14 | DN-001 | typed domain/time/config; V3 §§14,16 | DONE | src/deepnull/{domain,clock.py,config.py}; tests/unit,property | make check: strict mypy/ruff exit 0; three critical module gates PASS | 12dd9c6, ecc1185 | — | Independent read-only review; fixes verified | —
| DN-003 | P01 | F10–F14 | DN-001, DN-002 | database migration, Compose, health; V3 §§14,16 | REVIEW | migrations, src/deepnull/api, Compose, tests/integration | Hosted Docker at f36266b passed old runtime; real local PostgreSQL 17 on current tree passed; hardened image CI in progress | ee41f86, 097f46b, ecc1185 | — | Keep main stable until actual hardened container CI | See blockers and verification report
| DN-004 | P01 | F10–F14 | DN-002–003 | offline fixture roundtrip; V3 §§14,16 | DONE | src/deepnull/{cli.py,dashboard}; tests/e2e/test_fixture_vertical.py | Fixture CLI→real DB→read API, no duplicate; authentic API over local TCP with no fixture/forecast; hosted previous pinned builds pass | e587110, ecc1185 | — | Independent review and failure regression tests | —
| DN-005 | P02 | F01/F09/F10 | G1 | source registry and lawful probe; V3 §§14,16 | REVIEW | configs/sources.yaml, src/deepnull/collectors/{registry,probe}.py, docs/data-catalog.md | Offline source probe + audit exit 0; live CLI failed closed exit 2 in cloud; separate permitted bounded Standard Bullion GET gave HTTP 200 | 013e988, 28d32b5, e5a5716 | Source and evidence digests in data-catalog and verification report | One approved diagnostic endpoint only; no provider activated | See blockers and verification report
| DN-006 | P02 | F01/F09/F10 | DN-005 | PriceDB and Git backfill; V3 §§14,16 | REVIEW | src/deepnull/collectors/{archive,backfill}.py, src/deepnull/storage/market_ingest.py, p02_0002 | 191 tests pass local incl direct worker bypass/revocation and archive parsing; CLI is metadata dry run; apply orchestration pending | 3ec87ec, 6805daf, ecc1185 | Source and evidence digests in data-catalog and verification report | Independent gaps resolved in trigger, unknown availability and redaction guards | See blockers and verification report
| DN-007 | P02 | F01/F09/F10 | DN-005 | domestic live and XAU/FX adapters; V3 §§14,16 | BLOCKED | docs/data-catalog.md and configs/sources.yaml | DSN and source contracts no live evidence; no collection started | 013e988 | — | Unapproved domestic rights, valid event/availability separation, no admitted live capture | See blockers and verification report
| DN-008 | P02 | F01/F09/F10 | DN-005–007 | source audit and capture; V3 §§14,16 | BLOCKED | docs/data-catalog.md and readiness CLI | Read-only bounded source observations; no qualifying aligned gold/FX/XAU dataset | b09c44f, 013e988 | Source and evidence digests in data-catalog and verification report | No locked validated forecast or admitted dataset | See blockers and verification report
| DN-009 | P03 | F04/F10/F11 | DN-003, DN-005 | append-only revisions and watermarks; V3 §§14,16 | TODO | — | T05–T09, T14–T19; not run | — | — | — | — |
| DN-010 | P03 | F04/F10/F11 | DN-002, DN-005, DN-009 | calendar, real bars and quarantine; V3 §§14,16 | TODO | — | T05–T09, T14–T19; not run | — | — | — | — |
| DN-011 | P03 | F04/F10/F11 | DN-009–010 | as-of features and labels; V3 §§14,16 | TODO | — | T05–T09, T14–T19; not run | — | — | — | — |
| DN-012 | P03 | F04/F10/F11 | DN-011 | immutable Parquet and splits; V3 §§14,16 | TODO | — | T05–T09, T14–T19; not run | — | — | — | — |
| DN-013 | P04 | F02/F07/F08/F11 | DN-011–012 | prior, persistence, logistic and economic controls; V3 §§14,16 | TODO | — | T20–T23, T29–T31; not run | — | — | — | — |
| DN-014 | P04 | F02/F07/F08/F11 | DN-012–013 | CatBoost E01/E02; V3 §§14,16 | TODO | — | T20–T23, T29–T31; not run | — | — | — | — |
| DN-015 | P04 | F02/F07/F08/F11 | DN-013–014 | walk-forward metrics and replay; V3 §§14,16 | TODO | — | T20–T23, T29–T31; not run | — | — | — | — |
| DN-016 | P04 | F02/F07/F08/F11 | DN-014–015 | native artifacts and online parity; V3 §§14,16 | TODO | — | T20–T23, T29–T31; not run | — | — | — | — |
| DN-017 | P05 | F05/F06 | DN-003, DN-005 | news discovery; V3 §§14,16 | TODO | — | T37–T40, T53; not run | — | — | — | — |
| DN-018 | P05 | F05/F06 | DN-017 | safe fetch and dedup/rules; V3 §§14,16 | TODO | — | T37–T40, T53; not run | — | — | — | — |
| DN-019 | P05 | F05/F06 | DN-011, DN-015, DN-018 | causal news aggregates and E03; V3 §§14,16 | TODO | — | T37–T40, T53; not run | — | — | — | — |
| DN-020 | P06 | F17 | DN-017–018 (no activation) | verify Jev vendor contract; V3 §§14,16 | TODO | — | T37–T40, T53; not run | — | — | — | — |
| DN-021 | P06 | F17 | DN-018, DN-020 | disabled Jev adapter/cache/quota; V3 §§14,16 | TODO | — | T37–T40, T53; not run | — | — | — | — |
| DN-022 | P06 | F17 | DN-019, DN-021 | bilingual evaluation and E04; V3 §§14,16 | TODO | — | T37–T40, T53; not run | — | — | — | — |
| DN-023 | P07 | F18 | DN-012, DN-015 | frozen Chronos; V3 §§14,16 | TODO | — | T20–T23, T50–T52; not run | — | — | — | — |
| DN-024 | P07 | F18 | DN-010, DN-012, DN-015 | conditional Kronos; V3 §§14,16 | TODO | — | T20–T23, T50–T52; not run | — | — | — | — |
| DN-025 | P07 | F18 | DN-023; DN-024 if feasible | head-to-head and resource evidence; V3 §§14,16 | TODO | — | T20–T23, T50–T52; not run | — | — | — | — |
| DN-026 | P08 | F02/F03/F08/F12 | DN-014–016 | chronological calibration; V3 §§14,16 | TODO | — | T20–T28, T54; not run | — | — | — | — |
| DN-027 | P08 | F02/F03/F08/F12 | DN-002/009–011, DN-026 | abstention and fallback; V3 §§14,16 | TODO | — | T20–T28, T54; not run | — | — | — | — |
| DN-028 | P08 | F02/F03/F08/F12 | DN-015, DN-026–027 | independent holdout; V3 §§14,16 | TODO | — | T20–T28, T54; not run | — | — | — | — |
| DN-029 | P08 | F02/F03/F08/F12 | DN-003, DN-016, DN-027–028 | atomic registry lifecycle; V3 §§14,16 | TODO | — | T20–T28, T54; not run | — | — | — | — |
| DN-030 | P09 | F01–F18 | DN-003, DN-009, DN-027, DN-029 (collect-only without model approval) | scheduler and fencing; V3 §§14,16 | TODO | — | T24–T49; not run | — | — | — | — |
| DN-031 | P09 | F01–F18 | DN-003, DN-030 | REST and OpenAPI; V3 §§14,16 | TODO | — | T24–T49; not run | — | — | — | — |
| DN-032 | P09 | F01–F18 | DN-031 | Persian RTL dashboard; V3 §§14,16 | TODO | — | T24–T49; not run | — | — | — | — |
| DN-033 | P09 | F01–F18 | DN-009/011, DN-030–031 | outcomes, history and export; V3 §§14,16 | TODO | — | T24–T49; not run | — | — | — | — |
| DN-034 | P09 | F01–F18 | DN-030–033 | auth, metrics and E2E; V3 §§14,16 | TODO | — | T24–T49; not run | — | — | — | — |
| DN-035 | P10 | F01–F18 | DN-034 | staging/load/soak/security; V3 §§14,16 | TODO | — | T45–T55; not run | — | — | — | — |
| DN-036 | P10 | F01–F18 | DN-003, DN-029, DN-034 | backup, restore and rollback; V3 §§14,16 | TODO | — | T45–T55; not run | — | — | — | — |
| DN-037 | P10 | F01–F18 | DN-028–030, DN-034 (prospective data/approval) | prospective shadow; V3 §§14,16 | TODO | — | T45–T55; not run | — | — | — | — |
| DN-038 | P10 | F01–F18 | DN-034–036; DN-037 blocks publication, not owner testing | owner testing release and handoff; V3 §§14,16 | TODO | — | T45–T55; not run | — | — | — | — |
