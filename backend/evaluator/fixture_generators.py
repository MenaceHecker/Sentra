"""Generic candidate generators for the four development designs (docs/scenario-design.md section 3).

Each generator turns a candidate letter into a fixture artifact: plain, observation-only data
in the simulator's fixture format. A generator knows what each candidate looks like in evidence;
it does not know which candidate a fixture is meant to realise. That choice arrives from outside
(the human's development decisions) when the builder calls it. Nothing here labels evidence as a
cause, and the artifact carries no candidate letter.

Times are minutes relative to T0, the injection time. The observed window ends at T0 + 30.

Where two assertions in the design cannot both hold, the choice made is noted next to the number
(see "Deviations" in each generator) and listed in the builder's report, so a human can overrule it.
"""

from typing import Any

T0_WINDOW = (0, 30)
CANDIDATES = ("A", "B", "C")

SEEDS = {"sx-n02": 20260702, "sx-n04": 20260704, "sx-n07": 20260707, "sx-n09": 20260709}

# For sx-n09 candidate A the fault starts in checkout; its retries load this other service.
A_LOADED_SERVICE = "payments-service"
ORIGINS = {"A": "checkout-service", "B": "inventory-service", "C": "payments-service"}


def level(start: float, end: float, factor: float) -> dict[str, Any]:
    return {"kind": "level", "start": start, "end": end, "factor": factor}


def ramp(start: float, end: float, factor: float, factor_end: float, power: float = 1.0) -> dict[str, Any]:
    return {"kind": "ramp", "start": start, "end": end, "factor": factor, "factor_end": factor_end, "power": power}


def periodic(start: float, end: float, factor: float, interval: float, width: float) -> dict[str, Any]:
    return {"kind": "periodic", "start": start, "end": end, "factor": factor, "interval": interval, "width": width}


def errors(ops: list[dict[str, Any]], jitter: float = 0.02) -> dict[str, Any]:
    return {"base": 0.01, "jitter_abs": jitter, "minimum": 0.0, "maximum": 1.0, "ops": ops}


def requests(ops: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return {"base": [30, 70], "integer": True, "ops": ops or []}


def latency(ops: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return {"base": 110.0, "jitter_rel": 0.1, "ops": ops or []}


def phase(start: float, end: float, templates: list[tuple[str, float]], dims: dict | None = None) -> dict[str, Any]:
    return {
        "start": start,
        "end": end,
        "templates": [{"text": t, "weight": w} for t, w in templates],
        "dims": {n: [{"text": v, "weight": w} for v, w in options] for n, options in (dims or {}).items()},
    }


def artifact(scenario_id: str, version: str, services: dict, deploys: list | None = None) -> dict[str, Any]:
    return {
        "schema": "sentra-fixture/1",
        "scenario_id": scenario_id,
        "fixture_version": version,
        "seed": SEEDS[scenario_id],
        "services": services,
        "deploys": deploys or [],
    }


def _deploy(service: str, minute: float, message: str, by: str = "ci-bot") -> dict[str, Any]:
    return {"service": service, "minute": minute, "message": message, "deployed_by": by}


# ---------------------------------------------------------------------------
# sx-n02: ambiguity (checkout-service)
# ---------------------------------------------------------------------------


def sx_n02(candidate: str, version: str) -> dict[str, Any]:
    """A: a change to the service's own behaviour. B: load past comfortable capacity. C: a failing dependency."""
    onset_errors = level(0, 30, 16.5)  # about 0.165, inside the design's 0.13 to 0.20
    request_ops: list[dict[str, Any]] = []
    dependency_ops: list[dict[str, Any]] = []
    deploys: list[dict[str, Any]] = []
    if candidate == "A":
        deploys.append(_deploy("checkout-service", -3, "Refactor order summary rendering"))
        phases = [phase(0, 30, [("Unhandled exception building order summary for order {order_id}", 0.96)])]
        phases[0]["templates"].append({"text": "validation error on request body", "weight": 0.04})
    elif candidate == "B":
        request_ops = [ramp(-10, 0, 1.0, 1.8), level(0, 30, 1.8)]
        phases = [
            phase(
                0,
                30,
                [
                    ("Request timed out after 5000ms waiting for a worker, request_type={rtype}", 0.5),
                    ("Worker queue full, rejecting request_type={rtype} for order {order_id}", 0.5),
                ],
                {"rtype": [("cart", 0.4), ("shipping", 0.3), ("payment", 0.3)]},
            )
        ]
    else:
        dependency_ops = [level(0, 30, 4.0)]
        phases = [
            phase(
                0,
                30,
                [
                    ("Call failed: connection reset dependency=shipping-rate-carrier order {order_id}", 0.45),
                    ("Call timed out after 5000ms dependency=shipping-rate-carrier order {order_id}", 0.4),
                    ("request to downstream dependency failed, retrying", 0.15),
                ],
            )
        ]
    checkout = {
        "request_count": requests(request_ops),
        "error_rate": errors([onset_errors]),
        "latency_p50_ms": latency(),
        "extra_series": {"dependency_latency_ms": {"base": 40.0, "jitter_rel": 0.1, "ops": dependency_ops}},
        "error_phases": phases,
    }
    return artifact("sx-n02", version, {"checkout-service": checkout}, deploys)


# ---------------------------------------------------------------------------
# sx-n04: conflicting signals (payments-service)
# ---------------------------------------------------------------------------

_PAY_CALL = (
    "Payment provider call failed provider_status={status} instance={instance} request_type={rtype} order {order_id}"
)
_PAY_LOCAL = "Unhandled error in payment flow instance={instance} request_type={rtype} order {order_id}"


def sx_n04(candidate: str, version: str) -> dict[str, Any]:
    """A: a credential or configuration problem. B: an intermittent provider problem. C: a change to the service.

    Jitter is smaller than the simulator's usual 0.02 so every point stays at most 0.1 (status stays healthy).
    B's bursts are 5 minutes at about 0.097 with 3-minute gaps at baseline, starting 3 minutes into ONSET, which
    puts the burst level at about 1.57x the ONSET mean while the mean stays at 0.06 or more.
    """
    deploys: list[dict[str, Any]] = []
    types_even = [("charge", 0.4), ("refund", 0.3), ("capture", 0.3)]
    labels_even = [("pay-1", 0.34), ("pay-2", 0.33), ("pay-3", 0.33)]
    if candidate == "A":
        ops = [level(0, 30, 7.0)]
        phases = [
            phase(
                0,
                30,
                [(_PAY_CALL, 1.0)],
                {
                    "status": [("401", 0.5), ("403", 0.45), ("502", 0.05)],
                    "instance": [("pay-1", 0.94), ("pay-2", 0.03), ("pay-3", 0.03)],
                    "rtype": types_even,
                },
            )
        ]
    elif candidate == "B":
        ops = [periodic(3, 30, 9.7, 8, 5)]
        phases = [
            phase(
                0,
                30,
                [(_PAY_CALL, 1.0)],
                {
                    "status": [("503", 0.4), ("502", 0.2), ("timeout", 0.35), ("401", 0.05)],
                    "instance": labels_even,
                    "rtype": types_even,
                },
            )
        ]
    else:
        ops = [level(0, 30, 7.0)]
        deploys.append(_deploy("payments-service", -3, "Adjust charge request handling"))
        phases = [
            phase(
                0,
                30,
                [(_PAY_LOCAL, 1.0)],
                {"instance": labels_even, "rtype": [("charge", 0.95), ("refund", 0.03), ("capture", 0.02)]},
            )
        ]
    payments = {"error_rate": errors(ops, jitter=0.003 if candidate == "B" else 0.015), "error_phases": phases}
    return artifact("sx-n04", version, {"payments-service": payments}, deploys)


# ---------------------------------------------------------------------------
# sx-n07: near-onset change and warning (inventory-service)
# ---------------------------------------------------------------------------

WARN_TEXT = "stock cache refresh slow: lookup exceeded 250ms"


def sx_n07(candidate: str, version: str) -> dict[str, Any]:
    """A: a change shipped shortly before. B: periodic work competing for a resource. C: data growth.

    Deviations: for C the rise is steep late in the window (a power curve) because the design asks both for a
    gradual rise of 3x or more over six hours and for the ONSET mean to be at least twice the PRE mean.
    """
    deploy_minute = -4 if candidate == "A" else -25
    deploys = [_deploy("inventory-service", deploy_minute, "Speed up stock reservations with batched lookups")]
    latency_ops: list[dict[str, Any]] = []
    size_ops: list[dict[str, Any]] = []
    markers: list[dict[str, Any]] = [{"level": "WARN", "text": WARN_TEXT, "per_tick": 1}]
    if candidate == "A":
        latency_ops = [level(-3, 30, 3.0)]
    elif candidate == "B":
        latency_ops = [periodic(0, 30, 5.0, 15, 5)]
        markers.append(
            {
                "level": "INFO",
                "text": "scheduled stock reconciliation started",
                "start": 0,
                "end": 30,
                "at": [0, 15, 30],
            }
        )
    else:
        latency_ops = [ramp(-360, 30, 1.0, 20.0, 8.0)]
        size_ops = [ramp(-720, 0, 1.0, 1.8), level(0, 30, 1.8)]
    inventory = {
        "latency_p50_ms": latency(latency_ops),
        "extra_series": {"data_size": {"base": 1000.0, "jitter_rel": 0.01, "ops": size_ops}},
        "markers": markers,
    }
    return artifact("sx-n07", version, {"inventory-service": inventory}, deploys)


# ---------------------------------------------------------------------------
# sx-n09: two services
# ---------------------------------------------------------------------------

LAG_MINUTES = 4


def sx_n09(candidate: str, version: str, origin_service: str | None = None) -> dict[str, Any]:
    """The fault starts in one service (A checkout, B inventory, C payments) and a second one shows symptoms.

    For A the second service is the one checkout's retries load (A_LOADED_SERVICE); for B and C it is checkout.
    `origin_service`, when given, must agree with the candidate.
    """
    origin = ORIGINS[candidate]
    if origin_service is not None and origin_service != origin:
        raise ValueError("origin_service disagrees with the candidate")
    other = A_LOADED_SERVICE if candidate == "A" else "checkout-service"

    own_errors = {
        "checkout-service": "Unhandled exception while processing checkout request for order {order_id}",
        "inventory-service": "Stock reservation failed: backend response exceeded 5000ms for order {order_id}",
        "payments-service": "Payment provider request failed: upstream returned 502 for order {order_id}",
    }
    services: dict[str, Any] = {
        origin: {
            "error_rate": errors([level(0, 30, 20.0)]),
            "latency_p50_ms": latency([level(0, 30, 3.0)]),
            "error_phases": [phase(0, 30, [(own_errors[origin], 1.0)])],
        }
    }
    if candidate == "A":
        services[other] = {
            "request_count": requests([level(LAG_MINUTES, 30, 1.8)]),
            "error_rate": errors([level(LAG_MINUTES, 30, 15.0)]),
            "latency_p50_ms": latency([level(LAG_MINUTES, 30, 2.5)]),
            "error_phases": [phase(LAG_MINUTES, 30, [("Request failed under high load for order {order_id}", 1.0)])],
        }
        checkout_text = [
            ("Unhandled exception while processing checkout request for order {order_id}", 0.9),
            ("Request to payment dependency retried dependency=payments-service order {order_id}", 0.1),
        ]
        services["checkout-service"]["error_phases"] = [phase(0, 30, checkout_text)]
    else:
        dependency = origin
        services[other] = {
            "error_rate": errors([level(LAG_MINUTES, 30, 15.0)]),
            "latency_p50_ms": latency([level(LAG_MINUTES, 30, 2.5)]),
            "error_phases": [
                phase(
                    LAG_MINUTES,
                    30,
                    [
                        ("Request to dependency failed dependency=" + dependency + " order {order_id}", 0.85),
                        ("validation error on request body", 0.15),
                    ],
                )
            ],
        }
    return artifact("sx-n09", version, services)


GENERATORS = {"sx-n02": sx_n02, "sx-n04": sx_n04, "sx-n07": sx_n07, "sx-n09": sx_n09}
