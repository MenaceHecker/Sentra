"""Evaluator-only code for the Sentra 2.0 benchmark.

This package reads answer keys and the human's development decisions. Both
live OUTSIDE the repository, in a directory the human controls and points to
with SENTRA_EVALUATOR_DIR. Nothing here may be imported by the backend app,
the simulator, ingestion, retrieval, tools, prompts or anything else that can
reach an investigating model, and the deployment images do not ship it. The
boundary tests in backend/tests/unit/test_evaluator_boundary.py enforce that.

There is deliberately no embedded or default set of keys: with no external
directory configured, loading fails.
"""
