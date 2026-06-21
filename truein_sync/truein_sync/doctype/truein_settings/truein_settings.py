# Copyright (c) 2026, Designsmith and contributors
# For license information, please see license.txt

import frappe
from frappe.model.document import Document


class TrueinSettings(Document):
    @frappe.whitelist()
    def run_now(self):
        """Trigger a sync immediately from the Settings form (button/console)."""
        from truein_sync.sync import hourly_sync
        return hourly_sync(force=True)
