"""Manage the current system user's grants for this registered MCP frontend."""

from __future__ import annotations

import frappe
from frappe import _
from frappe.permissions import SYSTEM_USER_ROLE


def _clients() -> list[str] | None:
	if frappe.session.user == "Guest" or SYSTEM_USER_ROLE not in frappe.get_roles():
		frappe.throw(_("A system user account is required."), frappe.PermissionError)
	origin = frappe.get_request_header("Origin")
	if not origin or origin == "null":
		frappe.throw(_("Open AI Connections in the admin site."), frappe.PermissionError)
	frontend = frappe.db.get_value(
		"MCP Frontend", {"origin": origin, "enabled": 1}, ["name", "origin"], as_dict=True
	)
	if not frontend or frontend.origin != origin:
		return None
	return frappe.get_all(
		"MCP Frontend Client",
		filters={"parent": frontend.name, "parenttype": "MCP Frontend", "parentfield": "clients"},
		pluck="oauth_client",
	)


def _access(clients: list[str] | None) -> dict:
	if not clients:
		return {"enabled": clients is not None, "apps": []}
	apps = frappe.get_all(
		"OAuth Client",
		filters={"name": ("in", clients)},
		fields=["name", "app_name"],
		order_by="app_name asc, name asc",
	)
	# Refresh grants can remain valid after the access token expires. Never return token names.
	grants = frappe.get_all(
		"OAuth Bearer Token",
		filters={"user": frappe.session.user, "client": ("in", clients), "status": "Active"},
		or_filters=[["expiration_time", ">", frappe.utils.now_datetime()], ["refresh_token", "is", "set"]],
		fields=["client", "scopes"],
	)
	scopes = {}
	for grant in grants:
		scopes.setdefault(grant.client, set()).update((grant.scopes or "").split())
	return {
		"enabled": True,
		"apps": [
			{
				"id": app.name,
				"name": app.app_name,
				"connected": app.name in scopes,
				"scopes": sorted(scopes.get(app.name, ())),
			}
			for app in apps
		],
	}


@frappe.whitelist(methods=["POST"])
def connections() -> dict:
	return _access(_clients())


@frappe.whitelist(methods=["POST"])
def revoke(client: str) -> dict:
	clients = _clients()
	if not client or not clients or client not in clients:
		frappe.throw(_("This client is unavailable for this admin site."), frappe.PermissionError)
	frappe.db.set_value(
		"OAuth Bearer Token",
		{"user": frappe.session.user, "client": client, "status": "Active"},
		"status",
		"Revoked",
	)
	return _access(clients)
