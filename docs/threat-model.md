# Private owner-testing threat model

This is a living engineering record, not a penetration-test certification. P01 has no approved market feeds, paid services, deployed public access, trained models or published financial signals.

| Trust boundary | Threat | Implemented P01 defense | Evidence / later requirement |
|---|---|---|---|
| Host → read API | anonymous or overprivileged access | localhost ingress only; distinct read/operator secret; deny default; bounded authenticated reads | T32–36 subset; verify reverse proxy/TLS and abuse load before wider use |
| API → PostgreSQL | write access, base-ledger leakage, role reuse | separate credentials, view-only grants, readiness requires correct role/mode and rejects unsafe privileges | real PG role/mode tests; operations audit later |
| Fixture → authentic runtime | synthetic values represented as market | separate DB and environment profiles; immutable origin checks; explicit label on partial UI failure; no active forecast | CLI → DB → API tests and dashboard regression |
| Source payload → ledger | false units/times, poisoning, duplicate/revised quotes | exact units and UTC, revision-first read, duplicate constraints, quarantined states | T01–09/T14–19 subset; no provider enabled; finish source contracts and causal snapshot tests |
| External network and content | untrusted news, redirect/SSRF, overlarge content | current worker and data-facing apps have no external route in Compose; fixed local relay only | T10–13/T37–40 network controls and adverse tests before allowed egress |
| Artifacts and releases | compromised dependency, injected model, unsafe Git artifacts | locked dependencies, least-privilege containers, lock-check and redacted source-history audit gates, no model files loaded | signed/hash manifests, native serialization, image audit and rollback gates pending |
| Lifecycle | stale live profile, automatic publication | COLLECT_ONLY fixed in P01 config; no financial direction or fabricated p-values | P08/P09 policy and state tests; explicit owner approval for future publication |
| Backup/logging | private data, retained secrets, lost provenance | local secrets ignored and mode 0600 for generated .env; no default auth logs | production secret mounts, runbook, retention policy, restore and rotation tests pending |

Do not forward provider credentials to users, telemetry or hosted news tools. Only add outbound hosts after an adapter and its rights and failure behavior are reviewed.
