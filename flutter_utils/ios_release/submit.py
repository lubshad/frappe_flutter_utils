"""Runs beside apple.py in the consuming app's production GitHub workflow."""

import os
import re
from pathlib import Path

import requests

if __package__:
	from .apple import Apple, Conflict, Pending, relation, resource
else:
	from apple import Apple, Conflict, Pending, relation, resource


def link(kind: str, key: str) -> dict:
	return {"data": resource(kind, key)}


def submit(api: Apple, app: str, build: str, version: str, live: bool, notes_root: Path) -> tuple:
	versions = api.get(
		f"apps/{app}/appStoreVersions",
		**{"filter[platform]": "IOS", "filter[versionString]": version, "include": "build"},
	)
	if len(versions) > 1:
		raise Conflict("Ambiguous store version")
	if versions:
		row = versions[0]
		attached = relation(row, "build")
		if attached and attached["id"] != build:
			raise Conflict("Version already has another build")
		state = row["attributes"]["appVersionState"]
		if state != "PREPARE_FOR_SUBMISSION":
			if attached and state in {
				"WAITING_FOR_REVIEW",
				"IN_REVIEW",
				"ACCEPTED",
				"PENDING_DEVELOPER_RELEASE",
				"PROCESSING_FOR_DISTRIBUTION",
				"READY_FOR_DISTRIBUTION",
			}:
				return row["id"], "Submitted"
			if not attached or state != "READY_FOR_REVIEW":
				raise Conflict("Store version is not editable")
	else:
		row = api.write(
			"POST",
			"appStoreVersions",
			attributes={"platform": "IOS", "versionString": version, "releaseType": "MANUAL"},
			relationships={"app": link("apps", app)},
		)
		state = "PREPARE_FOR_SUBMISSION"
	key = row["id"]
	if state == "PREPARE_FOR_SUBMISSION":
		locales = api.get(f"appStoreVersions/{key}/appStoreVersionLocalizations")
		if not locales:
			raise Conflict("Configure App Store metadata and locales first")
		# Apple's first public version has no What's New field. Only skip notes
		# when the operator explicitly opts in for this specific marketing version.
		if os.getenv("IOS_FIRST_RELEASE_VERSION") != version:
			updates = []
			for item in locales:
				locale = item["attributes"]["locale"]
				if not re.fullmatch(r"[a-zA-Z0-9-]+", locale):
					raise Conflict("Invalid locale")
				text = (notes_root / version / f"{locale}.txt").read_text().strip()
				if not 0 < len(text) <= 4000:
					raise Conflict(f"Invalid release notes for {locale}")
				updates.append((item["id"], text))
			for loc_id, text in updates:
				api.write("PATCH", "appStoreVersionLocalizations", loc_id, attributes={"whatsNew": text})
		api.write("PATCH", "appStoreVersions", key, relationships={"build": link("builds", build)})
	if not live:
		return key, "Draft"
	reviews = api.get(
		f"apps/{app}/reviewSubmissions",
		**{
			"filter[platform]": "IOS",
			"filter[state]": "READY_FOR_REVIEW,WAITING_FOR_REVIEW,IN_REVIEW,UNRESOLVED_ISSUES,CANCELING,COMPLETING",
		},
	)
	if reviews:
		if len(reviews) != 1 or reviews[0]["attributes"]["state"] != "READY_FOR_REVIEW":
			raise Conflict("Another review is active")
		review = reviews[0]["id"]
	else:
		review = api.write(
			"POST",
			"reviewSubmissions",
			attributes={"platform": "IOS"},
			relationships={"app": link("apps", app)},
		)["id"]
		api.write(
			"POST",
			"reviewSubmissionItems",
			relationships={
				"reviewSubmission": link("reviewSubmissions", review),
				"appStoreVersion": link("appStoreVersions", key),
			},
		)
	items = api.get(f"reviewSubmissions/{review}/items", include="appStoreVersion")
	if len(items) != 1 or relation(items[0], "appStoreVersion") != resource("appStoreVersions", key):
		raise Conflict("Review must contain only the intended version; resolve in App Store Connect")
	api.write("PATCH", "reviewSubmissions", review, attributes={"submitted": True})
	return key, "Submitted"


def main() -> None:
	env = os.environ
	if (
		env["GITHUB_REF"] != "refs/heads/" + env["IOS_RELEASE_BRANCH"]
		or env["GITHUB_SHA"] != env["SOURCE_SHA"]
	):
		raise Conflict("Dispatch does not match the promoted commit")
	target = env["RELEASE_CALLBACK"]
	if not target.startswith("https://"):
		raise Conflict("HTTPS callback required")
	if not env.get("CALLBACK_TOKEN"):
		raise Conflict("Release callback credential is missing")

	def receipt(status: str, key: str | None = None) -> None:
		r = requests.post(
			target,
			json={"run": env["CLOUD_RUN"], "build": env["BUILD_ID"], "version_id": key, "status": status},
			headers={"X-Release-Token": env["CALLBACK_TOKEN"]},
			timeout=15,
			allow_redirects=False,
		)
		if r.status_code != 200 or r.json().get("message", {}).get("accepted") is not True:
			raise Conflict(
				f"Release callback did not acknowledge receipt (HTTP {r.status_code}); retry this job"
			)

	try:
		api = Apple(env["ASC_ISSUER_ID"], env["ASC_KEY_ID"], env["ASC_PRIVATE_KEY"])
		build, version = api.verified_build(
			env["CLOUD_RUN"],
			env["SOURCE_SHA"],
			env["ASC_APP_ID"],
			env["CLOUD_WORKFLOW_ID"],
			env["IOS_RELEASE_BRANCH"],
			env["BETA_GROUP_ID"],
		)
		if build != env["BUILD_ID"]:
			raise Conflict("Build no longer matches the dispatched release")
		key, status = submit(
			api,
			env["ASC_APP_ID"],
			build,
			version,
			env.get("IOS_AUTO_SUBMIT") == "true",
			Path("release-notes/ios"),
		)
	except Pending:
		receipt("Waiting")
		print("Processing incomplete; returned to backend retry queue.")
		return
	except Exception:
		receipt("Runner failed")
		raise
	receipt(status, key)
	print(f"{status}: iOS {version}, build resource {build}, store version {key}")


if __name__ == "__main__":
	main()
