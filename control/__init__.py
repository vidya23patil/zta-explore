"""Control Plane: offline LLM compile artifacts (scripts, templates, queries).

Runtime hot paths must not call LLMs here. Artifacts are versioned code.
"""

from zta.control.templates import MIGRATION_SCRIPT_SKELETON, METRIC_ASSERTION_TEMPLATE

__all__ = ["MIGRATION_SCRIPT_SKELETON", "METRIC_ASSERTION_TEMPLATE"]
