from __future__ import annotations

import os
from pathlib import Path

from langbot_plugin.api.definition.plugin import BasePlugin

from henu_plugin.hardened_service import HardenedHenuPluginService
from henu_plugin.storage_adapter import PluginStorageAdapter
from henu_plugin.card_delivery import CardDelivery


class HenuAssistantPlugin(BasePlugin):
    async def initialize(self) -> None:
        self.rollback_mirrors_reconciled = (
            await PluginStorageAdapter.reconcile_legacy_snapshots(
                self,
                allow_legacy_import=os.environ.get(
                    "HENU_IMPORT_V204_ROLLBACK",
                    "",
                ).strip()
                == "1",
            )
        )
        self.service = HardenedHenuPluginService(Path(__file__).resolve().parent)
        from henu_plugin.custom_events import CustomEvents
        self.custom_events = CustomEvents(self)
        self.custom_events.start()
        from henu_plugin.schedule_reminders import ScheduleReminders
        self.schedule_reminders = ScheduleReminders(self)
        self.schedule_reminders.start()
        from henu_plugin.library_automation import LibraryAutomation
        self.library_automation = LibraryAutomation(self)
        self.library_automation.start()
        from henu_plugin.library_seat_alerts import LibrarySeatAlerts
        self.library_seat_alerts = LibrarySeatAlerts(self)
        self.library_seat_alerts.start()
        from henu_plugin.exam_coordinator import from_profile
        self.exam_coordinator = from_profile(self, Path(__file__).resolve().parent)
        self.card_delivery = None  # Unified QQCardsListener owns presentation.

    def __del__(self) -> None:
        pass
