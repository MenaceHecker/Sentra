"""The model-call budget for one investigation.

The benchmark compares modes at an equal ceiling of model calls, so every model invocation counts: a
call that succeeds, one that fails after the request left, one that returns something unusable, and any
retry. Only a failure before a request was sent (a preflight error) is not a call, because nothing
reached the provider and nothing was billed. SDK-level retries are switched off in the provider
adapters, so a retry can only happen here, where it is counted.

Reaching the ceiling is not a result. The next call is refused before it is sent and the investigation
ends as a failure; it is never turned into a hypothesis or a success.
"""

from dataclasses import dataclass

MODEL_CALL_CEILING = 25


class BudgetExhausted(RuntimeError):
    """The ceiling was reached; the next model call was not sent."""


@dataclass
class ModelCallBudget:
    ceiling: int = MODEL_CALL_CEILING
    sent: int = 0  # calls that were attempted and count against the ceiling
    preflight_failures: int = 0  # failures before a request left; not counted

    def begin(self) -> int:
        """Reserves the next call and returns its 1-based number. Raises BudgetExhausted at the ceiling."""
        if self.sent >= self.ceiling:
            raise BudgetExhausted(f"the ceiling of {self.ceiling} model calls was reached")
        self.sent += 1
        return self.sent

    def refund_preflight(self) -> None:
        """The reserved call failed before anything was sent, so it is not a model call."""
        self.sent -= 1
        self.preflight_failures += 1
