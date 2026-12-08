"""Commit already-claimed private work; no scheduling or handler dispatch."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from math import isfinite
from threading import Event, Lock
from time import monotonic
from typing import Final, Protocol, cast
from uuid import UUID

from psycopg import Connection as PsycopgConnection
from psycopg.pq import TransactionStatus
from sqlalchemy import (
    Connection,
    Engine,
    Executable,
    Insert,
    Select,
    Transaction,
    Update,
    literal_column,
)
from sqlalchemy.exc import DBAPIError

from deepnull.storage.jobs import (
    JobErrorCode,
    JobLease,
    JobState,
    JobStoreError,
    JobType,
    LeaseLost,
    complete_job,
    fail_job,
    is_lease_loss,
)

_MAX_WRITE_STATEMENTS: Final = 16
_MAX_WRITE_SECONDS: Final = 2.0
_MAX_READ_ROWS: Final = 32
_MAX_READ_COLUMNS: Final = 16
_MAX_VALUE_SIZE: Final = 4096
_STREAMING_OPTIONS: Final = frozenset({"stream_results", "yield_per", "max_row_buffer"})

type JobValue = (
    bool | int | float | str | bytes | date | datetime | time | timedelta | Decimal | UUID | None
)
_VALUE_TYPES: Final = frozenset(
    {bool, int, float, str, bytes, date, datetime, time, timedelta, Decimal, UUID, type(None)}
)


@dataclass(frozen=True, slots=True)
class JobStatementResult:
    """Plain materialized data only; never carries a SQL/driver capability."""

    rows: tuple[tuple[JobValue, ...], ...] = ()
    rowcount: int | None = None


class JobStatement(Protocol):
    """SQL execution in the owned transaction, not a connection/commit capability."""

    def __call__(
        self,
        statement: Executable,
        parameters: Mapping[str, object] | None = None,
        /,
        *,
        max_rows: int | None = None,
    ) -> JobStatementResult: ...


type JobCommit = Callable[[JobStatement], None]


class JobStatementRefused(ValueError):
    """Fixed handler-visible error; never carries a driver object."""


class RetryableJobWrite(RuntimeError):
    """Trusted handler reports a transient failure; its message is never stored."""


class _Abort(Exception):
    def __init__(self, code: JobErrorCode) -> None:
        super().__init__(code.value)
        self.code = code


class JobCancellation:
    """Cooperative one-attempt cancellation serialized with the actual SQL commit.

    No asynchronous interruption of trusted Python code is attempted. If cancel
    wins the commit lock, no output commits. If commit wins, cancel cannot undo it.
    """

    def __init__(self) -> None:
        self._commit_lock = Lock()
        self._requested = Event()

    def cancel(self) -> None:
        with self._commit_lock:
            self._requested.set()

    def _check(self) -> None:
        if self._requested.is_set():
            raise _Abort(JobErrorCode.CANCELED)

    def _commit(self, tx: Transaction, until: float) -> None:
        with self._commit_lock:
            self._check()
            _check_driver(tx.connection, active=True)
            if monotonic() >= until:
                raise _Abort(JobErrorCode.TIMEOUT)
            tx.commit()


def _check_driver(conn: Connection, *, active: bool = False) -> None:
    driver = conn.connection.driver_connection
    if not isinstance(driver, PsycopgConnection) or driver.autocommit or not conn.in_transaction():
        raise JobStoreError("Worker output requires an explicit PostgreSQL transaction")
    if active and driver.info.transaction_status is not TransactionStatus.INTRANS:
        raise _Abort(JobErrorCode.INTERNAL)


def _short_transaction(conn: Connection) -> None:
    _check_driver(conn)
    if conn.dialect.server_side_cursors or _STREAMING_OPTIONS.intersection(
        conn.get_execution_options()
    ):
        raise JobStoreError("Worker output cannot stream transaction results")
    # These are PostgreSQL 16/17-supported controls. The database lease's own
    # deferred check is still authoritative for elapsed deadline and ownership.
    conn.exec_driver_sql("SET LOCAL statement_timeout = '1500ms'")
    conn.exec_driver_sql("SET LOCAL lock_timeout = '250ms'")
    conn.exec_driver_sql("SET LOCAL idle_in_transaction_session_timeout = '2500ms'")


def _scalar(value: object) -> JobValue:
    if (
        type(value) not in _VALUE_TYPES
        or (isinstance(value, (str, bytes)) and len(value) > _MAX_VALUE_SIZE)
        or (isinstance(value, int) and value.bit_length() > 256)
        or (isinstance(value, float) and not isfinite(value))
        or (
            isinstance(value, Decimal)
            and (not value.is_finite() or len(value.as_tuple().digits) > _MAX_VALUE_SIZE)
        )
    ):
        raise _Abort(JobErrorCode.INTERNAL)
    return cast(JobValue, value)


def _bounded_statement(
    conn: Connection,
    statement: Executable,
    parameters: Mapping[str, object] | None,
    max_rows: int | None,
) -> JobStatementResult:
    if _STREAMING_OPTIONS.intersection(statement.get_execution_options()):
        raise _Abort(JobErrorCode.INTERNAL)
    if isinstance(statement, Select):
        if (
            type(max_rows) is not int
            or not 1 <= max_rows <= _MAX_READ_ROWS
            or not 1 <= len(statement.selected_columns) <= _MAX_READ_COLUMNS
        ):
            raise _Abort(JobErrorCode.INTERNAL)
        # An outer limit preserves the trusted statement's own cardinality
        # semantics and makes oversize detection safe with a buffered cursor.
        bounded = statement.subquery().select().limit(literal_column(str(max_rows + 1)))
        with conn.execute(bounded, parameters) as result:
            found = result.fetchmany(max_rows + 1)
            if len(found) > max_rows:
                raise _Abort(JobErrorCode.INTERNAL)
            return JobStatementResult(
                rows=tuple(tuple(_scalar(value) for value in row) for row in found)
            )
    if (
        not isinstance(statement, (Insert, Update))
        or max_rows is not None
        or statement.returning_column_descriptions
    ):
        raise _Abort(JobErrorCode.INTERNAL)
    # Inline removes implicit RETURNING/default-fetch paths; a write projects
    # only a row count. The callback never receives the driver result object.
    write = statement.inline().execution_options(preserve_rowcount=True)
    with conn.execute(write, parameters) as result:
        if result.returns_rows:
            raise _Abort(JobErrorCode.INTERNAL)
        return JobStatementResult(rowcount=result.rowcount if result.rowcount >= 0 else None)


def _apply(conn: Connection, write: JobCommit, stop: JobCancellation, until: float) -> None:
    remaining = _MAX_WRITE_STATEMENTS
    write_failure: Exception | None = None

    def check_time() -> None:
        stop._check()
        if monotonic() >= until:
            raise _Abort(JobErrorCode.TIMEOUT)

    def execute(
        statement: Executable,
        parameters: Mapping[str, object] | None = None,
        /,
        *,
        max_rows: int | None = None,
    ) -> JobStatementResult:
        nonlocal remaining, write_failure
        if write_failure is not None:
            raise JobStatementRefused("worker statement refused")
        try:
            check_time()
            if remaining <= 0 or not conn.in_transaction():
                raise _Abort(JobErrorCode.INTERNAL)
            remaining -= 1
            return _bounded_statement(conn, statement, parameters, max_rows)
        except Exception as exc:
            write_failure = exc
        raise JobStatementRefused("worker statement refused")

    try:
        check_time()
        write(execute)
        check_time()
    except Exception as exc:
        if write_failure is None:
            write_failure = exc
    # PostgreSQL may acknowledge COMMIT on an aborted transaction as a
    # rollback. A swallowed SQL error or budget violation still fails.
    if write_failure is None:
        return
    if isinstance(write_failure, _Abort):
        raise write_failure
    if isinstance(write_failure, RetryableJobWrite):
        raise _Abort(JobErrorCode.TRANSIENT)
    if (
        isinstance(write_failure, DBAPIError)
        and getattr(write_failure.orig, "sqlstate", None) == "57014"
    ):
        raise _Abort(JobErrorCode.TIMEOUT)
    raise _Abort(JobErrorCode.INTERNAL)


def _record_failure(
    engine: Engine, lease: JobLease, code: JobErrorCode, stop: JobCancellation
) -> JobState:
    with stop._commit_lock:
        if stop._requested.is_set():
            code = JobErrorCode.CANCELED
        # First two attempts can retry after one and two seconds respectively;
        # the database still refuses exhausted attempts or retry at/after deadline.
        delay = (
            min(lease.job.attempt, 2)
            if code in (JobErrorCode.TRANSIENT, JobErrorCode.TIMEOUT)
            else 0
        )
        with engine.begin() as conn:
            _short_transaction(conn)
            return fail_job(conn, lease.fence, error=code, retry_seconds=delay)


def run_claimed_job(
    engine: Engine,
    lease: JobLease,
    *,
    expected_type: JobType,
    expected_scope: str,
    write: JobCommit,
    cancellation: JobCancellation,
) -> JobState:
    """Run one explicitly bound, trusted handler after any preparation is done.

    Pass the actual in-process lease from ``claim_job``, never one decoded from
    untrusted input. ``expected_*`` describe the one configured handler; this
    function never selects, claims or dispatches work. The callback uses only
    static Core INSERT/UPDATE or SELECT and bounded prepared values. SELECT
    requires an explicit maximum row count; no ordering is promised. Writes
    return a count only. Results never carry a cursor. Do not retain the
    statement executor, perform transaction control, run inference or cause
    external side effects. This trusted Python/SQL contract is not a sandbox.
    Returns a committed job state, or raises ``LeaseLost`` without claiming.
    """
    job, fence = lease.job, lease.fence
    if (
        not isinstance(expected_type, JobType)
        or job.job_type is not expected_type
        or job.scope_key != expected_scope
        or not expected_scope
        or job.state is not JobState.RUNNING
        or job.job_id != fence.job_id
        or job.owner != fence.owner
        or job.generation != fence.generation
        or job.attempt != fence.generation
        or not 1 <= job.attempt <= job.max_attempts <= 3
        or job.lease_until is None
    ):
        raise JobStoreError("The claimed attempt does not match the authorized handler")
    try:
        try:
            cancellation._check()
            with engine.connect() as conn, conn.begin() as transaction:
                until = monotonic() + _MAX_WRITE_SECONDS
                _short_transaction(conn)
                # Acquires the exact attempt fence before trusted SQL runs. The
                # transition and all outputs become visible only together.
                complete_job(conn, fence)
                _apply(conn, write, cancellation, until)
                cancellation._commit(transaction, until)
            return JobState.SUCCEEDED
        except _Abort as aborted:
            # The output transaction was rolled back before recording failure.
            return _record_failure(engine, lease, aborted.code, cancellation)
    except DBAPIError as exc:
        if is_lease_loss(exc):
            raise LeaseLost("Job lease was lost before the output transaction committed") from None
        raise
