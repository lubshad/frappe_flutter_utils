"""Meta authentication delivery. Never pass codes to RQ, WA Message or API logs."""

import json
import re
import secrets
from typing import Any
from uuid import uuid4

import frappe
import requests
from frappe import _
from frappe.utils.password import decrypt, encrypt

META_GATEWAY = "WhatsApp (Meta Cloud API)"
MAX_ATTEMPTS = 5


def selected(settings: Any) -> bool:
	return getattr(settings, "sms_gateway", None) == META_GATEWAY


def _active_configuration(settings: Any) -> tuple[Any, Any] | None:
	if not (
		selected(settings)
		and settings.enable_mobile_otp
		and settings.enable_whatsapp_otp
		and "whatsapp" in frappe.get_installed_apps()
		and settings.whatsapp_account
		and settings.whatsapp_otp_template
	):
		return None
	if not frappe.db.exists("WA Account", settings.whatsapp_account):
		return None
	account = frappe.get_doc("WA Account", settings.whatsapp_account)
	template = frappe.db.get_value(
		"WA Template",
		settings.whatsapp_otp_template,
		["name", "whatsapp_account", "template_type", "status", "language", "template_name"],
		as_dict=True,
	)
	if (
		not template
		or account.disabled
		or account.status != "Active"
		or not re.fullmatch(r"[0-9]+", account.phone_id or "")
		or template.whatsapp_account != account.name
		or template.template_type != "Authentication"
		or template.status != "Approved"
		or not template.language
		or not template.template_name
	):
		return None
	return account, template


def available(settings: Any) -> bool:
	return _active_configuration(settings) is not None


def _configuration(settings: Any) -> tuple[Any, Any]:
	config = _active_configuration(settings)
	if not config:
		frappe.throw(_("WhatsApp OTP is unavailable."))
	return config


def _log(account: str, ref: str, state: str, failed: bool = False) -> None:
	from whatsapp.whatsapp.api.utils import log

	log("Warning" if failed else "Info", "Message", f"OTP {ref}: {state}", account=account)


def queue_otp(
	settings: Any, purpose: str, recipient: str, payload: dict[str, Any]
) -> dict[str, str]:
	from flutter_utils.api.auth import _otp_cache_key, build_otp_cache_key, build_otp_cooldown_key

	account, template = _configuration(settings)
	ref = uuid4().hex
	key = _otp_cache_key(build_otp_cache_key(purpose, "mobile", recipient))
	cooldown = _otp_cache_key(build_otp_cooldown_key(purpose, "mobile", recipient))
	ttl = int(settings.otp_ttl_seconds)
	wait = max(30, int(settings.otp_resend_cooldown_seconds or 30))
	data = {
		"wa_id": ref,
		"state": "queued",
		"account": account.name,
		"template": template.name,
		"attempts": 0,
		"sealed": encrypt(json.dumps({"recipient": recipient, "payload": payload})),
	}
	# A simultaneous resend must not replace the winning challenge.
	created = frappe.cache.eval(
		"""
		if not redis.call('SET', KEYS[2], ARGV[1], 'NX', 'EX', ARGV[2]) then return 0 end
		redis.call('SET', KEYS[1], ARGV[3], 'EX', ARGV[4])
		return 1
		""",
		2, key, cooldown, ref, wait, json.dumps(data), ttl,
	)
	if not created:
		frappe.throw(_("Please wait before requesting another OTP."))

	def cancel() -> None:
		frappe.cache.eval(
			"""if redis.call('GET', KEYS[2]) == ARGV[1] then
				redis.call('DEL', KEYS[1], KEYS[2])
			end""",
			2, key, cooldown, ref,
		)

	frappe.db.after_rollback.add(cancel)
	_log(account.name, ref, "queued")
	frappe.enqueue(
		"flutter_utils.whatsapp_otp.dispatch",
		enqueue_after_commit=True,
		queue="short",
		reference=ref,
		sealed_key=encrypt(key),
		test=purpose == "integration_test",
	)
	return {"message": _("WhatsApp verification code queued."), "delivery_status": "queued"}


def _replace(key: str, raw: bytes, data: dict[str, Any] | None) -> bool:
	"""Only update this exact challenge, preserving its original Redis expiry."""
	return bool(frappe.cache.eval(
		"""
		if redis.call('GET', KEYS[1]) ~= ARGV[1] then return 0 end
		if ARGV[2] == '' then return redis.call('DEL', KEYS[1]) end
		redis.call('SET', KEYS[1], ARGV[2], 'KEEPTTL')
		return 1
		""",
		1, key, raw, json.dumps(data) if data else "",
	))


def consume(cache_key: str, otp: str, settings: Any) -> dict[str, Any]:
	"""Atomically count failures or consume a delivered challenge exactly once."""
	from flutter_utils.api.auth import _otp_cache_key

	key = _otp_cache_key(cache_key)
	for _attempt in range(MAX_ATTEMPTS):
		raw = frappe.cache.get(key)
		data = json.loads(raw) if raw else {}
		if (
			not selected(settings)
			or not settings.enable_mobile_otp
			or not settings.enable_whatsapp_otp
			or settings.test_mode
			or not data.get("wa_id")
			or data.get("state") != "accepted"
			or data["account"] != settings.whatsapp_account
			or data["template"] != settings.whatsapp_otp_template
		):
			break
		payload = json.loads(decrypt(data["sealed"]))["payload"]
		expected = payload.pop("otp")
		valid = isinstance(otp, str) and secrets.compare_digest(expected.encode(), otp.strip().encode())
		data["attempts"] += 1
		if _replace(key, raw, None if valid or data["attempts"] >= MAX_ATTEMPTS else data):
			if valid:
				return payload
			break
	frappe.throw(_("Invalid or expired OTP."))


def _post(account: Any, template: Any, recipient: str, code: str) -> str:
	config = frappe.get_single("WA Settings")
	version = config.whatsapp_api_version or ""
	if config.whatsapp_api_url.rstrip("/") != "https://graph.facebook.com" or not re.fullmatch(
		r"v[0-9]+\.[0-9]+", version
	):
		return "invalid API settings"
	params = [{"type": "text", "text": code}]
	# The official generic client stores the entire outgoing payload in WA Log.
	response = requests.post(
		f"https://graph.facebook.com/{version}/{account.phone_id}/messages",
		headers={"Authorization": f"Bearer {account.get_password('access_token')}"},
		json={
			"messaging_product": "whatsapp",
			"to": recipient.lstrip("+"),
			"type": "template",
			"template": {
				"name": template.template_name,
				"language": {"code": template.language},
				"components": [
					{"type": "body", "parameters": params},
					{"type": "button", "sub_type": "url", "index": "0", "parameters": params},
				],
			},
		},
		allow_redirects=False,
		timeout=(4, 12),
	)
	result = response.json()
	if response.status_code == 200 and result.get("messages") and result["messages"][0].get("id"):
		return "accepted"
	error = result.get("error", {}).get("code")
	return f"HTTP {response.status_code}, Meta error {error if isinstance(error, int) else 'unknown'}"


def dispatch(reference: str, sealed_key: str, test: bool = False) -> None:
	"""Claim once before contacting Meta. Never retry a possibly accepted request."""
	key = decrypt(sealed_key)
	raw = frappe.cache.get(key)
	data = json.loads(raw) if raw else {}
	if data.get("wa_id") != reference or data.get("state") != "queued":
		return
	data["state"] = "sending"
	if not _replace(key, raw, data):
		return
	claimed = json.dumps(data).encode()
	outcome = "configuration changed or challenge expired"
	try:
		settings = frappe.get_single("Flutter Utils Settings")
		account, template = _configuration(settings)
		if (
			(test or not settings.test_mode)
			and account.name == data["account"]
			and template.name == data["template"]
			and frappe.cache.get(key) == claimed
			and frappe.cache.ttl(key) > 16
		):
			content = json.loads(decrypt(data["sealed"]))
			outcome = _post(account, template, content["recipient"], content["payload"]["otp"])
	except Exception as exc:
		# Never log exception details, response bodies or request locals.
		outcome = f"delivery failed ({type(exc).__name__})"
	accepted = outcome == "accepted"
	data["state"] = "accepted"
	_replace(key, claimed, data if accepted and not test else None)
	_log(data["account"], reference, outcome, failed=not accepted)
