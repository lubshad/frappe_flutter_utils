import re

import frappe
from frappe import _
from frappe.model.document import Document


class iOSReleaseSettings(Document):
	# begin: auto-generated types
	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		enabled: DF.Check
		logical_app: DF.Data | None
		apple_app: DF.Data | None
		workflow: DF.Data | None
		beta_group: DF.Data | None
		repository: DF.Data | None
		branch: DF.Data | None
		countries: DF.Data | None
		sync_available_version: DF.Check
		issuer: DF.Data | None
		kid: DF.Data | None
		apple_key: DF.Password | None
		github_token: DF.Password | None
		cloud_token: DF.Password | None
		store_secret: DF.Password | None
		callback_token: DF.Password | None
	# end: auto-generated types

	def validate(self) -> None:
		if not self.enabled:
			return
		for field in ("apple_app", "workflow", "beta_group", "issuer", "kid"):
			if not re.fullmatch(r"[A-Za-z0-9-]{1,80}", self.get(field) or ""):
				frappe.throw(_("Invalid Apple release configuration: {0}").format(field))
		if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", self.repository or "") or not re.fullmatch(
			r"[A-Za-z0-9_-]+", self.branch or ""
		):
			frappe.throw(_("Set a valid release repository and branch."))
		if not self.logical_app or self.logical_app != frappe.db.get_single_value(
			"Flutter Utils Settings", "app_identifier"
		):
			frappe.throw(_("Release app must match the site's Flutter Utils application identifier."))
		if not re.fullmatch(r"[A-Za-z]{2}(?:,\s*[A-Za-z]{2})*", self.countries or ""):
			frappe.throw(_("Set the storefront country codes."))
		for field in ("apple_key", "github_token", "cloud_token", "store_secret", "callback_token"):
			if not self.get(field):
				frappe.throw(_("Missing release credential: {0}").format(field))
