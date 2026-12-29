"""Canonical NexTrade strategy import for every execution mode."""

from app.replay_strategy import NexTradeStrategy

NexTradeReplayStrategy = NexTradeStrategy

__all__ = ["NexTradeStrategy", "NexTradeReplayStrategy"]
