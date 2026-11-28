"""Compatibility shim over the Radicale CalendarStore adapter."""

from __future__ import annotations

import os

from app.adapters.radicale.client import RadicaleCalendarStore
from app.domain.errors import CalendarStoreError

RadicaleError = CalendarStoreError


class RadicaleClient(RadicaleCalendarStore):
    """Creates, renames, and deletes collections for the internal account."""

    @classmethod
    def from_env(cls) -> RadicaleClient:
        return cls(
            base_url=os.environ.get("HUB_RADICALE_URL", "http://radicale:5232"),
            username=os.environ.get("HUB_INTERNAL_USER", ""),
            password=os.environ.get("HUB_INTERNAL_PASSWORD", ""),
        )
