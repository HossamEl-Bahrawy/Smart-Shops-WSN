"""smart_logic — USL (Unified Smart Logic) core package.

Flask-independent deterministic decision engine for the Smart Shops WSN.
Public API: SmartLogicEngine + SmartLogicConfig (USL PDF §16.3 layout).
"""

from .engine import ShopRuntime, SmartLogicEngine
from .records import Alert, DecisionRecord
from .spec_config import REGISTRY, Constant, SmartLogicConfig, constants_table
from .store import InMemoryStore, SQLiteStore

__all__ = [
    "SmartLogicEngine", "ShopRuntime", "SmartLogicConfig", "Constant",
    "REGISTRY", "constants_table", "Alert", "DecisionRecord",
    "InMemoryStore", "SQLiteStore",
]
__version__ = "1.0.0"
