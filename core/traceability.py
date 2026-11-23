"""Traceability matrix: links REQ-IDs to use cases, classes, code and tests.

Persisted as workspace/<project>/traceability.json. Used by P5 (tests derived
from requirements) and P7 (change propagation and drift detection).
"""

from __future__ import annotations

# TODO: define TraceLink model (req_id -> use_cases, classes, files, tests)
# TODO: load/save traceability.json
# TODO: impact analysis: given a changed artefact, list affected artefacts
