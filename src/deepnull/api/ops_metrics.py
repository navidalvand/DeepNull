"""Finite, process-local operational measurements for the private API."""

from collections.abc import Callable
from threading import Lock
from time import monotonic
from typing import Final

PROMETHEUS_MEDIA_TYPE: Final = "text/plain; version=0.0.4"
_FRESH_FOR_SECONDS: Final = 30
_STATUS_CLASSES: Final = ("1xx", "2xx", "3xx", "4xx", "5xx", "other")
_EXACT_FLOAT_MAX: Final = 2**53 - 1


class ApiMetrics:
    """Observe responses and existing readiness checks; scraping never contacts storage."""

    def __init__(self, *, timer: Callable[[], float] = monotonic) -> None:
        self._timer = timer
        self._lock = Lock()
        self._readiness: tuple[float, bool] | None = None
        self._counts = [0] * len(_STATUS_CLASSES)

    def record_readiness(self, healthy: bool) -> None:
        with self._lock:
            self._readiness = (self._timer(), healthy)

    def record_response(self, status_code: int) -> None:
        bucket = status_code // 100 - 1 if 100 <= status_code < 600 else 5
        with self._lock:
            # Prometheus stores float64 samples; cap at the largest exact count.
            self._counts[bucket] = min(self._counts[bucket] + 1, _EXACT_FLOAT_MAX)

    def exposition(self) -> str:
        with self._lock:
            sample = self._readiness
            counts = tuple(self._counts)
            known = sample is not None and 0 <= self._timer() - sample[0] < _FRESH_FOR_SECONDS
            healthy = known and sample is not None and sample[1]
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
        ]
        return "\n".join(lines) + "\n"
