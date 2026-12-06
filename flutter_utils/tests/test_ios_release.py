"""Offline release-boundary tests. No shared Redis, database or store writes."""

import hmac
import inspect
import json
from datetime import date, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from frappe import _dict

from flutter_utils.api import ios_release as receiver
from flutter_utils.ios_release import worker
from flutter_utils.ios_release.apple import Apple, Conflict, Pending
from flutter_utils.ios_release.submit import submit


class TestReleaseReceivers(TestCase):
	def setUp(self):
		self.f = self.enterContext(patch.object(receiver, "frappe"))
		self.f.throw.side_effect = ValueError("rejected")
		self.s = self.f.get_doc.return_value
		self.s.enabled = True
		self.s.get_password.return_value = "private"
		self.s.apple_app, self.s.workflow, self.s.branch = "123", "workflow", "production"
		self.f.db.exists.return_value = False
		self.f.request.args.get.return_value = "private"

	def test_signed_store_delivery_and_tamper(self):
		payload = {
			"data": {
				"type": "appStoreVersionAppVersionStateUpdated",
				"id": "event",
				"relationships": {"instance": {"data": {"type": "appStoreVersions", "id": "version"}}},
			}
		}
		raw = json.dumps(payload).encode()
		self.f.request.get_data.return_value = raw
		self.f.request.get_json.return_value = payload
		self.f.get_request_header.return_value = "hmacsha256=" + hmac.digest(b"private", raw, "sha256").hex()
		self.assertTrue(inspect.unwrap(receiver.version_changed)()["accepted"])
		self.f.get_doc.return_value.insert.assert_called_once()
		self.f.enqueue.assert_called_once_with(
			"flutter_utils.ios_release.worker.process", event="store-event", enqueue_after_commit=True
		)
		self.f.request.get_data.return_value = raw + b" "
		with self.assertRaises(ValueError):
			inspect.unwrap(receiver.version_changed)()
		self.assertEqual(self.f.enqueue.call_count, 1)

	def test_cloud_scope_replay_and_auth(self):
		body = {
			"metadata": {"attributes": {"eventType": "BUILD_COMPLETED"}},
			"ciBuildRun": {
				"id": "run",
				"attributes": {"sourceCommit": {"commitSha": "a" * 40}, "completionStatus": "SUCCEEDED"},
			},
			"app": {"id": "123"},
			"ciWorkflow": {"id": "workflow"},
			"scmGitReference": {"attributes": {"canonicalName": "refs/heads/development"}},
		}
		self.f.request.get_json.return_value = body
		call = inspect.unwrap(receiver.cloud_completed)
		self.assertFalse(call()["accepted"])
		body["scmGitReference"]["attributes"]["canonicalName"] = "refs/heads/production"
		self.f.db.exists.return_value = True
		self.assertTrue(call()["accepted"])
		self.f.enqueue.assert_not_called()
		self.f.request.args.get.return_value = ""
		with self.assertRaises(ValueError):
			call()

	def test_invalid_receipt_and_retry_permission(self):
		self.f.request.get_json.return_value = {
			"run": "r",
			"build": "wrong",
			"version_id": "v",
			"status": "Submitted",
		}
		self.f.get_request_header.return_value = "private"
		with self.assertRaises(ValueError):
			inspect.unwrap(receiver.submission_result)()
		self.f.get_doc.return_value.save.assert_not_called()
		self.f.only_for.side_effect = PermissionError()
		with self.assertRaises(PermissionError):
			inspect.unwrap(receiver.retry_event)("cloud-r")
		self.f.enqueue.assert_not_called()


class TestReleasePolicy(TestCase):
	@patch.object(worker, "now_datetime", return_value=datetime(2026, 12, 6, 10))
	@patch.object(worker, "dispatch")
	@patch.object(worker, "Apple")
	@patch.object(worker, "frappe")
	def test_pending_build_stays_on_backend_until_ready(self, f, apple, dispatch, _clock):
		doc = _dict(
			status="Pending",
			next_attempt=worker.now_datetime(),
			apple_app="123",
			kind="Cloud",
			attempts=0,
			resource_id="run",
			source_sha="a" * 40,
			save=Mock(),
		)
		s = _dict(enabled=1, apple_app="123", get_password=Mock())
		f.get_doc.side_effect = [doc, s, doc, s]
		apple.return_value.verified_build.side_effect = [Pending("processing"), ("exact", "1.2")]
		worker.process("cloud-run")
		self.assertEqual(doc.status, "Pending")
		self.assertGreater(doc.next_attempt, worker.now_datetime())
		dispatch.assert_not_called()
		doc.next_attempt = worker.now_datetime()
		worker.process("cloud-run")
		dispatch.assert_called_once_with(s, doc, "exact")
		self.assertEqual((doc.status, doc.build_id, doc.version_string), ("Dispatched", "exact", "1.2"))

	def test_approval_then_availability_then_late_event(self):
		for app, logical in (("123", "first_app"), ("456", "second_app")):
			with (
				self.subTest(app=app),
				patch.object(worker, "frappe") as f,
				patch.object(worker, "storefront_date") as lookup,
			):
				s = _dict(apple_app=app, logical_app=logical, countries="US,IN", sync_available_version=1)
				p = _dict(app_identifier=logical, enable_app_settings=1, ios_current_version="1.9")
				f.get_doc.return_value = p
				f.db.exists.return_value = True
				lookup.return_value = date(2026, 12, 6)
				a = {
					"versionString": "1.10",
					"platform": "IOS",
					"appVersionState": "PENDING_DEVELOPER_RELEASE",
				}
				api = Mock()
				api.get.return_value = {
					"id": "v",
					"relationships": {"app": {"data": {"id": app}}, "build": {"data": {"id": "b"}}},
					"attributes": a,
				}
				doc = _dict(resource_id="v")
				worker.sync_store(s, api, doc)
				lookup.assert_not_called()
				f.db.set_single_value.assert_not_called()
				a["appVersionState"] = "READY_FOR_DISTRIBUTION"
				lookup.side_effect = Pending("not in IN yet")
				with self.assertRaises(Pending):
					worker.sync_store(s, api, doc)
				f.db.set_single_value.assert_not_called()
				lookup.side_effect = None
				worker.sync_store(s, api, doc)
				f.db.set_single_value.assert_called_once_with(
					"Flutter Utils Settings",
					{"ios_current_version": "1.10", "ios_released_on": date(2026, 12, 6)},
				)
				p.ios_current_version = "1.11"
				worker.sync_store(s, api, doc)
				self.assertEqual(f.db.set_single_value.call_count, 1)
				api.get.return_value["relationships"]["app"]["data"]["id"] = "another"
				with self.assertRaises(Conflict):
					worker.sync_store(s, api, doc)


class TestSubmission(TestCase):
	def test_only_run_linked_store_eligible_build_in_required_group(self):
		api = Mock(spec=Apple)
		run = {
			"data": {
				"attributes": {
					"completionStatus": "SUCCEEDED",
					"isPullRequestBuild": False,
					"sourceCommit": {"commitSha": "sha"},
				},
				"relationships": {
					"workflow": {"data": {"id": "wf"}},
					"sourceBranchOrTag": {"data": {"id": "ref", "type": "scmGitReferences"}},
				},
			},
			"included": [
				{"type": "scmGitReferences", "id": "ref", "attributes": {"canonicalName": "refs/heads/prod"}}
			],
		}
		build = {
			"data": {
				"attributes": {"processingState": "VALID", "buildAudienceType": "APP_STORE_ELIGIBLE"},
				"relationships": {"app": {"data": {"id": "123"}}},
			},
			"included": [
				{"type": "betaGroups", "id": "group", "attributes": {"isInternalGroup": True}},
				{"type": "buildBetaDetails", "attributes": {"internalBuildState": "IN_BETA_TESTING"}},
				{"type": "preReleaseVersions", "attributes": {"platform": "IOS", "version": "1.3"}},
			],
		}
		api.get.return_value = [{"id": "exact"}]
		api.request.side_effect = [run, build] * 3

		def verify(group="group"):
			return Apple.verified_build(api, "run", "sha", "123", "wf", "prod", group)

		self.assertEqual(verify(), ("exact", "1.3"))
		with self.assertRaises(Pending):
			verify("other")
		build["data"]["attributes"]["buildAudienceType"] = "INTERNAL_ONLY"
		with self.assertRaises(Conflict):
			verify()
		for c in api.get.call_args_list:
			self.assertEqual(c.args, ("ciBuildRuns/run/builds",))

	def test_wrong_run_never_selects_build(self):
		api = Mock(spec=Apple)
		api.request.return_value = {
			"data": {
				"attributes": {
					"completionStatus": "SUCCEEDED",
					"isPullRequestBuild": False,
					"sourceCommit": {"commitSha": "other"},
				},
				"relationships": {"sourceBranchOrTag": {"data": {"id": "ref"}}},
			}
		}
		with self.assertRaises(Conflict):
			Apple.verified_build(api, "run", "expected", "app", "workflow", "production", "group")
		api.get.assert_not_called()

	def test_draft_and_live_submit_exact_version_only(self):
		row = {
			"id": "version",
			"attributes": {"appVersionState": "PREPARE_FOR_SUBMISSION"},
			"relationships": {"build": {"data": None}},
		}
		api = Mock()
		locales = [{"id": "locale", "attributes": {"locale": "en-US"}}]
		items = [
			{"relationships": {"appStoreVersion": {"data": {"type": "appStoreVersions", "id": "version"}}}}
		]
		with TemporaryDirectory() as tmp:
			root = Path(tmp)
			(root / "1.1").mkdir()
			(root / "1.1/en-US.txt").write_text("A real update.")
			api.get.side_effect = [[row], locales]
			self.assertEqual(submit(api, "app", "build", "1.1", False, root), ("version", "Draft"))
			self.assertEqual(
				[c.args[1] for c in api.write.call_args_list],
				["appStoreVersionLocalizations", "appStoreVersions"],
			)
			api.reset_mock()
			api.get.side_effect = [[row], locales, [], items]
			api.write.return_value = {"id": "review"}
			self.assertEqual(submit(api, "app", "build", "1.1", True, root), ("version", "Submitted"))
			api.write.assert_called_with(
				"PATCH", "reviewSubmissions", "review", attributes={"submitted": True}
			)
			row["attributes"]["appVersionState"] = "WAITING_FOR_REVIEW"
			row["relationships"]["build"]["data"] = {"id": "build"}
			api.reset_mock()
			api.get.side_effect = [[row], [row]]
			self.assertEqual(submit(api, "app", "build", "1.1", True, root), ("version", "Submitted"))
			with self.assertRaises(Conflict):
				submit(api, "app", "other", "1.1", True, root)
			api.write.assert_not_called()
