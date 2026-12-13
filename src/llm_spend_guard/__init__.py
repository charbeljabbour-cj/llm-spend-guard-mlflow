"""LLM Spend Guard: budget-enforcing, cost-attributing OpenAI-compatible proxy."""

from llm_spend_guard.budgets import (
    Budget,
    BudgetOverride,
    Period,
    RequestContext,
    ScopeType,
)
from llm_spend_guard.engine import BudgetExceededError, ModelNotAllowedError, SpendGuard
from llm_spend_guard.pricing import ModelPrice, PriceCatalog, UnknownModelError

__all__ = [
    "Budget",
    "BudgetExceededError",
    "BudgetOverride",
    "ModelNotAllowedError",
    "ModelPrice",
    "Period",
    "PriceCatalog",
    "RequestContext",
    "ScopeType",
    "SpendGuard",
    "UnknownModelError",
]

__version__ = "0.1.0"
