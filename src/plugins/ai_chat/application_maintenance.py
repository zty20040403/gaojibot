"""Nightly pruning of saved model requests."""
from __future__ import annotations

import asyncio
from datetime import datetime

from .handler_constants import SHANGHAI_TZ

PRUNE_HOUR = 5


class ApplicationMaintenance:
    def __init__(self):
        self.context = None
        self._last_prune_day = ""

    def bind(self, context):
        if self.context is not None:
            raise RuntimeError("application_maintenance_already_bound")
        self.context = context

    async def _nightly_loop(self) -> None:
        while True:
            now = datetime.now(SHANGHAI_TZ)
            day = now.date().isoformat()
            if now.hour >= PRUNE_HOUR and day != self._last_prune_day and self.context.conversations is not None:
                self._last_prune_day = day
                pruned = await self.context.db_call(self.context.conversations.prune_requests)
                if pruned:
                    self.context.logger.info(f"Pruned {pruned} saved model request(s).")
            await asyncio.sleep(600)
