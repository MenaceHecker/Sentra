# Sentra 2.0: Do More Agents Actually Help?

> Window: Dec 14 to Dec 31, 2026 · Budget: about 2.5 to 3 hours a day, Dec 25 off (an estimate)
> Related: [`spec.md`](spec.md) · [`progress.md`](progress.md) · [`../README.md`](../README.md)

---

## 1. Goal and starting point

Sentra v1 is deployed. It has read-only tools, a code-enforced approval gate, a streaming UI, and an evaluation that scored 12/12 correct on 6 scenarios. That set was too easy to tell designs apart.

v2 asks one question: **do more agents actually help?** To answer it, v2 first makes the test harder, then compares three designs on the same footing.

| Mode | Name | Design |
|------|------|--------|
| A | Baseline | The current single-agent orchestrator |
| B | Graph | LangGraph with Planner, Tool-User, Critic and bounded revision |
| C | Crew | Mode B plus a CrewAI team of competing investigators |

### What counts as success

- A public, reproducible comparison of A, B and C on 15 scenarios, with raw output.
- A finding on accuracy, cost and latency, whichever way it comes out. "More agents did not help" is a valid result.
- The approval gate is unchanged and still enforced in code in every mode.

---

## 2. Requirements

| # | Requirement |
|---|-------------|
| R1 | A switch selects the mode. All modes use the same model, tools and incidents. |
| R2 | At least 15 scenarios: the existing 6, plus 9 new ones that are ambiguous, conflicting, red-herring or two-service cases. |
| R3 | Hold 5 of the new scenarios back until the final run. The other 4 new ones plus the original 6 are the development set (10 scenarios). |
| R4 | Each scenario has a structured answer key listing the true cause and the forbidden false causes. Agents never see answer keys. |
| R5 | Side-effecting tools stay `proposed` until a human approves, in every mode. |
| R6 | Per run, record: accuracy, false causes, citation integrity, confidence, latency, tokens, cost. |
| R7 | Limits per investigation: 2 revisions and 25 model calls. |

### Metric definitions to pin down in Phase 1

The plan names the metrics but not their exact scoring. Decide and write these down before the first baseline run, so they cannot drift later:

- **Accuracy:** the reported root cause matches the answer key's true cause (define the match rule: exact label, or a rubric).
- **False cause:** the report asserts any cause the key lists as forbidden.
- **Citation integrity:** every cited log line, metric or deploy exists in the tool output the agent actually received.
- **Confidence:** the agent's stated confidence, kept so it can be compared against correctness.
- **Latency / tokens / cost:** wall-clock time and provider-reported usage per investigation.

---

## 3. Agents inside the product

| Agent | Job | Built with |
|-------|-----|------------|
| Coordinator | State, routing, limits | LangGraph code, no model |
| Planner | Investigation checklist | LangGraph node |
| Tool-User / Connector | Logs, metrics, deploys, runbooks | The existing tool layer |
| Critic / Evaluator | Rejects weak or unsupported causes | LangGraph conditional edge |
| Executor | Runs approved actions only | The existing `execute_approved_call()` |

Mode C adds three read-only specialist investigators (application, database, deploy) that compete, with the Critic choosing between their conclusions.

### Design rules

- The Coordinator is plain code, not a model call. It enforces the 2-revision and 25-call limits.
- The Executor is never reachable from an agent. Approval stays a separate, human-triggered endpoint.
- Every timeline step records which mode and which agent produced it.

---

## 4. ChatGPT and Claude agents for building

These help build Sentra. They are not the models running inside it.

| Role | Agent | Prompt to start with |
|------|-------|----------------------|
| Planner | Codex | Read the README, spec and plans.md. Break this phase into tasks with acceptance tests. No code. |
| Executor | Claude Code | Implement task N on a new branch. Do not change the approval gate. Run tests. |
| Critic | Codex code review (a different model from the Executor) | Find bugs, answer-key leaks, approval bypasses and unfair comparisons in this diff. |
| Tool-User / Connector | ChatGPT agent features or Codex | Walk through the demo flow and report failures. Use a test account; approve only simulated actions. |
| Coordinator | You | Keep `TASKS.md`, `AGENTS.md` (project rules) and a decision log. Merge only when checks pass. |

Notes:

- Codex plans and Claude Code executes. Codex does the lighter work (planning and review), Claude Code does the implementation.
- ChatGPT and Codex share one Plus usage allowance. Planning and review are lighter than implementation, so it should stretch further.
- Keep the Critic a different model from the Executor, so Claude Code's work is never reviewed only by Claude Code.
- If Codex runs low, ChatGPT takes over planning and review.
- Claude Code reads `CLAUDE.md`; Codex reads `AGENTS.md`. Keep the shared rules in `AGENTS.md` and point `CLAUDE.md` at it, so both agents follow the same rules.
- Do not paste secrets into any of them.

---

## 5. Models, tools and cost

- **Runtime model:** add a Claude adapter behind the existing LLM abstraction and use the Max API credits. Link a Claude Console organization; those credits do not cover Claude Code. Try Claude Haiku 5.5 for all three modes.
- **Baseline rerun:** rerun Mode A on that model. The old Gemini numbers are not a fair comparison.
- **Stack:** existing FastAPI, Next.js, Postgres and pgvector, plus LangGraph, CrewAI and pytest. Pin versions. Isolate CrewAI if its dependencies clash.
- **Hosting:** check current Railway, Vercel and Supabase limits before the public launch.

### Cost control

- Final run is 135 runs (15 scenarios x 3 modes x 3 repeats). Run one first and check its cost, then extrapolate before launching the rest.
- Mode C will be the most expensive. Estimate it from the first Mode C run before committing to full repeats.
- The 25-model-call cap bounds worst-case cost per run.

---

## 6. Phases

### Phase 1: Harder benchmark (Dec 14 to 19)

Tasks:

- [ ] Create the `v2` branch.
- [ ] Add `AGENTS.md` (project rules) and start `TASKS.md` and the decision log.
- [ ] Add the Claude adapter behind the LLM abstraction.
- [ ] Write the metric definitions from section 2.
- [ ] Write 9 new scenarios in `simulated-system`: ambiguous, conflicting, red-herring, and two-service cases.
- [ ] Write a structured answer key for every scenario, old and new (true cause, forbidden false causes). Keep keys out of anything the agents can read.
- [ ] Fix state reset between runs, so one run cannot leak into the next.
- [ ] Choose the 5 held-back scenarios and mark them so they are skipped until Phase 4.
- [ ] Rerun Mode A on the Claude adapter, 3 times per development scenario (10 x 3 = 30 runs).

**Exit check:** baseline recorded, and every failure has been read.

### Phase 2: LangGraph (Dec 20 to 23)

Tasks:

- [ ] Port the orchestrator to LangGraph, reusing the existing tools and streaming events.
- [ ] Add the Planner node (investigation checklist).
- [ ] Add the Critic as a conditional edge that rejects weak or unsupported causes.
- [ ] Add the limits: 2 revisions, 25 model calls, enforced by the Coordinator.
- [ ] Keep approval as a separate human-triggered endpoint.
- [ ] Wire the mode switch so A and B run through the same entry point.

**Exit check:** the old approval and prompt-injection tests pass in Mode B.

### Phase 3: CrewAI (Dec 24 to 28, Dec 25 off)

Tasks:

- [ ] Add application, database and deploy investigators with read-only tools.
- [ ] Add the competition step, with the Critic choosing between investigator conclusions.
- [ ] Show which mode and which agent produced each timeline step in the UI.
- [ ] Isolate CrewAI dependencies if they clash with the rest of the stack.
- [ ] Confirm the approval gate holds in Mode C.

**Exit check:** Mode C completes all development scenarios.

### Phase 4: Compare and publish (Dec 29 to 31)

Tasks:

- [ ] Freeze prompts. No changes after this point.
- [ ] Run one investigation and check its cost.
- [ ] Run all 3 modes on all 15 scenarios, 3 times each (135 runs).
- [ ] Report held-back results separately from development results.
- [ ] Update the README with results, method and tradeoffs.
- [ ] Record a demo video.
- [ ] Publish the results, raw output and video, then post.

**Exit check:** results, raw output and video are public.

---

## 7. Schedule at a glance

| Dates | Phase | Output |
|-------|-------|--------|
| Dec 14 to 19 | 1: Harder benchmark | 15 scenarios, answer keys, Claude adapter, Mode A baseline |
| Dec 20 to 23 | 2: LangGraph | Mode B with Planner, Critic, limits |
| Dec 24 to 28 | 3: CrewAI | Mode C with three investigators, agent attribution in UI |
| Dec 29 to 31 | 4: Compare and publish | 135-run results, README, demo, post |

Dec 25 is off. At 2.5 to 3 hours a day this is roughly 40 to 50 working hours in total.

---

## 8. If you fall behind

Cut in this order:

1. UI changes.
2. Repeats. State the smaller sample plainly.
3. Mode C. Publish A against B and add the crew in January.

**Never cut:** the approval tests, or the held-back scenarios.

---

## 9. Risks and guardrails

| Risk | Guardrail |
|------|-----------|
| Answer-key leak into agent context | Keys live outside the agent-readable path. Claude Code review checks for leaks on every diff. |
| Unfair comparison between modes | Same model, tools, incidents and prompts-freeze date for all modes. |
| State bleeding between runs | Reset state before every run. Verify with a repeat-run test. |
| Approval bypass in a new mode | Run the old approval and injection tests in every mode, in CI. |
| Dependency clash from CrewAI | Pin versions. Isolate CrewAI if needed. |
| Cost surprise on the 135-run sweep | Run one first, extrapolate, then launch. |
| Tuning on the held-back set | Held-back scenarios are not run until Phase 4. |
| Hosting limits hit at launch | Check Railway, Vercel and Supabase limits before going public. |
| Allowance runs out mid-build | ChatGPT takes over planning and review if Codex is low. |

---

## 10. Building workflow

- Keep one decision log. Record every choice that affects comparability (metric rules, scenario selection, prompt freeze).
- One branch per task. Merge only when checks pass.
- Phase work follows the same loop: Codex breaks it into tasks with acceptance tests, Claude Code implements, Codex reviews the diff, you merge.
- Never paste secrets into any assistant.

---

## 11. Post and resume (fill in real results)

**Resume:** Extended a deployed incident copilot with LangGraph and CrewAI and benchmarked 3 agent designs on 15 simulated incidents; [your finding on accuracy, cost and latency].

**LinkedIn:** My incident agent scored 12/12, so I made the test harder. Then I checked whether adding more agents helped.

Fill in the bracketed finding only after the Phase 4 run, with the real numbers.

---

## 12. Open questions

These are not settled by this plan. Decide them early in Phase 1 and record them in the decision log:

- Which 5 of the 9 new scenarios are held back, and how are they hidden from development?
- What is the exact match rule for accuracy?
- Is the Mode C competition resolved by the Critic, a vote, or a score?
- Does the 25-call limit count Critic and Planner calls, or only Tool-User calls?
- What cost ceiling stops the 135-run sweep?
