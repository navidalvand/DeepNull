"""Finite, process-local operational measurements for the private API."""

from bisect import bisect_left
from collections.abc import Callable
from itertools import accumulate
from threading import Lock
from time import monotonic
from typing import Final

PROMETHEUS_MEDIA_TYPE: Final = "text/plain; version=0.0.4"
_FRESH_FOR_SECONDS: Final = 30
_STATUS_CLASSES: Final = ("1xx", "2xx", "3xx", "4xx", "5xx", "other")
_EXACT_FLOAT_MAX: Final = 2**53 - 1
_NS_PER_SECOND: Final = 1_000_000_000
_MAX_DURATION_NS: Final = 86_400 * _NS_PER_SECOND
_DURATION: Final = "deepnull_api_http_response_start_duration_seconds"
# Exact inclusive nanosecond bounds and fixed Prometheus label spellings.
_DURATION_BUCKETS: Final = (
    (5_000_000, "0.005"),
    (10_000_000, "0.010"),
    (25_000_000, "0.025"),
    (50_000_000, "0.050"),
    (100_000_000, "0.100"),
    (250_000_000, "0.250"),
    (1_000_000_000, "1.000"),
    (5_000_000_000, "5.000"),
)
_DURATION_LIMITS: Final = tuple(bound for bound, _ in _DURATION_BUCKETS)
_DURATION_LABELS: Final = (*tuple(label for _, label in _DURATION_BUCKETS), "+Inf")


class ApiMetrics:
    """Observe responses and existing readiness checks; scraping never contacts storage."""

    def __init__(self, *, timer: Callable[[], float] = monotonic) -> None:
        self._timer = timer
        self._lock = Lock()
        self._readiness: tuple[float, bool] | None = None
        self._counts = [0] * len(_STATUS_CLASSES)
        self._duration_bins = [0] * len(_DURATION_LABELS)  # exclusive until exposition
        self._duration_count = 0
        self._duration_sum_ns = 0

    def record_readiness(self, healthy: bool) -> None:
        with self._lock:
            self._readiness = (self._timer(), healthy)

    def record_response(self, status_code: int, *, elapsed_ns: int | None = None) -> None:
        bucket = status_code // 100 - 1 if 100 <= status_code < 600 else 5
        duration_bin = (
            bisect_left(_DURATION_LIMITS, elapsed_ns)
            if type(elapsed_ns) is int and 0 <= elapsed_ns <= _MAX_DURATION_NS
            else None
        )
        with self._lock:
            # Prometheus stores float64 samples; cap at the largest exact count.
            self._counts[bucket] = min(self._counts[bucket] + 1, _EXACT_FLOAT_MAX)
            if (
                duration_bin is not None
                and elapsed_ns is not None
                and self._duration_count < _EXACT_FLOAT_MAX
            ):
                self._duration_bins[duration_bin] += 1
                self._duration_count += 1
                self._duration_sum_ns += elapsed_ns

    def exposition(self) -> str:
        with self._lock:
            sample = self._readiness
            counts = tuple(self._counts)
            duration_bins = tuple(self._duration_bins)
            duration_count = self._duration_count
            duration_sum_ns = self._duration_sum_ns
            known = sample is not None and 0 <= self._timer() - sample[0] < _FRESH_FOR_SECONDS
            healthy = known and sample is not None and sample[1]
        whole, fraction = divmod(duration_sum_ns, _NS_PER_SECOND)
        lines = [
            "# HELP deepnull_api_up API process responded to this scrape.",
            "# TYPE deepnull_api_up gauge",
            "deepnull_api_up 1",
            "# HELP deepnull_api_readiness_known An actual API readiness result is less than 30 seconds old.",
            "# TYPE deepnull_api_readiness_known gauge",
            f"deepnull_api_readiness_known {int(known)}",
            "# HELP deepnull_api_ready Fresh observed database and read-path readiness.",
            "# TYPE deepnull_api_ready gauge",
            f"deepnull_api_ready {int(healthy)}",
            "# HELP deepnull_api_degraded The fresh API readiness observation was a failure.",
            "# TYPE deepnull_api_degraded gauge",
            f"deepnull_api_degraded {int(known and not healthy)}",
            "# HELP deepnull_api_http_responses_total Responses handled since API process startup.",
            "# TYPE deepnull_api_http_responses_total counter",
            *(
                f'deepnull_api_http_responses_total{{status_class="{name}"}} {count}'
                for name, count in zip(_STATUS_CLASSES, counts, strict=True)
            ),
            f"# HELP {_DURATION} Server HTTP envelope seconds from entry until response headers are prepared; excludes body flush and end-to-end/SLO timing. Invalid samples are omitted.",
            f"# TYPE {_DURATION} histogram",
            *(
                f'{_DURATION}_bucket{{le="{bound}"}} {count}'
                for bound, count in zip(_DURATION_LABELS, accumulate(duration_bins), strict=True)
            ),
            f"{_DURATION}_count {duration_count}",
            f"{_DURATION}_sum {whole}.{fraction:09d}",
        ]
        return "\n".join(lines) + "\n"
