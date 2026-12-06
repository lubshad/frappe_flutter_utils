"""App Store Connect operations shared by the Frappe worker and the release runner."""

import re
import time

import jwt
import requests


class Pending(Exception):
	"""Apple is still processing the exact build."""


class Conflict(ValueError):
	"""A release needs operator attention."""


def identifier(value: str) -> str:
	if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9-]{1,80}", value):
		raise Conflict("Invalid Apple resource ID")
	return value


def resource(kind: str, key: str) -> dict:
	return {"type": kind, "id": identifier(key)}


def relation(obj: dict, key: str):
	return obj["relationships"][key]["data"]


class Apple:
	def __init__(self, issuer: str, kid: str, key: str):
		self.token = jwt.encode(
			{"iss": issuer, "aud": "appstoreconnect-v1", "exp": int(time.time()) + 900},
			key.replace("\\n", "\n"),
			algorithm="ES256",
			headers={"kid": kid},
		)

	def request(self, method: str, path: str, **kwargs) -> dict:
		response = requests.request(
			method,
			"https://api.appstoreconnect.apple.com/v1/" + path,
			headers={"Authorization": "Bearer " + self.token},
			timeout=15,
			allow_redirects=False,
			**kwargs,
		)
		response.raise_for_status()
		if not 200 <= response.status_code < 300:
			raise Conflict("Unexpected redirect from Apple")
		return response.json() if response.content else {}

	def get(self, path: str, **params):
		body = self.request("GET", path, params=params)
		if body.get("links", {}).get("next"):
			raise Conflict("Incomplete Apple result set; narrow the query")
		return body["data"]

	def write(self, method: str, kind: str, key: str | None = None, **fields):
		obj = {"type": kind, **fields}
		if key:
			obj["id"] = identifier(key)
		return self.request(method, kind + ("/" + key if key else ""), json={"data": obj}).get("data")

	def verified_build(self, run: str, sha: str, app: str, workflow: str, branch: str, group: str) -> tuple:
		path = "ciBuildRuns/" + identifier(run)
		result = self.request("GET", path, params={"include": "workflow,sourceBranchOrTag"})
		row = result["data"]
		a = row["attributes"]
		ref = relation(row, "sourceBranchOrTag")
		if not (
			a["completionStatus"] == "SUCCEEDED"
			and not a["isPullRequestBuild"]
			and a["sourceCommit"]["commitSha"] == sha
			and relation(row, "workflow")["id"] == workflow
			and any(
				i["id"] == ref["id"]
				and i["type"] == ref["type"]
				and i["attributes"]["canonicalName"] == "refs/heads/" + branch
				for i in result["included"]
			)
		):
			raise Conflict("Production run identity mismatch")
		builds = self.get(path + "/builds")
		if not builds:
			raise Pending("Waiting for uploaded build")
		if len(builds) != 1:
			raise Conflict("Expected exactly one iOS build per release workflow")
		key = identifier(builds[0]["id"])
		build = self.request(
			"GET", "builds/" + key, params={"include": "app,betaGroups,preReleaseVersion,buildBetaDetail"}
		)
		row = build["data"]
		if relation(row, "app")["id"] != app or row["attributes"].get("expired"):
			raise Conflict("Wrong app or expired build")
		state = row["attributes"]["processingState"]
		if state in ("FAILED", "INVALID"):
			raise Conflict("Invalid upload")
		if state == "VALID" and row["attributes"].get("buildAudienceType") != "APP_STORE_ELIGIBLE":
			raise Conflict("Build is not confirmed eligible for the App Store")
		included = build["included"]
		target = next(
			(i["attributes"] for i in included if i["type"] == "betaGroups" and i["id"] == group), None
		)
		detail = next((i["attributes"] for i in included if i["type"] == "buildBetaDetails"), {})
		if (
			not target
			or state != "VALID"
			or (
				detail.get("internalBuildState") != "IN_BETA_TESTING"
				if target["isInternalGroup"]
				else detail.get("externalBuildState") != "IN_BETA_TESTING"
			)
		):
			raise Pending("Waiting for TestFlight processing or distribution")
		train = next(i["attributes"] for i in included if i["type"] == "preReleaseVersions")
		if train["platform"] != "IOS" or not re.fullmatch(r"\d+(?:\.\d+){0,2}", train["version"]):
			raise Conflict("Invalid iOS marketing version")
		return key, train["version"]
