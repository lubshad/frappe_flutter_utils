"""Process committed release events. Scheduler recovers delayed processing and failed queues."""

import re

import frappe
import requests
from frappe.utils import add_to_date, getdate, now_datetime

from flutter_utils.api.ios_release import EVENT, SETTINGS
from flutter_utils.app_settings import compare_versions
from flutter_utils.ios_release.apple import Apple, Conflict, Pending, relation


def enqueue_due() -> None:
	for event in frappe.get_all(
		EVENT,
		filters={"status": "Pending", "next_attempt": ["<=", now_datetime()]},
		pluck="name",
		order_by="next_attempt asc",
		limit_page_length=50,
	):
		frappe.enqueue(process, event=event, job_id="ios-release-" + event, deduplicate=True)


def process(event: str) -> None:
	doc = frappe.get_doc(EVENT, event, for_update=True)
	if doc.status != "Pending" or doc.next_attempt > now_datetime():
		return
	s = frappe.get_doc(SETTINGS)
	if not s.enabled or doc.apple_app != s.apple_app:
		doc.db_set("status", "Disabled")
		return
	doc.attempts += 1
	try:
		api = Apple(s.issuer, s.kid, s.get_password("apple_key"))
		if doc.kind == "Cloud":
			build, version = api.verified_build(
				doc.resource_id, doc.source_sha, s.apple_app, s.workflow, s.branch, s.beta_group
			)
			dispatch(s, doc, build)
			doc.update({"status": "Dispatched", "build_id": build, "version_string": version, "detail": ""})
		else:
			sync_store(s, api, doc)
	except (Pending, requests.RequestException) as exc:
		code = getattr(getattr(exc, "response", None), "status_code", None)
		doc.detail = (
			str(exc) if isinstance(exc, Pending) else f"Provider request failed ({code or 'transport'})"
		)
		if doc.attempts >= 144 or (code and 400 <= code < 500 and code not in (408, 409, 429)):
			doc.status = "Failed"
		else:
			doc.next_attempt = add_to_date(now_datetime(), minutes=min(30, doc.attempts * 2))
	except Conflict as exc:
		doc.update({"status": "Failed", "detail": str(exc)})
	except Exception as exc:
		# Do not log request headers, token-bearing payloads or provider JSON.
		doc.update(
			{"status": "Failed", "detail": f"Configuration or provider contract error: {type(exc).__name__}"}
		)
		frappe.log_error(title="iOS release failed", message=f"{event}: {type(exc).__name__}")
	doc.save(ignore_permissions=True)


def dispatch(s, doc, build: str) -> None:
	response = requests.post(
		f"https://api.github.com/repos/{s.repository}/actions/workflows/ios-submit.yml/dispatches",
		json={
			"ref": s.branch,
			"inputs": {"cloud_run": doc.resource_id, "source_sha": doc.source_sha, "build_id": build},
		},
		headers={
			"Authorization": "Bearer " + s.get_password("github_token"),
			"Accept": "application/vnd.github+json",
		},
		timeout=15,
		allow_redirects=False,
	)
	response.raise_for_status()
	if response.status_code not in (200, 204):
		raise Conflict("GitHub did not acknowledge dispatch")


def storefront_date(app: str, version: str, countries: str):
	"""Look up the public listing per required country; review state alone is insufficient."""
	dates = []
	for country in set(c.strip().lower() for c in countries.split(",")):
		if not re.fullmatch("[a-z]{2}", country):
			raise Conflict("Invalid storefront")
		r = requests.get(
			"https://itunes.apple.com/lookup",
			params={"id": app, "country": country},
			timeout=10,
			allow_redirects=False,
		)
		r.raise_for_status()
		listings = [
			v for v in r.json()["results"] if str(v.get("trackId")) == app and v.get("version") == version
		]
		if not listings:
			raise Pending("Waiting for the exact version in required storefronts")
		dates.append(getdate(listings[0]["currentVersionReleaseDate"][:10]))
	return max(dates)


def sync_store(s, api: Apple, doc) -> None:
	row = api.get("appStoreVersions/" + doc.resource_id, include="app,build")
	if relation(row, "app")["id"] != s.apple_app or row["attributes"]["platform"] != "IOS":
		raise Conflict("Unrelated Apple app or platform")
	build = relation(row, "build")
	version = row["attributes"]["versionString"]
	state = row["attributes"]["appVersionState"]
	doc.update({"status": "Recorded", "version_id": row["id"], "version_string": version, "detail": state})
	if not build:
		return
	doc.build_id = build["id"]
	if state != "READY_FOR_DISTRIBUTION" or not s.sync_available_version:
		return
	# Only a version actually handed off by this site's release workflow may change its policy.
	if not frappe.db.exists(
		EVENT,
		{
			"kind": "Cloud",
			"apple_app": s.apple_app,
			"build_id": build["id"],
			"version_string": version,
			"version_id": row["id"],
			"status": "Submitted",
		},
	):
		doc.status = "Pending"
		raise Pending("Waiting for the matching submission receipt")
	doc.status = "Pending"
	date = storefront_date(s.apple_app, version, s.countries)
	policy = frappe.get_doc("Flutter Utils Settings", "Flutter Utils Settings", for_update=True)
	if not policy.enable_app_settings or not s.logical_app or policy.app_identifier != s.logical_app:
		raise Conflict("Release policy is disabled or belongs to another app")
	if not policy.ios_current_version or compare_versions(version, policy.ios_current_version) > 0:
		frappe.db.set_single_value(
			"Flutter Utils Settings", {"ios_current_version": version, "ios_released_on": date}
		)
	doc.status = "Recorded"
