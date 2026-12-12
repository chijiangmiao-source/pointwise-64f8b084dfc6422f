"""Gauge-pair store: reserve two standard gauge blocks inside a target range."""

from .store import Pair, Store, open_store

__all__ = ["open_store", "Store", "Pair"]
