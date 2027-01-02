"""Record MCP servers, mock them offline, and find out when they change."""

from mcp_understudy.differ import (
    Change,
    ChangeKind,
    DriftReport,
    Severity,
    description_drift,
    diff_contracts,
)
from mcp_understudy.models import (
    Contract,
    ContractError,
    load_contract,
    save_contract,
)

__version__ = "0.3.0"

__all__ = [
    "Change",
    "ChangeKind",
    "Contract",
    "ContractError",
    "DriftReport",
    "Severity",
    "__version__",
    "description_drift",
    "diff_contracts",
    "load_contract",
    "save_contract",
]
