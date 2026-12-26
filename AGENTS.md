# AGENTS.md: Project rules for Sentra 2.0

These rules apply to every coding agent working in this repo (Codex, Claude Code, ChatGPT). Sentra 2.0 benchmarks three agent designs against each other, so fairness and the approval gate matter more than speed.

Context: [`docs/plans.md`](docs/plans.md) is the plan, [`docs/spec.md`](docs/spec.md) is the product spec, [`docs/progress.md`](docs/progress.md) tracks v1.

## Roles

- Codex plans (tasks and acceptance tests, no code) and reviews diffs.
- Claude Code implements, one task at a time.
- The human coordinator owns `TASKS.md`, this file and the decision log, and decides what merges.

## Handoff loop

1. **Codex plans.** Output is short: a task list capped at 10 lines per task (goal, files, acceptance tests, risks), plus a ready-to-paste prompt for Claude Code. No essays, no code.
2. **Claude Code executes.** It implements the task, runs the checks below, and fixes failures. It ends with a short report and a ready-to-paste review prompt for Codex. It does not commit.
3. **Codex reviews.** Output is a findings list only, ordered by severity, one or two lines each, with file and line. No praise, no restating the diff. If there are no findings, say "No findings".
4. **Human merges** once checks pass and findings are resolved.

## Hard rules

1. **Do not change the approval gate.** `execute_approved_call()` in `backend/app/tools/executor.py` and the approval router must keep their behaviour. Side-effecting tools stay `proposed` until a human approves, in every mode. Approval is a separate, human-triggered endpoint, never reachable from an agent or a graph node.
2. **Agents never see answer keys.** Answer keys (true cause, forbidden false causes) must not appear in prompts, tool output, logs, seed data or any path the agents can read. Do not import them from agent code.
3. **Same conditions for every mode.** Modes A (baseline), B (LangGraph) and C (CrewAI crew) use the same model, tools, incidents and prompt wording where prompts overlap. Do not tune one mode at the expense of another.
4. **Limits per investigation:** at most 2 revisions and 25 model calls. Enforce them in code, not in a prompt.
5. **Read-only for investigators.** Planner, Critic and all Mode C investigators get read-only tools only.
6. **Reset state between runs.** One run must not influence the next (simulated system state, caches, DB rows).
7. **Held-back scenarios stay held back.** Do not run or tune against the 5 held-back scenarios before the final run (Phase 4). Prompts freeze before that run.
8. **No secrets.** Never read, print or commit `.env`, API keys or tokens. Use `.env.example` for new variables.

## Working rules

- One task per branch, branched from `v2`. Name it `task-<n>-<short-name>`.
- Do not commit or push unless asked. When asked, one commit message per file.
- Keep changes scoped to the task. Report anything out of scope instead of fixing it.
- Pin new dependency versions. Isolate CrewAI if it clashes with the existing stack.
- Record choices that affect comparability (metric rules, scenario selection, prompt freeze) in the decision log.
- Code comments: plain and human in tone, no em dashes.

## Before calling a task done

Run from the repo's backend directory with the virtualenv active:

```
ruff check .
ruff format --check .
pytest -q
```

The existing approval, audit, tool and prompt-injection tests (under `backend/tests/unit/`) must pass in every mode. For frontend changes, run the same checks CI runs in `.github/workflows/ci.yml`.

Report what changed, which tests ran and their results, and anything left undone.

## Repo map

| Path | What it is |
|------|------------|
| `backend/app/agent/` | Orchestrator, prompts, LLM provider abstraction (Mode A lives here) |
| `backend/app/tools/` | Tool layer: read-only, side-effecting, registry, executor (the approval gate) |
| `backend/app/routers/` | FastAPI routes, including investigate and approval |
| `backend/evaluation/` | Evaluation runner and results |
| `backend/tests/unit/` | Unit tests |
| `simulated-system/` | Demo services, logs, metrics and incident scenarios |
| `frontend/` | Next.js UI |
