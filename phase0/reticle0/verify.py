"""Setting verification helpers.

Physical testing showed a successful setter can be followed by a stale getter
readback while the camera is still applying the value. These helpers poll the
getter without resending the setter.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Callable

from .rpc import RpcResult


@dataclass
class ReadbackAttempt:
    elapsed_ms: float
    value: str | None
    ok: bool
    error: Any
    transport_error: str | None
    ambiguous: bool

    def as_dict(self) -> dict[str, Any]:
        return {
            "elapsed_ms": round(self.elapsed_ms, 1),
            "value": self.value,
            "ok": self.ok,
            "error": self.error,
            "transport_error": self.transport_error,
            "ambiguous": self.ambiguous,
        }


@dataclass
class VerificationResult:
    status: str  # verified | pending | readback_error
    expected: str
    observed: str | None = None
    attempts: list[ReadbackAttempt] = field(default_factory=list)
    setter_result: dict[str, Any] | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "expected": self.expected,
            "observed": self.observed,
            "attempts": [attempt.as_dict() for attempt in self.attempts],
            "setter_result": self.setter_result,
        }


def _result_value(result: RpcResult) -> str | None:
    if not result.ok:
        return None
    value = result.result
    if isinstance(value, list) and value:
        return str(value[0])
    if value is None:
        return None
    return str(value)


def verify_setting(
    getter: Callable[[], RpcResult],
    *,
    expected: str,
    matches: Callable[[str | None, str], bool],
    timeout_seconds: float = 2.0,
    interval_seconds: float = 0.2,
    sleep: Callable[[float], None] | None = None,
    clock: Callable[[], float] | None = None,
) -> VerificationResult:
    """Poll a getter until expected value is observed or timeout expires.

    The setter must have already been sent exactly once by the caller. This
    function never resends the setter.
    """
    sleep = sleep or time.sleep
    clock = clock or time.monotonic
    deadline = clock() + timeout_seconds
    attempts: list[ReadbackAttempt] = []
    last_observed: str | None = None
    saw_error = False

    while True:
        started = clock()
        result = getter()
        elapsed_ms = (clock() - started) * 1000
        observed = _result_value(result)
        last_observed = observed if observed is not None else last_observed
        ambiguous = bool(getattr(result, "is_ambiguous", False))
        if not result.ok:
            saw_error = True
        attempts.append(
            ReadbackAttempt(
                elapsed_ms=elapsed_ms,
                value=observed,
                ok=result.ok,
                error=result.error,
                transport_error=result.transport_error,
                ambiguous=ambiguous,
            )
        )
        if result.ok and matches(observed, expected):
            return VerificationResult(
                status="verified",
                expected=expected,
                observed=observed,
                attempts=attempts,
            )

        now = clock()
        if now >= deadline:
            break
        sleep(min(interval_seconds, max(0.0, deadline - now)))

    status = "readback_error" if saw_error else "pending"
    return VerificationResult(
        status=status,
        expected=expected,
        observed=last_observed,
        attempts=attempts,
    )
