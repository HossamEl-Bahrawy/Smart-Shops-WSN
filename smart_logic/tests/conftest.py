"""Pytest fixtures for the smart_logic test suite (standalone, no Flask).

Shared helpers live in sm_helpers.py under a UNIQUE module name so both test
suites can run in one pytest invocation (see sm_helpers.py docstring).
"""

from sm_helpers import (  # noqa: F401  (re-exported fixtures)
    engine_factory,
    own_cfg,
    payload_factory,
    ref_cfg,
)
