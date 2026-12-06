"""Persistence adapters for lumora.admissions.subscriptions (DP8)."""

from lumora.admissions.subscriptions.adapters.mongo_store import MongoSubscriptionStore

__all__ = ["MongoSubscriptionStore"]
