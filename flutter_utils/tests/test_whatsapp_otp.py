"""Exercise expiring challenges with isolated Redis keys and no external delivery."""

import inspect
import json
from contextlib import ExitStack
from unittest import TestCase
from unittest.mock import Mock, patch
from uuid import uuid4

import frappe

from flutter_utils import whatsapp_otp as wa
from flutter_utils.api import auth


class TestWhatsAppOTP(TestCase):
	def setUp(self) -> None:
		if not getattr(frappe.local, "site", None):
			self.skipTest("Requires a Frappe site with Redis")
		self.recipient = f"test-{uuid4().hex}"
		self.key = auth.build_otp_cache_key("login", "mobile", self.recipient)
		self.redis_key = auth._otp_cache_key(self.key)
		self.cooldown = auth._otp_cache_key(auth.build_otp_cooldown_key("login", "mobile", self.recipient))
		self.addCleanup(frappe.cache.delete, self.redis_key, self.cooldown)
		self.settings = frappe._dict(
			sms_gateway=wa.META_GATEWAY, test_mode=0, enable_mobile_otp=1, enable_whatsapp_otp=1,
			whatsapp_account="sender", whatsapp_otp_template="template",
			otp_ttl_seconds=300, otp_resend_cooldown_seconds=30,
		)
		stack = ExitStack()
		self.addCleanup(stack.close)
		stack.enter_context(patch.object(frappe, "get_single", return_value=self.settings))
		stack.enter_context(patch.object(wa, "_configuration", return_value=(
			frappe._dict(name="sender"), frappe._dict(name="template"),
		)))
		self.enqueue = stack.enter_context(patch.object(frappe, "enqueue"))
		self.log = stack.enter_context(patch.object(wa, "_log"))
		self.post = stack.enter_context(patch.object(wa, "_post", return_value="accepted"))

	def queue(self, code: str = "673412") -> dict:
		response = wa.queue_otp(self.settings, "login", self.recipient, {"otp": code})
		self.assertNotIn("otp", response)
		args = self.enqueue.call_args.kwargs.copy()
		self.assertTrue(args.pop("enqueue_after_commit"))
		args.pop("queue")
		self.assertNotIn(self.recipient, str(args))
		self.assertNotIn("otp", json.loads(auth.otp_get(self.key)))
		return args

	def test_once_only_and_cooldown(self) -> None:
		args = self.queue()
		with self.assertRaises(frappe.ValidationError):
			self.queue()
		with self.assertRaises(frappe.ValidationError):
			wa.consume(self.key, "673412", self.settings)
		wa.dispatch(**args)
		wa.dispatch(**args)
		self.post.assert_called_once()
		self.assertEqual(wa.consume(self.key, "673412", self.settings), {})
		with self.assertRaises(frappe.ValidationError):
			wa.consume(self.key, "673412", self.settings)

	def test_login_handlers_never_return_code_and_create_only_one_session(self) -> None:
		context = {"channel": "mobile", "recipient": self.recipient}
		user = frappe._dict(full_name="Example")
		with (
			patch.object(auth, "resolve_otp_context", return_value=context),
			patch.object(auth, "generate_otp", return_value="673412"),
			patch.object(auth, "validate_login_target", return_value=user),
			patch.object(auth, "get_enabled_user_by_mobile", return_value=user),
			patch.object(auth, "create_browser_session", return_value={"authenticated": True}) as login,
		):
			response = inspect.unwrap(auth.send_otp)(purpose="login", mobile_no=self.recipient)
			self.assertEqual(response["delivery_status"], "queued")
			self.assertNotIn("otp", response)
			args = self.enqueue.call_args.kwargs
			wa.dispatch(args["reference"], args["sealed_key"])
			verify = inspect.unwrap(auth.verify_otp)
			with self.assertRaises(frappe.ValidationError):
				verify("login", "000000", mobile_no=self.recipient, auth_mode="session")
			login.assert_not_called()
			result = verify("login", "673412", mobile_no=self.recipient, auth_mode="session")
			self.assertTrue(result["authenticated"])
			with self.assertRaises(frappe.ValidationError):
				verify("login", "673412", mobile_no=self.recipient, auth_mode="session")
			login.assert_called_once_with(user)

	def test_five_failures_invalidate_without_extending_expiry(self) -> None:
		wa.dispatch(**self.queue())
		expires = frappe.cache.pttl(self.redis_key)
		for attempt in range(5):
			with self.assertRaises(frappe.ValidationError):
				wa.consume(self.key, "000000", self.settings)
			if attempt < 4:
				self.assertTrue(0 < frappe.cache.pttl(self.redis_key) <= expires)
		self.assertIsNone(auth.otp_get(self.key))

	def test_resend_and_expiry(self) -> None:
		old = self.queue()
		frappe.cache.delete(self.cooldown)
		new = self.queue("753901")
		wa.dispatch(**old)
		self.post.assert_not_called()
		wa.dispatch(**new)
		with self.assertRaises(frappe.ValidationError):
			wa.consume(self.key, "673412", self.settings)
		frappe.cache.expire(self.redis_key, 0)
		with self.assertRaises(frappe.ValidationError):
			wa.consume(self.key, "753901", self.settings)

	def test_failed_delivery_does_not_leave_a_valid_code_or_log_secrets(self) -> None:
		self.post.side_effect = RuntimeError("673412")
		wa.dispatch(**self.queue())
		self.assertIsNone(auth.otp_get(self.key))
		self.assertNotIn("673412", str(self.log.call_args_list))
		self.assertTrue(self.log.call_args.kwargs["failed"])


class TestWhatsAppPayload(TestCase):
	def test_copy_code_and_body_match(self) -> None:
		config = frappe._dict(whatsapp_api_url="https://graph.facebook.com", whatsapp_api_version="v26.0")
		account = Mock(phone_id="1234")
		account.get_password.return_value = "test"
		template = frappe._dict(template_name="login_test", language="en")
		with (
			patch.object(frappe, "get_single", return_value=config),
			patch.object(wa.requests, "post") as post,
		):
			post.return_value.status_code = 200
			post.return_value.json.return_value = {"messages": [{"id": "test-id"}]}
			self.assertEqual(wa._post(account, template, "+12025550123", "673412"), "accepted")
			body, button = post.call_args.kwargs["json"]["template"]["components"]
			self.assertEqual(body["parameters"], [{"type": "text", "text": "673412"}])
			self.assertEqual(button["parameters"], body["parameters"])
			self.assertEqual(button["sub_type"], "url")
