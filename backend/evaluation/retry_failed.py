"""One-off helper: re-run specific (scenario_id, run_index) pairs that failed
on a transient infra error (e.g. Gemini free-tier rate limiting) last time,
and merge the results into the existing results.json in place. Not part of
the normal evaluation flow, run_eval.py is still the source of truth for a
full run; this just patches a partial one without redoing everything.
"""

from __future__ import annotations

import json
import sys
import time
from dataclasses import asdict
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).parent))
from run_eval import BACKEND_URL, _get_token, run_one  # noqa: E402

FAILED = [
    ("payments-timeout", 2),
]
GAP_SECONDS = 45  # extra breathing room between calls, on top of run_one's own 15s ingestion wait


def main() -> None:
    results_path = Path(__file__).parent / "results.json"
    existing = json.loads(results_path.read_text())

    with httpx.Client(base_url=BACKEND_URL) as client:
        token = _get_token(client)
        headers = {"Authorization": f"Bearer {token}"}

        for i, (scenario_id, run_index) in enumerate(FAILED):
            if i > 0:
                print(f"Waiting {GAP_SECONDS}s for rate-limit headroom...")
                time.sleep(GAP_SECONDS)
            print(f"Retrying {scenario_id} #{run_index}...")
            result = run_one(client, headers, scenario_id, run_index)
            print(f"    -> {result.verdict or result.error}")

            for idx, rec in enumerate(existing):
                if rec["scenario_id"] == scenario_id and rec["run_index"] == run_index:
                    existing[idx] = asdict(result)
                    break

            # Written after every single retry, not just at the end, so a
            # crash partway through (infra, not just the LLM call, can fail
            # too, this is what actually happened the first time) doesn't
            # throw away whatever already succeeded.
            results_path.write_text(json.dumps(existing, indent=2, default=str))
            print(f"    (saved to {results_path})")

    print("\nAll retries done.")


if __name__ == "__main__":
    main()
