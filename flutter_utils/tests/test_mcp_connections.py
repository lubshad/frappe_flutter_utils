import unittest
from unittest.mock import patch

import frappe

from flutter_utils.api import mcp_connections as api


class TestConnections(unittest.TestCase):
	def setUp(self) -> None:
		self.mock = self.enterContext(patch.object(api, "frappe"))
		self.enterContext(patch.object(api, "_", side_effect=lambda s: s))
		self.mock.PermissionError = frappe.PermissionError
		self.mock.throw.side_effect = frappe.PermissionError
		self.mock.session.user = "a@example.test"
		self.mock.get_roles.return_value = [api.SYSTEM_USER_ROLE]
		self.mock.get_request_header.return_value = "https://admin.example.test"
		self.mock.db.get_value.return_value = frappe._dict(name="origin", origin="https://admin.example.test")

	def test_guest_and_non_system_users_denied(self) -> None:
		for user in ("Guest", "student@example.test"):
			self.mock.session.user = user
			self.mock.get_roles.return_value = []
			with self.assertRaises(frappe.PermissionError):
				api.connections()
			with self.assertRaises(frappe.PermissionError):
				api.revoke("a")
		self.mock.db.set_value.assert_not_called()

	def test_disabled_origin_and_unregistered_client(self) -> None:
		self.mock.db.get_value.return_value = None
		self.assertEqual(api.connections(), {"enabled": False, "apps": []})
		with self.assertRaises(frappe.PermissionError):
			api.revoke("client")
		self.mock.db.get_value.return_value = frappe._dict(name="origin", origin="https://admin.example.test")
		self.mock.get_all.return_value = ["other"]
		for client in ("", "client"):
			with self.assertRaises(frappe.PermissionError):
				api.revoke(client)
		self.mock.db.set_value.assert_not_called()

	def test_only_current_user_and_no_token_identifiers(self) -> None:
		self.mock.get_all.side_effect = [
			["a"],
			[frappe._dict(name="a", app_name="ChatGPT")],
			[
				frappe._dict(client="a", scopes="all", name="sensitive"),
				frappe._dict(client="a", scopes="all openid"),
			],
		]
		self.assertEqual(
			api.connections(),
			{
				"enabled": True,
				"apps": [{"id": "a", "name": "ChatGPT", "connected": True, "scopes": ["all", "openid"]}],
			},
		)
		query = self.mock.get_all.call_args.kwargs
		self.assertEqual(
			query["filters"], {"user": "a@example.test", "status": "Active", "client": ("in", ["a"])}
		)
		self.assertEqual(query["fields"], ["client", "scopes"])

	def test_revoke_is_scoped_and_returns_fresh_state(self) -> None:
		self.mock.get_all.side_effect = [["a"], [frappe._dict(name="a", app_name="ChatGPT")], []]
		self.assertFalse(api.revoke("a")["apps"][0]["connected"])
		self.mock.db.set_value.assert_called_once_with(
			"OAuth Bearer Token",
			{"client": "a", "user": "a@example.test", "status": "Active"},
			"status",
			"Revoked",
		)
