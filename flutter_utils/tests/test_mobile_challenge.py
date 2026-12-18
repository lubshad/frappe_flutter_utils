"""Mobile delivery contracts and server-only challenge isolation."""

import inspect
from unittest import TestCase
from unittest.mock import Mock, patch
from uuid import uuid4

import frappe

from flutter_utils import whatsapp_otp as wa
from flutter_utils.api import auth


class MobileDeliveryTests(TestCase):
	def test_mobile_senders_require_post_and_helpers_are_private(self) -> None:
		for method in (auth.send_mobile_login_otp, auth.send_mobile_signup_otp):
			self.assertEqual(tuple(frappe.allowed_http_methods_for_whitelisted_func[method]), ("POST",))
		for method in (auth.issue_mobile_challenge, auth.consume_mobile_challenge):
			self.assertNotIn(method, frappe.whitelisted)

	def test_discovery_and_delivery_reject_unavailable_routes(self) -> None:
		settings = frappe._dict(
			enable_mobile_otp=1,
			enable_whatsapp_otp=1,
			sms_gateway=wa.META_GATEWAY,
			whatsapp_account="sender",
			whatsapp_otp_template="code",
		)
		account = frappe._dict(name="sender", status="Active", disabled=0, phone_id="123")
		template = frappe._dict(
			name="code",
			template_type="Authentication",
			status="Approved",
			whatsapp_account="sender",
			language="en",
			template_name="code",
		)
		db = Mock()
		db.exists.return_value = True
		db.get_value.return_value = template
		with (
			patch.object(frappe, "get_installed_apps", return_value=["whatsapp"]),
			patch.object(frappe, "db", db),
			patch.object(frappe, "get_doc", return_value=account),
			patch.object(auth, "get_flutter_utils_settings", return_value=settings),
			patch.object(auth, "get_default_phone_region", return_value="IN"),
			patch.object(frappe, "throw", side_effect=frappe.ValidationError),
			patch.object(wa, "_", side_effect=str),
		):
			discover = inspect.unwrap(auth.get_otp_auth_settings)
			self.assertEqual(discover()["default_otp_channel"], "whatsapp")
			for doc, field, value in (
				(account, "disabled", 1),
				(template, "status", "Rejected"),
				(template, "whatsapp_account", "other"),
			):
				with self.subTest(field=field), patch.dict(doc, {field: value}):
					self.assertEqual(discover()["otp_delivery_channels"], [])
					self.assertIsNone(discover()["default_otp_channel"])
					with self.assertRaises(frappe.ValidationError):
						wa._configuration(settings)
			db.get_value.return_value = None
			self.assertIsNone(discover()["default_otp_channel"])


class MobileChallengeTests(TestCase):
	def setUp(self) -> None:
		if not getattr(frappe.local, "site", None):
			self.skipTest("Requires Redis")
		self.mobile = f"recipient-{uuid4().hex}"
		self.binding = {"scope": "example.action", "account": "member"}
		self.settings = frappe._dict(
			enable_mobile_otp=1,
			test_mode=0,
			otp_length="6",
			otp_ttl_seconds=300,
			otp_resend_cooldown_seconds=30,
			sms_gateway=wa.META_GATEWAY,
			enable_whatsapp_otp=1,
			whatsapp_account="sender",
			whatsapp_otp_template="code",
			modified="revision",
		)
		self.enterContext(patch.object(frappe, "get_single", return_value=self.settings))
		self.enterContext(
			patch.object(
				auth, "resolve_otp_context", return_value={"channel": "mobile", "recipient": self.mobile}
			)
		)
		self.enterContext(patch.object(auth, "generate_otp", return_value="123456"))
		self.deliver = self.enterContext(patch.object(auth, "deliver_otp"))
		self.enqueue = self.enterContext(patch.object(frappe, "enqueue"))
		self.enterContext(patch.object(wa, "_log"))
		self.enterContext(
			patch.object(
				wa, "_configuration", return_value=(frappe._dict(name="sender"), frappe._dict(name="code"))
			)
		)
		self.enterContext(patch.object(wa, "_post", return_value="accepted"))
		self.cleanup_challenge()

	def cleanup_challenge(self) -> None:
		_, purpose, _, _ = auth._mobile_challenge(self.mobile, **self.binding)
		for key in (auth.build_otp_cache_key, auth.build_otp_cooldown_key):
			self.addCleanup(frappe.cache.delete, auth._otp_cache_key(key(purpose, "mobile", self.mobile)))

	def test_meta_requires_dispatch_and_matching_account_and_scope(self) -> None:
		result = auth.issue_mobile_challenge(self.mobile, **self.binding)
		self.assertEqual(result["delivery_status"], "queued")
		self.assertNotIn("otp", result)
		with self.assertRaises(frappe.ValidationError):
			auth.issue_mobile_challenge(self.mobile, **self.binding)
		with self.assertRaises(frappe.ValidationError):
			auth.consume_mobile_challenge(self.mobile, "123456", **self.binding)
		job = self.enqueue.call_args.kwargs
		wa.dispatch(job["reference"], job["sealed_key"])
		for field in ("scope", "account"):
			with self.assertRaises(frappe.ValidationError):
				auth.consume_mobile_challenge(self.mobile, "123456", **{**self.binding, field: "different"})
		self.assertIsNone(auth.otp_get(auth.build_otp_cache_key("login", "mobile", self.mobile)))
		self.check_single_use("123456")

	def check_single_use(self, code: str) -> None:
		with self.assertRaises(frappe.ValidationError):
			auth.consume_mobile_challenge(self.mobile, "000000", **self.binding)
		auth.consume_mobile_challenge(self.mobile, code, **self.binding)
		with self.assertRaises(frappe.ValidationError):
			auth.consume_mobile_challenge(self.mobile, code, **self.binding)

	def test_override_requires_issued_challenge_and_skips_delivery(self) -> None:
		self.settings.test_otp_accounts = [
			frappe._dict(
				name="entry", channel="mobile", enabled=1, recipient=self.mobile, static_otp="654321"
			)
		]
		with self.assertRaises(frappe.ValidationError):
			auth.consume_mobile_challenge(self.mobile, "654321", **self.binding)
		self.assertNotIn("otp", auth.issue_mobile_challenge(self.mobile, **self.binding))
		self.enqueue.assert_not_called()
		self.deliver.assert_not_called()
		self.check_single_use("654321")

	def test_test_mode(self) -> None:
		self.settings.test_mode = 1
		self.cleanup_challenge()
		self.assertEqual(auth.issue_mobile_challenge(self.mobile, **self.binding)["otp"], "123456")
		self.enqueue.assert_not_called()
		self.deliver.assert_not_called()
		self.check_single_use("123456")

	def test_returned_test_code_is_invalid_after_going_live(self) -> None:
		self.settings.sms_gateway = "Twilio"
		self.settings.test_mode = 1
		self.cleanup_challenge()
		auth.issue_mobile_challenge(self.mobile, **self.binding)
		self.settings.test_mode = 0
		with self.assertRaises(frappe.ValidationError):
			auth.consume_mobile_challenge(self.mobile, "123456", **self.binding)

	def test_twilio(self) -> None:
		self.check_gateway("Twilio")

	def test_ultramsg(self) -> None:
		self.check_gateway("UltraMsg")

	def check_gateway(self, gateway: str) -> None:
		self.settings.sms_gateway = gateway
		self.assertNotIn("otp", auth.issue_mobile_challenge(self.mobile, **self.binding))
		self.deliver.assert_called_once()
		self.enqueue.assert_not_called()
		self.check_single_use("123456")
