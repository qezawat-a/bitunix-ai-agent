"""Finance: double-entry ledger, budgets, forecasting and reporting.

Public entry points:
    FinanceStore     - the ledger (SQLite or Postgres through the agent's storage backend)
    build_finance_tools(db_path) - tool dict to merge into the agent's registry
"""
from .ledger import FinanceError, FinanceStore
from .tools import FinanceTools, build_finance_tools

__all__ = ["FinanceError", "FinanceStore", "FinanceTools", "build_finance_tools"]
