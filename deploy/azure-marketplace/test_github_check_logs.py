import io
import json
import unittest
from unittest.mock import Mock, patch

import workspace_context as context


HEAD = "a" * 40
MERGE = "b" * 40
RUN = 46_409_083_322
JOB = 141_814_949_812
REPO = "https://api.github.com/repos/example/fixture"
ARGS = {"number": 17, "headSha": HEAD}
TOKEN = "local-broker-credential"
FAILURE = "Api.csproj : error NU1605: Detected package downgrade: Microsoft.EntityFrameworkCore.Sqlite from 10.0.15 to 10.0.0"


class CheckLogsTests(unittest.TestCase):
    def setUp(self):
        self.pr = {"number": 17, "state": "open", "head": {"sha": HEAD},
                   "base": {"repo": {"id": 31}}, "merge_commit_sha": MERGE}
        self.run = {"id": RUN, "repository": {"id": 31}, "head_sha": HEAD, "event": "pull_request",
                    "pull_requests": [{"number": 17}], "name": "Build", "run_attempt": 2, "status": "completed",
                    "conclusion": "failure", "html_url": "https://github.com/example/fixture/actions/runs/2"}
        self.job = {"id": JOB, "run_id": RUN, "head_sha": HEAD, "run_attempt": 2, "name": "build-test-deploy",
                    "status": "completed", "conclusion": "failure", "html_url": self.run["html_url"] + "/job/3",
                    "steps": [{"number": 5, "name": "Restore dependencies", "conclusion": "failure",
                               "started_at": "2026-11-30T11:25:00Z", "completed_at": "2026-11-30T11:25:21Z"}]}
        self.raw = ("2026-11-30T11:24:00.100Z Setup unrelated environment\n"
                    "2026-11-30T11:25:00.110Z Run dotnet restore app.sln\n"
                    f"2026-11-30T11:25:03.010Z {FAILURE}\n"
                    "2026-11-30T11:25:03.014Z Api -> Data -> Microsoft.EntityFrameworkCore.Sqlite (>= 10.0.15)\n"
                    "2026-11-30T11:25:21.010Z ##[error]Process completed with exit code 1.\n"
                    "2026-11-30T11:25:27.010Z Post job cleanup\n").encode()
        self.routes = {"/pulls/17": self.pr, f"/actions/runs/{RUN}": self.run, f"/actions/jobs/{JOB}": self.job}
        self.get = Mock(side_effect=self.routes.__getitem__)
        self.window = Mock(side_effect=self.read_window)

    def read_window(self, job, offset, size):
        self.assertEqual(job, JOB)
        if offset > len(self.raw):
            raise ValueError("Offset is outside this job log.")
        data = self.raw[offset:offset + size]
        return data, len(self.raw), offset + len(data) < len(self.raw)

    def read(self, **args):
        return context.github_check_logs(self.get, self.window, TOKEN, {**ARGS, **args})

    def test_run_discovery_pages_both_pr_revisions_and_filters_unrelated_runs(self):
        synthetic = {**self.run, "id": RUN + 1, "head_sha": MERGE}
        self.routes[f"/actions/runs?head_sha={HEAD}&per_page=10&page=2"] = {"total_count": 21, "workflow_runs": [
            self.run, {**self.run, "id": RUN + 2, "pull_requests": [{"number": 18}]},
            {**self.run, "id": RUN + 3, "repository": {"id": 32}}]}
        self.routes[f"/actions/runs?head_sha={MERGE}&per_page=10&page=2"] = {"total_count": 11, "workflow_runs": [
            synthetic, {**synthetic, "id": RUN + 4, "event": "push"}]}
        result = self.read(page=2)
        self.assertEqual([(r["runId"], r["runHeadSha"]) for r in result["runs"]], [(RUN, HEAD), (RUN + 1, MERGE)])
        self.assertEqual(result["nextPage"], 3)
        self.window.assert_not_called()

    def test_lists_current_attempt_jobs_and_reads_failed_step_output(self):
        self.routes[f"/actions/runs/{RUN}/attempts/2/jobs?per_page=10&page=1"] = {"total_count": 11, "jobs": [self.job]}
        listed = self.read(runId=RUN)
        self.assertEqual(listed["nextPage"], 2)
        job = listed["jobs"][0]
        self.assertEqual(job["failedSteps"], [{"number": 5, "name": "Restore dependencies", "conclusion": "failure"}])
        result = self.read(runId=RUN, jobId=job["jobId"])
        self.assertEqual((result["headSha"], result["runHeadSha"], result["attempt"]), (HEAD, HEAD, 2))
        self.assertIn("dotnet restore app.sln", result["log"])
        self.assertIn(FAILURE, result["log"])
        self.assertIn("Api -> Data", result["log"])
        self.assertNotIn("Setup unrelated", result["log"])
        self.assertNotIn("Post job cleanup", result["log"])
        self.assertEqual((result["view"], result["totalBytes"]), ("excerpt", len(self.raw)))

    def test_rejects_invalid_read_arguments_before_any_github_request(self):
        for invalid in ({"number": True}, {"headSha": "latest"}, {"runId": -1}, {"jobId": "12"}, {"runId": 2**63},
                        {"page": 0}, {"offset": 0}, {"offset": -1, "jobId": JOB}, {"page": 1, "jobId": JOB}):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.read(**invalid)
        self.get.assert_not_called()

    def test_rejects_unrelated_run_obsolete_job_ongoing_job_and_old_head_before_download(self):
        variants = [(self.pr["head"], "sha", MERGE), (self.run, "head_sha", "f" * 40),
                    (self.run, "pull_requests", [{"number": 18}]), (self.run, "repository", {"id": 99}),
                    (self.job, "head_sha", MERGE), (self.job, "run_attempt", 1), (self.job, "status", "in_progress"),
                    (self.job, "run_id", RUN + 1)]
        for target, key, value in variants:
            with self.subTest(key=key, value=value), patch.dict(target, {key: value}), self.assertRaises(ValueError):
                self.read(runId=RUN, jobId=JOB)
        self.window.assert_not_called()

    def test_discards_output_if_head_attempt_or_synthetic_merge_changes_during_download(self):
        self.job["head_sha"] = self.run["head_sha"] = MERGE
        for target, key, value, reason in ((self.run, "run_attempt", 3, "attempt"),
                                           (self.pr, "merge_commit_sha", "c" * 40, "test merge"),
                                           (self.pr["head"], "sha", "f" * 40, "PR head")):
            def race(*args):
                target[key] = value
                return self.read_window(*args)
            with self.subTest(key=key), patch.dict(target):
                self.window.side_effect = race
                with self.assertRaisesRegex(ValueError, reason):
                    self.read(jobId=JOB)

    def test_excerpt_samples_large_logs_and_raw_pages_reach_the_middle(self):
        self.raw = b"x\n" * context.LOG_SAMPLE + self.raw + b"y\n" * context.LOG_SAMPLE
        summary = self.read(jobId=JOB)
        self.assertEqual(summary["firstOffset"], 0)
        self.assertEqual([c.args[2] for c in self.window.call_args_list], [context.LOG_SAMPLE] * 2)
        offset, pages = 0, []
        while offset is not None:
            page = self.read(jobId=JOB, offset=offset)
            pages.append(page["log"])
            offset = page["nextOffset"]
        self.assertEqual("".join(pages).encode(), self.raw)
        self.assertIn(FAILURE, "".join(pages))
        self.assertIsNone(self.read(jobId=JOB, offset=len(self.raw))["nextOffset"])
        with self.assertRaisesRegex(ValueError, "outside"):
            self.read(jobId=JOB, offset=len(self.raw) + 1)

    def test_pages_preserve_unicode_and_mask_credentials_even_across_a_page_boundary(self):
        for secret in (TOKEN, "ghp_" + "x" * 40, "Authorization: Bearer abc123xyz", "?sig=verysecretvalue"):
            text = "x " * ((context.LOG_PAGE - 4) // 2) + secret + "\n"
            self.raw = text.encode()
            page = self.read(jobId=JOB, offset=0)
            joined = page["log"] + self.read(jobId=JOB, offset=page["nextOffset"])["log"]
            self.assertNotIn(secret, joined)
            self.assertNotIn(secret[-5:], joined)
            self.assertIn("*****", joined)
        self.raw = b"x" * (context.LOG_PAGE - 1) + "✓done".encode()
        first = self.read(jobId=JOB, offset=0)
        self.assertEqual(first["nextOffset"], context.LOG_PAGE - 1)
        self.assertEqual(first["log"] + self.read(jobId=JOB, offset=first["nextOffset"])["log"], self.raw.decode())

    def test_access_and_retention_errors_explain_what_github_returned(self):
        config = {"githubOwner": "example", "githubRepo": "fixture"}
        def fetch(url, hosts, headers):
            return url, "application/json", json.dumps(self.get(url.removeprefix(REPO))).encode()
        with patch.object(context, "fetch", side_effect=fetch):
            for code, reason in ((403, "Actions read"), (404, "retained"), (410, "no longer retains")):
                with self.subTest(code=code), patch.object(context, "job_log_window", side_effect=context.RemoteStatus(code)):
                    with self.assertRaisesRegex(ValueError, f"HTTP {code}.*{reason}"):
                        context.github_context("github_check_logs", 17, config, TOKEN, check_args={**ARGS, "jobId": JOB})


class LogTransportTests(unittest.TestCase):
    @staticmethod
    def response(status, data=b"", **headers):
        return Mock(status=status, read=io.BytesIO(data).read, getheader=headers.get)

    def test_checks_range_boundaries_and_incomplete_responses(self):
        read = context.read_log_range
        self.assertEqual(read(self.response(206, b"ab", **{"Content-Range": "bytes 3-4/5"}), 3, 4), (b"ab", 5, False))
        self.assertEqual(read(self.response(416, **{"Content-Range": "bytes */5"}), 5, 4), (b"", 5, False))
        self.assertEqual(read(self.response(200, b"012345", **{"Content-Length": "6"}), 2, 3), (b"234", 6, True))
        for response in (self.response(206, b"x", **{"Content-Range": "bytes 3-4/5"}),
                         self.response(206, b"xx", **{"Content-Range": "bytes 2-3/5"}),
                         self.response(206, b"x"), self.response(416, **{"Content-Range": "bytes */5"}),
                         self.response(200, b"0123", **{"Content-Length": "8"})):
            with self.subTest(response=response), self.assertRaises(ValueError):
                read(response, 3, 4)

    def test_authenticated_api_redirect_uses_only_anonymous_bounded_blob_download(self):
        location = "https://results.blob.core.windows.net/private/log?sig=temporary"
        responses = [self.response(302, Location=location), self.response(206, b"ab", **{"Content-Range": "bytes 7-8/10"})]
        connections = [Mock(getresponse=Mock(return_value=r)) for r in responses]
        with patch.object(context, "PublicHTTPS", side_effect=connections) as open_connection:
            result = context.job_log_window(REPO, {"Authorization": "Bearer fixture"}, JOB, 7, 2)
        self.assertEqual(result, (b"ab", 10, True))
        self.assertEqual([c.args[0] for c in open_connection.call_args_list], ["api.github.com", "results.blob.core.windows.net"])
        api, blob = [c.request.call_args for c in connections]
        self.assertEqual(api.args, ("GET", f"/repos/example/fixture/actions/jobs/{JOB}/logs"))
        self.assertIn("Authorization", api.kwargs["headers"])
        self.assertEqual(blob.kwargs["headers"]["Range"], "bytes=7-8")
        self.assertNotIn("Authorization", blob.kwargs["headers"])

    def test_rejects_unapproved_or_malformed_download_location_before_connecting_to_it(self):
        for location in ("http://results.blob.core.windows.net/log", "https://unrelated.example/log",
                         "https://user@results.blob.core.windows.net/log", "https://results.blob.core.windows.net:444/log",
                         "https://blob.core.windows.net.example/log", "https://127.0.0.1/log"):
            connection = Mock(getresponse=Mock(return_value=self.response(302, Location=location)))
            with self.subTest(location=location), patch.object(context, "PublicHTTPS", return_value=connection) as open_connection:
                with self.assertRaisesRegex(ValueError, "unsupported"):
                    context.job_log_window(REPO, {"Authorization": "Bearer fixture"}, JOB, 0, 20)
                self.assertEqual(open_connection.call_count, 1)


if __name__ == "__main__":
    unittest.main()
