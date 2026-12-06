from frappe.model.document import Document


class iOSReleaseEvent(Document):
	"""Durable, site-scoped release work; only server code changes state."""

	# begin: auto-generated types
	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		event_key: DF.Data
		kind: DF.Data | None
		apple_app: DF.Data | None
		resource_id: DF.Data | None
		source_sha: DF.Data | None
		status: DF.Data | None
		attempts: DF.Int
		next_attempt: DF.Datetime | None
		build_id: DF.Data | None
		version_string: DF.Data | None
		version_id: DF.Data | None
		detail: DF.SmallText | None
	# end: auto-generated types
