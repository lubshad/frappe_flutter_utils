"""Narrow POST receivers. No provider requests or release-policy mutations here."""

import hmac
import re

import frappe
from frappe import _

from flutter_utils.ios_release.apple import identifier

EVENT = "iOS Release Event"
SETTINGS = "iOS Release Settings"


def _settings():
	settings = frappe.get_doc(SETTINGS)
	if not settings.enabled:
		frappe.throw(_("Release integration is disabled."), frappe.PermissionError)
	return settings


def _check(expected: str, received: str | None) -> None:
	if not expected or not received or not hmac.compare_digest(expected.encode(), received.encode()):
		frappe.throw(_("Invalid release credential."), frappe.PermissionError)


def _body() -> dict:
	body = frappe.request.get_json(silent=True)
	if not isinstance(body, dict):
		frappe.throw(_("Expected a JSON object."))
	return body


def _record(key: str, kind: str, app: str, target: str, sha: str = "") -> None:
	if frappe.db.exists(EVENT, key):
		return
	frappe.get_doc(
		{
			"doctype": EVENT,
			"event_key": key,
			"kind": kind,
			"apple_app": app,
			"resource_id": target,
			"source_sha": sha,
			"status": "Pending",
			"next_attempt": frappe.utils.now_datetime(),
		}
	).insert(ignore_permissions=True, ignore_if_duplicate=True)
	frappe.enqueue("flutter_utils.ios_release.worker.process", event=key, enqueue_after_commit=True)


@frappe.whitelist(allow_guest=True, methods=["POST"])
def cloud_completed() -> dict:
	s = _settings()
	_check(s.get_password("cloud_token"), frappe.request.args.get("key"))
	b = _body()
	try:
		run = b["ciBuildRun"]
		if not (
			b["metadata"]["attributes"]["eventType"] == "BUILD_COMPLETED"
			and b["app"]["id"] == s.apple_app
			and b["ciWorkflow"]["id"] == s.workflow
			and b["scmGitReference"]["attributes"]["canonicalName"] == "refs/heads/" + s.branch
			and run["attributes"]["completionStatus"] == "SUCCEEDED"
		):
			return {"accepted": False}
		key = identifier(run["id"])
		sha = run["attributes"]["sourceCommit"]["commitSha"]
		if not re.fullmatch("[0-9a-f]{40}", sha):
			raise ValueError
	except KeyError, TypeError, ValueError:
		frappe.throw(_("Invalid Xcode Cloud event."))
	_record("cloud-" + key, "Cloud", s.apple_app, key, sha)
	return {"accepted": True}


@frappe.whitelist(allow_guest=True, methods=["POST"])
def version_changed() -> dict:
	s = _settings()
	raw = frappe.request.get_data()
	signature = hmac.digest(s.get_password("store_secret").encode(), raw, "sha256").hex()
	_check("hmacsha256=" + signature, frappe.get_request_header("X-Apple-Signature"))
	try:
		data = _body()["data"]
		if data["type"] != "appStoreVersionAppVersionStateUpdated":
			return {"accepted": False}
		instance = data["relationships"]["instance"]["data"]
		if instance["type"] != "appStoreVersions":
			raise ValueError
		_record("store-" + identifier(data["id"]), "Store", s.apple_app, identifier(instance["id"]))
	except KeyError, TypeError, ValueError:
		frappe.throw(_("Invalid App Store Connect event."))
	return {"accepted": True}


@frappe.whitelist(allow_guest=True, methods=["POST"])
def submission_result() -> dict:
	s = _settings()
	_check(s.get_password("callback_token"), frappe.get_request_header("X-Release-Token"))
	b = _body()
	try:
		key, build = (identifier(b[k]) for k in ("run", "build"))
		status = b["status"]
		version = identifier(b["version_id"]) if status in ("Draft", "Submitted") else None
	except KeyError, ValueError:
		frappe.throw(_("Invalid release identity."))
	doc = frappe.get_doc(EVENT, "cloud-" + key, for_update=True)
	if (
		doc.apple_app != s.apple_app
		or doc.build_id != build
		or status not in ("Draft", "Submitted", "Waiting", "Runner failed")
		or doc.status not in ("Dispatched", "Draft", "Submitted", "Runner failed")
		or (version and doc.version_id not in (None, "", version))
	):
		frappe.throw(_("Submission does not match the dispatched build."))
	if status == "Waiting" and doc.status == "Dispatched":
		doc.status = "Pending" if doc.attempts < 144 else "Failed"
		doc.next_attempt = frappe.utils.add_to_date(frappe.utils.now_datetime(), minutes=5)
		doc.detail = "GitHub recheck: waiting for Apple processing"
		doc.save(ignore_permissions=True)
	elif doc.status != "Submitted" and status != "Waiting":
		doc.status = status
		doc.detail = "Inspect GitHub workflow logs" if status == "Runner failed" else ""
		if version:
			doc.version_id = version
		doc.save(ignore_permissions=True)
	return {"accepted": True}


@frappe.whitelist(methods=["POST"])
def retry_event(event: str) -> dict:
	"""Operator recovery after configuration changes or an exhausted retry window."""
	frappe.only_for("System Manager")
	s = _settings()
	doc = frappe.get_doc(EVENT, event, for_update=True)
	if doc.apple_app != s.apple_app or not (
		doc.status in ("Failed", "Disabled") or (doc.kind == "Store" and doc.status == "Recorded")
	):
		frappe.throw(_("This release event is not eligible for retry."))
	doc.update({"status": "Pending", "attempts": 0, "next_attempt": frappe.utils.now_datetime()})
	doc.save(ignore_permissions=True)
	frappe.enqueue("flutter_utils.ios_release.worker.process", event=event, enqueue_after_commit=True)
	return {"accepted": True}
