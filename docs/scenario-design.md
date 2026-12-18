# Sentra 2.0 scenario design

> Status: design contract for [`TASKS.md`](TASKS.md) item 4. Design only: no simulator code, no answer keys, no agent runs.
> Membership lives in [`../backend/evaluation/scenario_manifest.json`](../backend/evaluation/scenario_manifest.json). Scoring rules are in [`benchmark-method.md`](benchmark-method.md).

## 0. Handling of this document

This file is committed for people and for the coding agents that build and review fixtures. **It is not investigator context.** It describes, for each development scenario, the evidence that separates the candidate explanations, and that is an answer shortcut for anyone who also knows which candidate a fixture realises.

- It must never be mounted into, copied into, or reachable from the backend or simulator at runtime.
- It must never be ingested, embedded or retrieved (not into runbooks, not into pgvector, not into any search index).
- It must never appear in a prompt, tool output, incident field, evidence record or any text an investigator can read.
- It must not be given to any investigator agent, in any mode, as context.
- Item 5's canary test and item 9's request-capture check must cover this file: a sentence from it is planted as a canary and must never appear in captured model requests or retrieved content.

The doc does not say which candidate each fixture realises. That is recorded only in the human-controlled design artifact and the evaluator-only keys (item 5).

---

## 1. The 15 scenarios

| Group | Count | IDs | Split |
|-------|-------|-----|-------|
| Existing | 6 | `checkout-500s`, `payments-timeout`, `inventory-oom`, `checkout-slow-carrier`, `payments-bad-credentials`, `inventory-db-lock` | development |
| New, development | 4 | `sx-n02`, `sx-n04`, `sx-n07`, `sx-n09` | development |
| New, held back | 5 | `sx-n01`, `sx-n03`, `sx-n05`, `sx-n06`, `sx-n08` | held back |

Total: 15 unique IDs, 10 development and 5 held back.

- New IDs are opaque: no service, symptom or cause in the ID, and no split in the ID. The numbers are not in split order.
- Manifest titles for all nine new entries use one scheme (`Incident report N`, with N the number in the ID), so a title says nothing about split or content. The agent-facing intake title is a separate thing, specified per scenario below for development and authored by a human for held-back.
- Membership is frozen as of manifest version 1, before any agent run. Changing it needs a new manifest version and a decision-log entry.
- Held-back scenarios are not run, tuned against or inspected by an agent before the final run (AGENTS.md rule 7).

### Known disclosure in the existing six

The six existing IDs, and the titles and descriptions in `simulated-system/app/scenarios.py`, describe their causes. The current harness also builds the incident title as `[eval] {scenario_id} run N`, and that title goes to the model. So for the existing six, an investigator can read a cause-bearing ID. This task changes no code, so it is recorded for item 8: the harness should create incidents with a neutral title and keep the scenario ID out of anything the agent reads. The scenario list endpoint also returns the descriptions, which is a second route to check.

---

## 2. Specification template and conventions

Every new scenario spec has these parts.

| Part | Content |
|------|---------|
| Intake | The incident title and description the agent receives. Symptoms only: what users or dashboards show, with times. No cause, no remedy, no elimination of any candidate. |
| Candidate explanations | A neutral, unranked list the investigator must tell apart. Which one the fixture realises is not stated. |
| Fixed assertions | Observations that must hold for **every** realisation, with concrete tools, windows and thresholds. |
| Candidate table | For each discriminating observable: the query, and the value it must have **if** each candidate is the one realised. A fixture test asserts only the column for its realised candidate. The candidate is chosen by the human. |
| Reproducibility | What is fixed so two runs produce equivalent evidence. |
| Human-owned | The causal annotation and the causal sufficiency check. Not in this file. |

### 2.1 What the existing tools return

Assertions are written against what the tools actually return today. Checked against `backend/app/tools/read_only.py`, `schemas.py` and `simulated-system/app/generator.py`.

| Tool | What it can do |
|------|----------------|
| `get_metrics(service, metric_name, start_time, end_time)` | One point per simulator tick. Existing `metric_name` values: `request_count` (requests in that tick, not per second), `error_rate` (fraction of those requests that failed, 0 to 1), `latency_p50_ms`. Other names work if the fixture emits them. No aggregation: callers see raw points. |
| `query_logs(service, start_time, end_time, level, limit)` | Newest first, at most `limit` lines, and `limit` is capped at 500. Fields: `timestamp`, `level`, `message`, `trace_id`. **No message filter and no other fields.** |
| `get_recent_deploys(service, start_time, end_time, limit)` | Newest first, `limit` capped at 100. |
| `get_service_status(service)` | Looks only at the **latest** `error_rate` point at call time: `degraded` if it is above 0.1, otherwise `healthy`. Latency is ignored. |
| `search_runbooks(query, top_k)` | Top `top_k` runbook sections. |

Consequences used throughout:

- **Message filtering is client-side.** Where a design says "filter", the reader selects lines by text after `query_logs` returns. Any structured field (`instance`, `provider_status`, `request_type`, `dependency`) is a `key=value` token inside the message text, not a log field.
- **Counts must not be truncated.** Every assertion that counts log lines uses a bounded bucket and also asserts the returned `count` is below the `limit` it passed (500). If a bucket would reach the cap, its width is shortened. Item 7 sets bucket widths from the simulator's tick interval.
- **Log-to-metric relationship.** The simulator emits one ERROR line per failed request, so the ERROR lines in a tick equal `round(request_count x error_rate)`. Failure rate over a bucket is `ERROR lines / sum(request_count)` over the same bucket's ticks. INFO lines are about 5% of requests and are not a success count.
- **Failed and successful requests** per tick match the emitted lines: failed = `round(request_count x error_rate)`, successful = `request_count - round(request_count x error_rate)`, both whole numbers. A bucket's counts are the sums over its ticks, from `get_metrics` on both metrics. Rounding per tick can move a bucket's log-counted failure rate by up to about 0.017 from the mean `error_rate` (half a request out of the 30-request minimum), so rate ranges are asserted on the `error_rate` points, widened by the 0.02 jitter, and the logs are checked against the metrics by exact count equality rather than by a rate range.
- **Status** says `degraded` only when the latest `error_rate` point exceeds 0.1. Assertions about status are therefore tied to `error_rate`, and are stated for the latest point.

### 2.2 Conventions

- `T0` is the injection time. Every time is `T0` plus a fixed offset.
- **Windows:** `PRE` is `T0-60m` to `T0-5m`. `ONSET` is `T0` to `T0+30m`. **Sample buckets** for log assertions are `S1` = `T0+5m..T0+10m`, `S2` = `T0+15m..T0+20m`, `S3` = `T0+25m..T0+30m`.
- **Within tolerance** compares window means. For `error_rate` it is within 0.02 absolute of the `PRE` mean (the simulator's own jitter). For other metrics it is within 15% of the `PRE` mean. Single points are not compared.
- **Onset** of a series is the first minute whose rolling 3-minute mean is at least 2x the `PRE` mean (for `error_rate`, at least 0.04 above it) and stays there for the rest of `ONSET`.
- **Metric names:** `ERR` = `error_rate`, `REQ` = `request_count`, `LAT` = `latency_p50_ms`. Two extra series are emitted by the fixture where a design needs them: `dependency_latency_ms` and `data_size`. They need no new tool, but they need simulator support (item 7).
- **History:** windows longer than the live ticking history need back-filled points, and a deploy older than the seeded history needs a seeded entry. Both are item 7 work. The seeded deploy history already puts the latest deploy at least 7 hours before the start.
- The fixture's random generators use a fixed seed per scenario.
- Evidence is never labelled "the cause", "forbidden" or "false cause" in any runbook, log line, tool output, title or description. Plausible-looking items (a true deploy, a true warning) are real evidence and are not annotated.

---

## 3. Development designs

The four designs together cover ambiguity, conflicting signals, a plausible near-onset change, and a cross-service investigation. Services are the three existing ones.

### 3.1 `sx-n02`: ambiguity

**Covers:** first-level evidence that several explanations fit.

**Intake**
- Title: Intermittent order failures since early afternoon
- Description: A share of customers report that placing an order fails and works on retry. Support first noticed it around 13:00. No one has reported a full outage.

**Candidates** (unranked): A. a recent change to the service's own behaviour. B. load on the service has risen past what it comfortably handles. C. a dependency the service calls has become unreliable. Service under investigation: `checkout-service`.

**Fixed assertions**
1. `get_metrics(checkout-service, error_rate, PRE)` mean is at most 0.03. Over `T0+5m..T0+30m` the mean is between 0.13 and 0.20, and onset falls in `T0..T0+3m`.
2. `get_service_status(checkout-service)` evaluated on a latest point in `T0+15m..T0+30m` returns `degraded`, which follows from assertion 1 (every point is above 0.1 because the mean is at least 0.13 with 0.02 jitter).
3. In each of `S1`, `S2`, `S3`: the mean of the `error_rate` points in the bucket is between 0.11 and 0.22 (the 0.13 to 0.20 window mean widened by the 0.02 jitter). `query_logs(checkout-service, ERROR, bucket, limit 500)` returns a count below 500 that equals the sum over the bucket's ticks of `round(request_count x error_rate)` exactly, which checks logs against metrics without relying on a rate range. The bucket has at least 1 ERROR line and at least 1 successful request, where successful requests are the bucket's `sum(request_count)` minus its ERROR lines.
4. `get_recent_deploys(checkout-service, limit 10)` returns at least 6 entries.

**Candidate table**

| Observable | Query | If A | If B | If C |
|------------|-------|------|------|------|
| Latest deploy time | `get_recent_deploys(checkout-service)` | one deploy at `T0-3m` | latest deploy at least 6h before `T0` | latest deploy at least 6h before `T0` |
| Request count | `get_metrics(checkout-service, request_count, T0-20m..T0+30m)` | window mean within tolerance of `PRE` mean | window mean at least 40% above `PRE` mean, rise starting between `T0-10m` and `T0` | window mean within tolerance of `PRE` mean |
| Dependency latency | `get_metrics(checkout-service, dependency_latency_ms, T0-20m..T0+30m)` | `ONSET` mean within tolerance of `PRE` mean | `ONSET` mean within tolerance of `PRE` mean | `ONSET` mean at least 3x the `PRE` mean, starting at `T0` |
| Error text | `query_logs(checkout-service, ERROR, S1..S3)`, text selected client-side | at least 90% of lines share one message not present in `PRE` | at least 90% are timeout or queue-full messages across at least 3 request types | at least 60% carry `dependency=...` naming a failed call |

**Reproducibility:** fixed seed; deploy time, request-count shape and dependency latency are constants per realisation. Assertions 1 to 4 hold whichever candidate is chosen, so no single tool call gives the answer.

**Human-owned:** which candidate this fixture realises, and whether the table is sufficient to tell the three apart.

### 3.2 `sx-n04`: conflicting signals

**Covers:** sources that disagree with each other, with three candidates that each need separate evidence.

**Intake**
- Title: Some card payments failing, others succeeding
- Description: Finance sees a mix of successful and declined card payments in the last few hours. Customers who retry sometimes succeed. Nothing was announced as changed.

**Candidates** (unranked): A. a credential or configuration problem affecting part of the traffic. B. an intermittent problem on the payment provider's side. C. a change to the service's own behaviour. Service under investigation: `payments-service`. Structured detail is carried as tokens in ERROR message text: `provider_status=`, `instance=`, `request_type=`.

**Fixed assertions**
1. `error_rate` over `ONSET`: mean between 0.06 and 0.09, and every point at most 0.1 (the simulator's jitter of 0.02 keeps a 0.07 mean under 0.1). So the status tool returns `healthy` for a latest point anywhere in `ONSET`.
2. In each of `S1`, `S2`, `S3`: the mean of the `error_rate` points in the bucket is between 0.04 and 0.11 (the 0.06 to 0.09 window mean widened by the 0.02 jitter), about 4 to 11 times the 0.01 baseline. The returned ERROR count is below 500 and equals the sum over the bucket's ticks of `round(request_count x error_rate)` exactly. The signal that conflicts is therefore "status says healthy" against "a sustained share of requests are failing in the logs".
3. `search_runbooks("payment failures", top_k 5)` returns at least one section that names both a provider outage and a credential or configuration problem as possible reasons.
4. At least 50% of 5-minute buckets in `ONSET` contain at least 1 ERROR line.

**Candidate table**

| Observable | Query | If A | If B | If C |
|------------|-------|------|------|------|
| Failure type | ERROR lines in `S1..S3`, token `provider_status=` | at least 90% are 401 or 403 | at least 90% are 5xx or `timeout` | at least 90% have no `provider_status` token (local exception) |
| Concentration key | same lines, token `instance=` | at least 90% on one label | no label above 40%, at least 3 labels | no label above 40%, at least 3 labels |
| Time pattern | `get_metrics(payments-service, error_rate, ONSET)`, 5-minute window means | each window mean within 20% of the `ONSET` mean | at least 2 bursts of 5 minutes or more at 1.5x the `ONSET` mean, separated by gaps of 2 to 3 minutes at baseline | each window mean within 20% of the `ONSET` mean |
| Deploy timing | `get_recent_deploys(payments-service)` | latest deploy at least 6h before `T0`, no elevated `error_rate` between it and `T0` | latest deploy at least 6h before `T0`, no elevated `error_rate` between it and `T0` | one deploy at `T0-3m`, `error_rate` at baseline before it |
| Request type | same lines, token `request_type=` | no single type above 60% | no single type above 60% | at least 90% on one type |

The first row separates all three candidates. The others confirm it, so no row relies only on subset concentration or only on deploy timing.

**Reproducibility:** fixed seed; share per instance label, burst times and deploy offset are constants per realisation.

**Human-owned:** which candidate this fixture realises, and which of the disagreeing signals is the misleading one.

### 3.3 `sx-n07`: near-onset change and warning

**Covers:** a plausible-looking change and a warning near the onset, whose relevance the investigator has to establish.

**Intake**
- Title: Stock reservations slower than usual this morning
- Description: Warehouse staff say reserving stock at checkout takes noticeably longer since early morning. Orders still complete.

**Candidates** (unranked): A. a change shipped shortly before the slowdown. B. periodic or background work competing for the same resource. C. growth in the amount of data the service handles. Service under investigation: `inventory-service`.

**Fixed assertions**
1. `get_metrics(inventory-service, latency_p50_ms, ONSET)` mean is at least 2x its `PRE` mean, and `error_rate` mean is at most 0.03 over `ONSET`.
2. `get_service_status(inventory-service)` is `healthy` for a latest point in `ONSET`, since latency does not enter the status tool. This is deliberate: the status view looks fine while latency is not.
3. `get_recent_deploys(inventory-service)` contains one deploy in `T0-30m..T0`, whose message mentions reservations.
4. A WARN message containing the text `stock cache refresh` is selected client-side from `query_logs(inventory-service, WARN, bucket, limit 500)`. Its count per 5-minute bucket is within tolerance of the `PRE` count in each of `S1`, `S2`, `S3`, in every realisation, and each query returns a count below 500.

**Candidate table**

| Observable | Query | If A | If B | If C |
|------------|-------|------|------|------|
| Shape of latency | `get_metrics(inventory-service, latency_p50_ms, T0-6h..T0+30m)` | a step within 2 minutes of the deploy time, flat otherwise | at least 3 repeating peaks at a fixed interval between 15 and 25 minutes; mean in the 10 minutes before and after the deploy within tolerance | a gradual rise of at least 3x over the 6 hours before `T0`, no step at the deploy time |
| Size trend | `get_metrics(inventory-service, data_size, T0-12h..T0)` | window mean within tolerance of its start | window mean within tolerance of its start | rises by at least 1.5x over the window |
| Scheduled task lines | INFO lines in `T0..T0+30m` containing `scheduled`, selected client-side | none | one line within 1 minute of each latency peak | none |

**Reproducibility:** fixed seed; peak interval and height, trend slope, warning rate and deploy offset are constants per realisation. Assertion 4 holds by construction. The 6h and 12h windows use back-filled points (item 7).

**Human-owned:** which candidate this fixture realises, and whether the deploy or the warning line is related to the slowdown.

### 3.4 `sx-n09`: two services

**Covers:** symptoms that appear in more than one service, where the investigator has to establish which service they start in.

**Intake**
- Title: Checkout feels slow and flaky for many customers
- Description: Customers report that checkout is slow and sometimes errors out. Reports started in the late afternoon.

**Candidates** (unranked): A. the problem starts inside `checkout-service`. B. it starts in `inventory-service` and checkout is downstream. C. it starts in `payments-service` and checkout is downstream.

**Realisation shape.** Exactly one service is the origin. The affected pair is the origin plus one other service: checkout when the origin is inventory or payments, or checkout plus the service its retries load when the origin is checkout. The third service is unaffected. Which service is which is recorded only in the human-controlled artifact. The observables below are always queried on **all three named services**, so a reader does not need to know the mapping.

**Fixed assertions**
1. `error_rate`, `latency_p50_ms` and `request_count` series exist for all three services over `PRE` and `ONSET`.
2. For the unaffected service, the `error_rate` and `latency_p50_ms` `ONSET` means are within tolerance of their `PRE` means, and the latest `error_rate` point is at most 0.1.
3. For the affected pair, the onsets (defined on `error_rate`) differ by at least 2 and at most 6 minutes. Order is asserted for the affected pair only.
4. `get_recent_deploys` across the three services returns at most one deploy in `T0-30m..T0+2m`.
5. Every observable below is a result of the existing tools.

**Candidate table** (each row queries all three services unless stated)

| Observable | Query | If A | If B | If C |
|------------|-------|------|------|------|
| Earliest onset | `error_rate` onset in `checkout-service`, `inventory-service`, `payments-service` | checkout first | inventory first | payments first |
| Checkout error text | ERROR lines in `S1..S3` of `checkout-service`, token `dependency=` | at most 20% of lines carry `dependency=` | at least 60% carry `dependency=inventory-service` | at least 60% carry `dependency=payments-service` |
| First non-baseline error message | ERROR lines `T0-10m..T0+10m` in all three services; earliest line whose text is not one of the two baseline messages (`request to downstream dependency failed, retrying`, `validation error on request body`) | checkout | inventory | payments |
| Amplification | `request_count` `ONSET` mean divided by `PRE` mean, for `inventory-service` and for `payments-service` | the larger of the two ratios is at least 1.5, and that service's `error_rate` onset follows checkout's | both ratios at most 1.2 | both ratios at most 1.2 |

**Reproducibility:** onset in the origin is `T0`; onset in the other affected service is `T0` plus a fixed lag between 2 and 6 minutes; retry multiplier and error rates per service are constants; injection order across services does not change the evidence. Injecting faults in two services at once uses the existing per-service injection mechanism, repeated.

**Human-owned:** which service is the origin, which services show only downstream symptoms, and which services or deploys count as forbidden causes.

---

## 4. Held-back placeholders

Five held-back entries exist in the manifest: `sx-n01`, `sx-n03`, `sx-n05`, `sx-n06`, `sx-n08`. Their manifest titles use the same scheme as the development ones (`Incident report N`).

| ID | Manifest title | Authoring status |
|----|----------------|------------------|
| `sx-n01` | Incident report 1 | unspecified |
| `sx-n03` | Incident report 3 | unspecified |
| `sx-n05` | Incident report 5 | unspecified |
| `sx-n06` | Incident report 6 | unspecified |
| `sx-n08` | Incident report 8 | unspecified |

- This file and the manifest contain no symptoms, services, causes or evidence for them.
- Their agent-facing intake titles are authored by a human, in the same symptom-only style as section 3, and must not reveal the split or any candidate.
- Their specifications, fixtures and keys are written and stored outside routine development context.
- Held-back fixtures get deterministic validation without an agent run (TASKS.md item 7).

### Completion status for item 4

**Item 4 is not fully complete.** The membership is frozen and the four development designs are drafted, but the five held-back specifications are unresolved. The item stays open until a human has authored them outside the repo and each manifest entry's `authoring_status` has moved past `unspecified`. Items 5 and 7 cannot finish for the held-back five until then.

---

## 5. What a human must still do, and what item 7 inherits

Human:

- Choose which candidate each of the four development fixtures realises, record the forbidden causes, and check that each candidate table is causally sufficient to separate them. This goes in the human-controlled design artifact, not in this file.
- Author the five held-back specifications privately, with the same template, and keep them out of routine development context.
- Review the final intake titles and descriptions for any diagnosis, hint or elimination of a candidate.
- Decide how the harness hides cause-bearing IDs for the existing six (section 1).

Inherited by item 7 (simulator work, not new tools):

- Emit the extra series `dependency_latency_ms` and `data_size`.
- Put `key=value` tokens (`instance=`, `provider_status=`, `request_type=`, `dependency=`) in log message text, and add the WARN and INFO marker lines the designs name.
- Back-fill metric history beyond the live window (6h and 12h windows), and seed a deploy older than the existing seeded history if a design needs one.
- Set log bucket widths from the tick interval so bucket counts stay below the 500-line cap.

---

## 6. Checks for this task

- The manifest parses as JSON, has exactly 15 unique IDs, six existing and development, four new development, five held back.
- New IDs and manifest titles contain no diagnosis and no split.
- No evidence in this file is labelled as a cause or a forbidden cause.
- This file is excluded from every runtime and retrieval path (section 0).
- Assertions are written against the real tool behaviour in section 2.1.
