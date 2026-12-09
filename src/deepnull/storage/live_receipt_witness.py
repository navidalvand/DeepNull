"""Private, nonpersisting evidence of an independently visible live poll receipt.

This owner-only engineering probe is not a service credential, availability
assignment, or forecast eligibility check. It requires the *same* primary to
report fsync enabled and WAL flushed past a conservative insertion watermark.
That report cannot establish prior safe fsync configuration, hardware behavior,
clock correctness, or quorum durability.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from time import monotonic_ns
from uuid import UUID

from sqlalchemy import URL, make_url, text
from sqlalchemy.exc import SQLAlchemyError

from deepnull.storage.postgres import SCHEMA_REVISION, make_engine

_IDENTITY_SQL = """
  SELECT pg_catalog.pg_backend_pid() AS backend,
    pg_catalog.pg_postmaster_start_time() AS primary_started,
    pg_catalog.clock_timestamp() AS checked_at
  WHERE current_database()=:database AND SESSION_USER='deepnull_migrate'
    AND CURRENT_USER=SESSION_USER AND NOT public.dn_fixture_db()
    AND NOT pg_catalog.pg_is_in_recovery()
    AND current_setting('fsync')='on'
    AND current_setting('session_replication_role')='origin'
    AND current_setting('transaction_isolation')='read committed'
    AND current_setting('transaction_read_only')='on'
    AND EXISTS (
      SELECT FROM pg_catalog.pg_database db
      JOIN pg_catalog.pg_roles r ON r.oid=db.datdba
      WHERE db.datname=current_database() AND r.rolname=SESSION_USER AND r.rolcanlogin
        AND NOT (r.rolinherit OR r.rolsuper OR r.rolcreatedb OR r.rolcreaterole
          OR r.rolreplication OR r.rolbypassrls)
        AND NOT EXISTS (SELECT FROM pg_catalog.pg_auth_members m
                        WHERE r.oid IN (m.member,m.roleid))
    )
    AND (SELECT pg_catalog.array_agg(version_num::text) FROM public.alembic_version)
      = ARRAY[CAST(:revision AS text)]
    AND 6 = (
      SELECT count(*) FROM pg_catalog.pg_class c
      JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
      WHERE c.relpersistence='p' AND c.relkind='r'
        AND pg_catalog.pg_get_userbyid(c.relowner)=SESSION_USER
        AND (n.nspname,c.relname) IN (
          ('deepnull_private','market_live_receipts'), ('deepnull_private','job_runs'),
          ('deepnull_private','market_live_admission_epochs'), ('public','sources'),
          ('public','source_symbols'), ('public','assets'))
    )
"""
_IDENTITY = text(_IDENTITY_SQL)
_PAIR_SQL = """
  SELECT r.source_id,r.stream_key,r.admission_generation,e.mapping_id,
    r.payload_sha256,r.recorded_at,j.finished_at,m.valid_from,m.valid_until
  FROM deepnull_private.market_live_receipts r
  JOIN deepnull_private.job_runs j ON j.job_id=r.poll_job_id AND j.generation=r.poll_job_generation
  JOIN public.sources s ON s.source_id=r.source_id
  JOIN LATERAL (
    SELECT generation,state,source_config_sha256,mapping_id,recorded_at
    FROM deepnull_private.market_live_admission_epochs e
    WHERE (e.source_id,e.stream_key)=(r.source_id,r.stream_key)
    ORDER BY e.generation DESC LIMIT 1
  ) e ON e.state='APPROVED' AND e.generation=r.admission_generation
    AND e.source_config_sha256=s.config_version
  JOIN public.source_symbols m ON m.id=e.mapping_id AND m.source_id=r.source_id
    AND m.asset_id=r.asset_id AND m.provider_unit=r.raw_unit
  JOIN public.assets a ON a.asset_id=m.asset_id AND a.unit=r.price_unit AND a.active
  WHERE r.request_id=:receipt AND j.job_id=:job AND j.generation=:attempt
    AND s.origin_kind='AUTHENTIC' AND s.enabled AND s.rights_status='APPROVED'
    AND coalesce(s.terms_url ~ '^https://[^/?#[:space:]]+',false)
    AND j.job_type='market_poll' AND j.state='SUCCEEDED'
    AND j.scope_key COLLATE "C"=('live:'||encode(sha256(
      convert_to(r.source_id||'/'||r.stream_key,'UTF8')),'hex')||'.g'||r.admission_generation::text)
    AND j.job_key=(j.job_type||':'||j.scope_key||':'||extract(epoch FROM j.scheduled_at)::text)
    AND e.recorded_at<=least(j.scheduled_at,j.created_at)
    AND j.started_at<=r.request_started_at AND r.recorded_at<=j.finished_at
    AND j.finished_at<j.completion_fence_at AND j.completion_fence_at<=j.deadline_at
    AND m.valid_from<=statement_timestamp()
    AND (m.valid_until IS NULL OR statement_timestamp()<m.valid_until)
"""
_PAIR = text(_PAIR_SQL)
_INSERT_WATERMARK = text("""
  SELECT pg_catalog.clock_timestamp() AS checked_at, pg_current_wal_insert_lsn()::text AS lsn
  WHERE NOT pg_catalog.pg_is_in_recovery() AND current_setting('fsync')='on'
""")
_CONFIRM_AND_FLUSH = text(f"""
  WITH pair AS MATERIALIZED ({_PAIR_SQL}),
    backend AS MATERIALIZED ({_IDENTITY_SQL}),
    sample AS MATERIALIZED (SELECT pg_current_wal_flush_lsn() AS lsn)
  SELECT pair.*, backend.backend, backend.primary_started, backend.checked_at AS backend_at,
    pg_catalog.clock_timestamp() AS checked_at, sample.lsn::text AS lsn
  FROM pair CROSS JOIN backend CROSS JOIN sample
  WHERE sample.lsn>=CAST(:watermark AS pg_lsn)
""")


class LiveReceiptWitnessError(ValueError):
    """The isolated owner probe could not attest its backend or sample clocks."""


@dataclass(frozen=True, slots=True)
class LiveReceiptWitness:
    """One exact pair seen in two snapshots, with conservative primary WAL evidence.

    The check times describe this probe, not the receipt's first visibility,
    availability, or any forecast cutoff. Admission is relative to the second
    statement snapshot and can change immediately after it.
    """

    request_id: UUID
    job_id: UUID
    attempt: int
    source_id: str
    stream_key: str
    admission_generation: int
    mapping_id: UUID
    payload_sha256: str
    check_started_at: datetime
    check_observed_at: datetime
    primary_started_at: datetime
    wal_insert_watermark: str
    wal_flushed_through: str


def _consistent_clock(
    previous_at: datetime,
    previous_ns: tuple[int, int],
    later_at: datetime,
    later_ns: tuple[int, int],
) -> bool:
    # Each DB timestamp was evaluated somewhere inside its own local I/O
    # bracket. The allowed elapsed interval is conservative with 1ms jitter;
    # neither absolute clock trust nor sub-jitter clock steps are attested.
    wall_ns = (later_at - previous_at).total_seconds() * 1e9
    return (
        wall_ns >= 0
        and later_ns[0] - previous_ns[1] - 1_000_000
        <= wall_ns
        <= later_ns[1] - previous_ns[0] + 1_000_000
    )


def observe_live_receipt_witness(
    db_url: str | URL, *, request_id: UUID, job_id: UUID, attempt: int
) -> LiveReceiptWitness | None:
    """Return no evidence for a missing, revoked, changed, or not-yet-flushed pair.

    Use a trusted operator DSN, not a deployment/service credential. Never take
    a caller connection or transaction; a new primary snapshot must not be able
    to see the receipt writer's uncommitted changes. This bounded probe neither
    waits for WAL nor requests a flush. Callers must fail closed on errors.
    """
    if request_id.int == 0 or job_id.int == 0 or type(attempt) is not int or not 1 <= attempt <= 3:
        raise LiveReceiptWitnessError("Invalid live receipt witness identity")
    try:
        url = make_url(db_url)
        engine = make_engine(url, dedicated=True)
    except (SQLAlchemyError, ValueError):
        raise LiveReceiptWitnessError("Invalid private live receipt witness settings") from None
    if url.username != "deepnull_migrate":
        engine.dispose()
        raise LiveReceiptWitnessError("Private live receipt witness requires the database owner")
    pair = {"receipt": request_id, "job": job_id, "attempt": attempt}
    identity = {"database": url.database, "revision": SCHEMA_REVISION}
    try:
        with engine.connect() as conn, conn.begin():
            conn.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL READ COMMITTED, READ ONLY")
            conn.exec_driver_sql("SET LOCAL search_path=pg_catalog,pg_temp")
            conn.exec_driver_sql("SET LOCAL statement_timeout='1000ms'")
            started_ns = monotonic_ns()
            begin = conn.execute(_IDENTITY, identity).one_or_none()
            begin_ns = (started_ns, monotonic_ns())
            if begin is None:
                raise LiveReceiptWitnessError("Private live receipt witness backend not eligible")
            first = conn.execute(_PAIR, pair).one_or_none()
            if first is None:
                return None
            # This is deliberately a separate statement executed only after
            # fetching a visible pair. A same-statement LSN could precede it.
            watermark_started_ns = monotonic_ns()
            watermark = conn.execute(_INSERT_WATERMARK).one_or_none()
            watermark_ns = (watermark_started_ns, monotonic_ns())
            if watermark is None or watermark.lsn is None:
                return None
            # The last statement rechecks admission in the same READ COMMITTED
            # snapshot as the successful flush check. An epoch committed during
            # either earlier statement cannot race behind a separate final probe.
            end_started_ns = monotonic_ns()
            end = conn.execute(
                _CONFIRM_AND_FLUSH, {**pair, **identity, "watermark": watermark.lsn}
            ).one_or_none()
            end_ns = (end_started_ns, monotonic_ns())
            if end is None or end[: len(first)] != tuple(first):
                return None
            if (end.backend, end.primary_started) != (begin.backend, begin.primary_started):
                raise LiveReceiptWitnessError("Private live receipt witness primary changed")
            if (
                not begin.primary_started <= begin.checked_at
                or not watermark.checked_at <= end.backend_at <= end.checked_at
                or not first.finished_at <= watermark.checked_at
                or not 0 < end_ns[1] - started_ns <= 3_000_000_000
                or not _consistent_clock(
                    begin.checked_at, begin_ns, watermark.checked_at, watermark_ns
                )
                or not _consistent_clock(watermark.checked_at, watermark_ns, end.checked_at, end_ns)
            ):
                raise LiveReceiptWitnessError("Private live receipt witness clocks disagree")
            if end.checked_at < first.valid_from or (
                first.valid_until is not None and end.checked_at >= first.valid_until
            ):
                return None
            return LiveReceiptWitness(
                request_id,
                job_id,
                attempt,
                first.source_id,
                first.stream_key,
                first.admission_generation,
                first.mapping_id,
                first.payload_sha256,
                begin.checked_at,
                end.checked_at,
                begin.primary_started,
                watermark.lsn,
                end.lsn,
            )
    except SQLAlchemyError:
        raise LiveReceiptWitnessError(
            "Private live receipt witness database operation failed"
        ) from None
    finally:
        engine.dispose()
