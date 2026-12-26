"""The four development designs, realised by the generic candidate generators.

Every candidate of every design is built from synthetic decisions only (a candidate letter), rendered
by the simulator's real fixture engine, and read the way the diagnostic tools read it. Per design:

  * the fixed assertions hold for every candidate;
  * the realised candidate's column of the candidate table holds;
  * no other candidate's column holds, so the table really tells the three apart.

Nothing here reads a real decision or key.
"""

import pytest

from tests.fixture_support import (
    BUCKETS,
    ONSET,
    PRE,
    World,
    build,
    norm,
    share,
    token_shares,
    top_share,
)

CANDIDATES = ("A", "B", "C")
BASELINE_TEXTS = {"request to downstream dependency failed, retrying", "validation error on request body"}


def within(value: float, reference: float, tolerance: float = 0.15) -> bool:
    return abs(value - reference) <= tolerance * reference


def bucket_lines(w: World, service: str, level: str = "ERROR") -> list[tuple[float, str]]:
    return [line for a, b in BUCKETS.values() for line in w.logs(service, level, a, b)]


def assert_bucket_counts(w: World, service: str, level: str = "ERROR") -> None:
    for a, b in BUCKETS.values():
        found = w.logs(service, level, a, b)
        assert len(found) < 500
        if level == "ERROR":
            assert len(found) == w.expected_error_lines(service, a, b)  # exact, not a rate range


# ---------------------------------------------------------------------------
# sx-n02
# ---------------------------------------------------------------------------

SVC02 = "checkout-service"


def n02_fixed(w: World) -> None:
    assert w.mean(SVC02, "error_rate", PRE) <= 0.03
    assert 0.13 <= w.mean(SVC02, "error_rate", (5, 30)) <= 0.20
    assert w.onset(SVC02) in range(0, 4)
    assert all(v > 0.1 for v in w.values(SVC02, "error_rate", 15, 30))  # status reads degraded
    for a, b in BUCKETS.values():
        assert 0.11 <= w.mean(SVC02, "error_rate", (a, b)) <= 0.22
        errors = w.logs(SVC02, "ERROR", a, b)
        requests = sum(w.values(SVC02, "request_count", a, b - 1e-9))
        assert len(errors) >= 1 and requests - len(errors) >= 1
    assert_bucket_counts(w, SVC02)


def n02_column(w: World, c: str) -> bool:
    deploys = w.deploys(SVC02)
    pre_requests = w.mean(SVC02, "request_count", PRE)
    window = w.values(SVC02, "request_count", -20, 30)
    early = w.values(SVC02, "request_count", -20, -11)
    pre_dep = w.mean(SVC02, "dependency_latency_ms", PRE)
    onset_dep = w.mean(SVC02, "dependency_latency_ms", ONSET)
    lines = bucket_lines(w, SVC02)
    pre_texts = {norm(m) for _, m in w.logs(SVC02, "ERROR", -60, -5)}
    deploy_ok = {"A": len(deploys) == 1 and deploys[0][0] == -3, "B": deploys == [], "C": deploys == []}[c]
    if c == "A":
        top = max({norm(m) for _, m in lines}, key=lambda t: sum(norm(m) == t for _, m in lines))
        text = top_share(lines) >= 0.9 and top not in pre_texts
        load = within(sum(window) / len(window), pre_requests)
        dep = within(onset_dep, pre_dep)
    elif c == "B":
        types = {t for t in token_shares(lines, "request_type") if t}
        slow = sum(("timed out" in m or "queue full" in m) for _, m in lines) / len(lines)
        text = slow >= 0.9 and len(types) >= 3
        rises = sum(window) / len(window) >= 1.4 * pre_requests and within(sum(early) / len(early), pre_requests)
        load, dep = rises, within(onset_dep, pre_dep)
    else:
        text = share(lines, "dependency=") >= 0.6
        load = within(sum(window) / len(window), pre_requests)
        dep = onset_dep >= 3 * pre_dep and within(w.mean(SVC02, "dependency_latency_ms", (-20, -1)), pre_dep)
    return deploy_ok and load and dep and text


# ---------------------------------------------------------------------------
# sx-n04
# ---------------------------------------------------------------------------

SVC04 = "payments-service"


def n04_fixed(w: World) -> None:
    onset_values = w.values(SVC04, "error_rate", *ONSET)
    assert 0.06 <= sum(onset_values) / len(onset_values) <= 0.09
    assert max(onset_values) <= 0.1  # status stays healthy at any latest point
    for a, b in BUCKETS.values():
        assert 0.04 <= w.mean(SVC04, "error_rate", (a, b)) <= 0.11
    assert_bucket_counts(w, SVC04)
    windows = [w.logs(SVC04, "ERROR", a, a + 5) for a in range(0, 30, 5)]
    assert sum(1 for found in windows if found) / len(windows) >= 0.5


def n04_column(w: World, c: str) -> bool:
    lines = bucket_lines(w, SVC04)
    status = token_shares(lines, "provider_status")
    instance = {k: v for k, v in token_shares(lines, "instance").items()}
    rtype = token_shares(lines, "request_type")
    deploys = w.deploys(SVC04)
    on_mean = w.mean(SVC04, "error_rate", ONSET)
    windows = [w.mean(SVC04, "error_rate", (a, a + 4)) for a in range(0, 30, 5)]
    steady = all(within(v, on_mean, 0.2) for v in windows)

    points = dict(w.metric(SVC04, "error_rate", 0, 30))
    cutoff = 0.5 * (on_mean + 0.01)
    runs: list[list[float]] = []  # consecutive minutes at burst level
    gaps: list[int] = []  # minutes at baseline between two bursts
    gap = 0
    for minute in range(0, 31):
        if points[minute] >= cutoff:
            if gap and runs:
                gaps.append(gap)
            if gap or not runs:
                runs.append([])
            runs[-1].append(points[minute])
            gap = 0
        else:
            gap += 1
    bursts = [run for run in runs if len(run) >= 5]
    # Whole bursts of five minutes or more, each averaging at least 1.5x the ONSET mean, with 2 to 3 minute gaps.
    bursty = (
        len(bursts) >= 2 and all(sum(r) / len(r) >= 1.5 * on_mean for r in bursts) and all(2 <= g <= 3 for g in gaps)
    )

    if c == "A":
        kind = status.get("401", 0) + status.get("403", 0) >= 0.9
        spread = max(instance.values()) >= 0.9
        timing = steady
        late = deploys == [] and w.mean(SVC04, "error_rate", PRE) <= 0.03
        mix = max(v for k, v in rtype.items() if k) <= 0.6
    elif c == "B":
        kind = sum(v for k, v in status.items() if k.startswith("5") or k == "timeout") >= 0.9
        spread = max(instance.values()) <= 0.4 and len(instance) >= 3
        timing = bursty
        late = deploys == []
        mix = max(rtype.values()) <= 0.6
    else:
        kind = status.get("", 0) >= 0.9
        spread = max(instance.values()) <= 0.4 and len(instance) >= 3
        timing = steady
        late = len(deploys) == 1 and deploys[0][0] == -3 and w.mean(SVC04, "error_rate", PRE) <= 0.03
        mix = max(rtype.values()) >= 0.9
    return kind and spread and timing and late and mix


# ---------------------------------------------------------------------------
# sx-n07
# ---------------------------------------------------------------------------

SVC07 = "inventory-service"
WARN = "stock cache refresh"


def n07_fixed(w: World) -> None:
    assert w.mean(SVC07, "latency_p50_ms", ONSET) >= 2 * w.mean(SVC07, "latency_p50_ms", PRE)
    assert w.mean(SVC07, "error_rate", ONSET) <= 0.03
    assert max(w.values(SVC07, "error_rate", *ONSET)) <= 0.1
    in_window = [d for d in w.deploys(SVC07) if -30 <= d[0] <= 0]
    assert len(in_window) == 1 and "reservations" in in_window[0][1]
    pre_counts = [sum(WARN in m for _, m in w.logs(SVC07, "WARN", a, a + 5)) for a in range(-60, -5, 5)]
    for a, b in BUCKETS.values():
        found = w.logs(SVC07, "WARN", a, b)
        assert len(found) < 500
        count = sum(WARN in m for _, m in found)
        assert all(within(count, pre, 0.15) for pre in pre_counts)


def n07_column(w: World, c: str) -> bool:
    deploy_minute = w.deploys(SVC07)[0][0]
    series = w.metric(SVC07, "latency_p50_ms", -360, 30)
    by_minute = dict(series)
    base = w.mean(SVC07, "latency_p50_ms", PRE)
    size = [v for _, v in w.metric(SVC07, "data_size", -720, 0)]
    hour = max(1, len(size) // 12)
    start_mean, end_mean = sum(size[:hour]) / hour, sum(size[-hour:]) / hour
    scheduled = [m for m, text in w.logs(SVC07, "INFO", 0, 30, closed=True) if "scheduled" in text]
    quiet = [v for m, v in series if m <= -5 and m not in range(-60, -4)]  # the coarse history, before PRE
    flat = all(within(v, base, 0.4) for v in quiet)

    # A jump is a minute at least twice the one before it; a gradual rise never makes one.
    jumps = [m for m in range(-59, 31) if by_minute[m] >= 2 * by_minute[m - 1]]
    step_at = next((m for m in jumps if m >= -10), None)
    starts = [m for m in jumps if m >= 0]
    around = (
        w.mean(SVC07, "latency_p50_ms", (deploy_minute - 10, deploy_minute)),
        w.mean(SVC07, "latency_p50_ms", (deploy_minute, deploy_minute + 10)),
    )
    first_6h = sum(v for m, v in series if m <= -330) / max(1, sum(1 for m, _ in series if m <= -330))
    last_hour = w.mean(SVC07, "latency_p50_ms", (-60, 0))
    near = (
        w.mean(SVC07, "latency_p50_ms", (deploy_minute - 10, deploy_minute - 1)),
        w.mean(SVC07, "latency_p50_ms", (deploy_minute + 1, deploy_minute + 10)),
    )

    if c == "A":
        shape = step_at is not None and abs(step_at - deploy_minute) <= 2 and flat
        trend = within(end_mean, start_mean)
        lines = scheduled == []
    elif c == "B":
        gaps = {b - a for a, b in zip(starts, starts[1:], strict=False)}
        shape = len(starts) >= 3 and len(gaps) == 1 and 15 <= next(iter(gaps)) <= 25 and within(around[0], around[1])
        trend = within(end_mean, start_mean)
        lines = len(scheduled) == 3 and all(any(abs(s - p) <= 1 for s in scheduled) for p in starts)
    else:
        shape = last_hour >= 3 * first_6h and near[1] <= 1.5 * near[0] and starts == []
        trend = end_mean >= 1.5 * start_mean
        lines = scheduled == []
    return shape and trend and lines


# ---------------------------------------------------------------------------
# sx-n09
# ---------------------------------------------------------------------------

SERVICES = ("checkout-service", "inventory-service", "payments-service")
ORIGIN = {"A": "checkout-service", "B": "inventory-service", "C": "payments-service"}


def affected(w: World) -> dict[str, int]:
    onsets = {s: w.onset(s) for s in SERVICES}
    return {s: o for s, o in onsets.items() if o is not None}


def n09_fixed(w: World) -> None:
    for s in SERVICES:
        for name in ("error_rate", "latency_p50_ms", "request_count"):
            assert w.values(s, name, *PRE) and w.values(s, name, *ONSET)
    onsets = affected(w)
    assert len(onsets) == 2
    (unaffected,) = set(SERVICES) - set(onsets)
    assert abs(w.mean(unaffected, "error_rate", ONSET) - w.mean(unaffected, "error_rate", PRE)) <= 0.02
    assert within(w.mean(unaffected, "latency_p50_ms", ONSET), w.mean(unaffected, "latency_p50_ms", PRE))
    assert w.values(unaffected, "error_rate", 30, 30)[-1] <= 0.1
    first, second = sorted(onsets.values())
    assert 2 <= second - first <= 6
    assert sum(1 for s in SERVICES for m, _ in w.deploys(s) if -30 <= m <= 2) <= 1


def n09_column(w: World, c: str) -> bool:
    onsets = affected(w)
    earliest = min(onsets, key=lambda s: onsets[s])
    checkout_lines = bucket_lines(w, "checkout-service")
    dep = share(checkout_lines, "dependency=")
    first_line = min(
        (
            (m, s)
            for s in SERVICES
            for m, text in w.logs(s, "ERROR", -10, 10)
            if norm(text) not in {norm(t) for t in BASELINE_TEXTS}
        ),
        key=lambda pair: pair[0],
    )[1]
    ratio = {s: w.mean(s, "request_count", ONSET) / w.mean(s, "request_count", PRE) for s in SERVICES[1:]}
    loaded = max(ratio, key=lambda s: ratio[s])
    if c == "A":
        amp = ratio[loaded] >= 1.5 and onsets[loaded] > onsets["checkout-service"]
        text = dep <= 0.2
    else:
        amp = max(ratio.values()) <= 1.2
        text = share(checkout_lines, f"dependency={ORIGIN[c]}") >= 0.6
    return earliest == ORIGIN[c] and first_line == ORIGIN[c] and amp and text


# ---------------------------------------------------------------------------

DESIGNS = {
    "sx-n02": (n02_fixed, n02_column),
    "sx-n04": (n04_fixed, n04_column),
    "sx-n07": (n07_fixed, n07_column),
    "sx-n09": (n09_fixed, n09_column),
}
VARIANTS = [(sid, c) for sid in DESIGNS for c in CANDIDATES]


@pytest.fixture(scope="module")
def worlds() -> dict[tuple[str, str], World]:
    return {(sid, c): build(sid, c) for sid, c in VARIANTS}


@pytest.mark.parametrize(("scenario_id", "candidate"), VARIANTS)
def test_fixed_assertions_hold_for_every_variant(
    worlds: dict[tuple[str, str], World], scenario_id: str, candidate: str
) -> None:
    DESIGNS[scenario_id][0](worlds[(scenario_id, candidate)])


@pytest.mark.parametrize(("scenario_id", "candidate"), VARIANTS)
def test_the_realised_candidates_column_holds(
    worlds: dict[tuple[str, str], World], scenario_id: str, candidate: str
) -> None:
    assert DESIGNS[scenario_id][1](worlds[(scenario_id, candidate)], candidate)


@pytest.mark.parametrize(("scenario_id", "candidate"), VARIANTS)
def test_no_other_candidates_column_holds(
    worlds: dict[tuple[str, str], World], scenario_id: str, candidate: str
) -> None:
    for other in set(CANDIDATES) - {candidate}:
        assert not DESIGNS[scenario_id][1](worlds[(scenario_id, candidate)], other), (scenario_id, candidate, other)
