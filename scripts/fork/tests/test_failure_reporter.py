"""Replay the watchdog's executable steps without contacting GitHub."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import unittest

from test_webapi_release import ShellFixture, workflow_step


FAKE_GH = r'''
# jq.exe ends its lines with CRLF.
jq() { command jq "$@" | tr -d '\r'; }

gh() {
  local endpoint file filter='' title='' label='' body=''
  case "$1 $2" in
    'label create') return 0 ;;
    'issue list') cat "$FIXTURE_DIR/issues.json"; return ;;
    'issue create')
      shift 2
      while (($#)); do
        case "$1" in
          --title) title="$2"; shift 2 ;;
          --label) label="$2"; shift 2 ;;
          --body-file) body="$2"; shift 2 ;;
          *) echo "Unexpected issue argument: $1" >&2; return 99 ;;
        esac
      done
      jq -n --arg title "$title" --arg label "$label" --rawfile body "$body" \
        '{title: $title, label: $label, body: $body}' > "$FIXTURE_DIR/created.json"
      return ;;
    'run list') file="$FIXTURE_DIR/sweep.json"; shift 2 ;;
    'release list') file="$FIXTURE_DIR/releases.json"; shift 2 ;;
    api\ *)
      endpoint="$2"
      shift 2
      case "$endpoint" in
        repos/*/actions/runs/*/rerun-failed-jobs)
          [[ "$*" == "--method POST" ]] || { echo "Unexpected re-run arguments: $*" >&2; return 99; }
          echo "$endpoint" >> "$FIXTURE_DIR/reruns.txt"
          [[ -f "$FIXTURE_DIR/refusal.txt" ]] || { echo '{}'; return 0; }
          # What GitHub answers with a refusal: the body on stdout, gh's line on stderr.
          jq -Rn --arg m "$(cat "$FIXTURE_DIR/refusal.txt")" '{message: $m, status: "403"}'
          echo "gh: $(cat "$FIXTURE_DIR/refusal.txt") (HTTP 403)" >&2
          [[ ! -f "$FIXTURE_DIR/run-after-refusal.json" ]] \
            || cp "$FIXTURE_DIR/run-after-refusal.json" "$FIXTURE_DIR/run-$(cut -d/ -f6 <<<"$endpoint").json"
          return 1 ;;
        repos/*/actions/workflows/build-osx.yml/runs\?branch=8.0.6.3\&*) file="$FIXTURE_DIR/tag-runs.json" ;;
        repos/*/actions/runs/*/jobs\?*) file="$FIXTURE_DIR/jobs.json" ;;
        repos/*/actions/runs/*) file="$FIXTURE_DIR/run-${endpoint##*/}.json" ;;
        repos/*/check-runs/*/annotations*)
          # One job's own annotations, or the answer shared by every job.
          file="$(cut -d/ -f5 <<<"$endpoint")"
          [[ ! -f "$FIXTURE_DIR/unreadable-$file" ]] || { echo "gh: Server Error (HTTP 502)" >&2; return 1; }
          file="$FIXTURE_DIR/annotations-$file.json"
          [[ -f "$file" ]] || file="$FIXTURE_DIR/annotations.json" ;;
        *) echo "Unexpected API endpoint: $endpoint" >&2; return 99 ;;
      esac ;;
    *) echo "Unexpected gh command: $*" >&2; return 99 ;;
  esac
  [[ -f "$file" ]] || return 1
  while (($#)); do
    case "$1" in
      --jq) filter="$2"; shift 2 ;;
      *) shift ;;
    esac
  done
  if [[ -n "$filter" ]]; then jq -r "$filter" "$file"; else cat "$file"; fi
}
'''

NO_RUNNER = "The job was not acquired by Runner of type hosted even after multiple attempts"
CAPACITY_NOTICE = ("Due to capacity constraints, jobs targeting macOS arm64 runners may "
                   "experience longer queue times.")


def hours_ago(hours: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")


class ReporterFixture(ShellFixture):
    def setUp(self) -> None:
        super().setUp()
        self.run_id = 41330972322
        self.run = {
            "name": "build v2rayN.WebAPI", "event": "push", "head_branch": "patches",
            "path": ".github/workflows/build-WebAPI.yml", "conclusion": "failure",
            "head_sha": "49c1458b9d24b1fccf9e0cd0007869002043f3f0",
            "html_url": f"https://github.com/example/fork/actions/runs/{self.run_id}",
            "run_started_at": "2026-11-01T17:00:00Z", "updated_at": "2026-11-01T17:10:00Z",
            "pull_requests": [],
        }
        self.jobs = {"jobs": [{
            "id": 100, "name": "Backend, ServiceLib, package smoke", "conclusion": "failure",
            "html_url": "https://github.com/example/fork/actions/runs/1/job/100",
            "steps": [{"name": "Check patch whitespace", "conclusion": "failure"}],
        }]}
        self.annotations = [{"annotation_level": "failure", "message": "Process completed with exit code 128."}]
        self.issues = []

    def write_json(self, name: str, value: object) -> None:
        (self.work / name).write_text(json.dumps(value), encoding="utf-8")

    def report(self, runs: str | None = None) -> dict | None:
        self.write_json(f"run-{self.run_id}.json", self.run)
        self.write_json("jobs.json", self.jobs)
        self.write_json("annotations.json", self.annotations)
        self.write_json("issues.json", self.issues)
        created = self.work / "created.json"
        created.unlink(missing_ok=True)
        result = self.shell(FAKE_GH + workflow_step(
            "report-failure.yml", "report", name="Open an issue for each failure"), {
                "FIXTURE_DIR": self.work.as_posix(), "GH_REPO": "example/fork",
                "RUNS": runs or str(self.run_id),
            })
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return json.loads(created.read_text(encoding="utf-8")) if created.exists() else None


class FailureReporter(ReporterFixture):
    def test_patch_push_failure_reports_ci_without_claiming_a_release(self) -> None:
        issue = self.report()
        self.assertEqual(issue["label"], "ci-check-failure")
        self.assertTrue(issue["title"].startswith("CI check failed:"))
        self.assertIn("Check patch whitespace", issue["body"])
        self.assertIn("exit code 128", issue["body"])
        self.assertIn("does not publish a release", issue["body"])
        self.assertNotIn("this release was not published", issue["body"])
        self.assertNotIn("gh workflow run", issue["body"])
        self.assertNotIn("once the release completes", issue["body"])

    def test_development_classification_uses_the_workflow_path(self) -> None:
        self.run["name"] = "Renamed API checks"
        self.assertEqual(self.report()["label"], "ci-check-failure")

    def test_release_wrapper_retains_its_release_report(self) -> None:
        self.run.update(name="release v2rayN.WebAPI", event="workflow_dispatch",
                        head_branch="7.25.6.42", path=".github/workflows/release-WebAPI.yml")
        issue = self.report()
        self.assertEqual(issue["label"], "release-failure")
        self.assertTrue(issue["title"].startswith("Release blocked:"))
        self.assertIn("once the release completes", issue["body"])

    def test_platform_release_retains_the_exact_rebuild_command(self) -> None:
        self.run.update(name="release Linux", event="workflow_dispatch",
                        head_branch="7.25.6.42", path=".github/workflows/build-linux.yml")
        issue = self.report()
        self.assertEqual(issue["label"], "release-failure")
        self.assertIn("gh workflow run build-linux.yml --repo example/fork --ref refs/tags/7.25.6.42", issue["body"])

    def test_pull_request_report_keeps_its_existing_route(self) -> None:
        self.run.update(event="pull_request", pull_requests=[{"number": 12}])
        issue = self.report()
        self.assertEqual(issue["label"], "pr-check-failure")
        self.assertTrue(issue["title"].startswith("PR check failed:"))
        self.assertIn("| Pull request | #12 |", issue["body"])

    def test_other_push_workflows_are_not_reclassified(self) -> None:
        self.run.update(name="auto release", path=".github/workflows/auto-release.yml")
        self.assertEqual(self.report()["label"], "release-failure")

    def test_missing_workflow_identity_is_still_reported(self) -> None:
        self.run.update(name=None, path=None)
        issue = self.report()
        self.assertEqual(issue["label"], "release-failure")
        self.assertIn("GitHub did not record which workflow", issue["body"])

    def test_open_and_closed_existing_reports_prevent_duplicates(self) -> None:
        for state in ("open", "closed"):
            with self.subTest(state=state):
                self.issues = [{"number": 40, "state": state,
                                "title": f"Release blocked: old title (run #{self.run_id})"}]
                self.assertIsNone(self.report())

    def test_an_unreadable_run_does_not_hide_the_next_failure(self) -> None:
        self.assertIsNotNone(self.report(f"999 {self.run_id}"))

    def test_manual_cancellation_is_not_reported(self) -> None:
        self.run["conclusion"] = "cancelled"
        self.jobs["jobs"][0]["conclusion"] = "cancelled"
        self.annotations = [{"message": "The run was canceled by @maintainer."}]
        self.assertIsNone(self.report())

    def test_timeout_cancellation_remains_a_ci_report(self) -> None:
        self.run["conclusion"] = "cancelled"
        self.jobs["jobs"][0]["conclusion"] = "cancelled"
        self.annotations = [{"message": "The job has exceeded the maximum execution time of 6h0m0s"}]
        issue = self.report()
        self.assertEqual(issue["label"], "ci-check-failure")
        self.assertIn("exceeded the maximum execution time", issue["body"])
        self.assertNotIn("this release was not published", issue["body"])

    def test_startup_failure_does_not_get_release_recovery_instructions(self) -> None:
        self.run["conclusion"] = "startup_failure"
        self.jobs = {"jobs": []}
        issue = self.report()
        self.assertEqual(issue["label"], "ci-check-failure")
        self.assertIn("GitHub could not start", issue["body"])
        self.assertNotIn("once the release completes", issue["body"])

    def test_collection_keeps_development_checks_and_excludes_mirror_pushes(self) -> None:
        now = hours_ago(0)
        self.write_json("sweep.json", [
            {"databaseId": self.run_id, "conclusion": "failure", "updatedAt": now,
             "name": self.run["name"], "headBranch": "patches", "event": "push"},
            {"databaseId": 999, "conclusion": "failure", "updatedAt": now,
             "name": "release Linux", "headBranch": "master", "event": "push"},
        ])
        for event in ("schedule", "workflow_run"):
            with self.subTest(event=event):
                output = self.work / "output"
                output.unlink(missing_ok=True)
                result = self.shell(FAKE_GH + workflow_step("report-failure.yml", "report", step_id="collect"), {
                    "FIXTURE_DIR": self.work.as_posix(), "GH_REPO": "example/fork",
                    "EVENT": event, "GITHUB_OUTPUT": output.as_posix(),
                    "TRIGGER_RUN": str(self.run_id), "TRIGGER_CONCLUSION": "failure",
                    "TRIGGER_EVENT": "push", "TRIGGER_BRANCH": "patches",
                })
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(output.read_text().strip(), f"runs={self.run_id}")


class RunnerStarvation(ReporterFixture):
    """Jobs GitHub found no hosted runner for: no step ran, so nothing here is broken."""

    def setUp(self) -> None:
        super().setUp()
        self.run.update(name="release macOS", event="workflow_dispatch", head_branch="8.0.6.3",
                        path=".github/workflows/build-osx.yml", status="completed",
                        run_attempt=1, created_at=hours_ago(2))
        self.jobs = {"jobs": [
            self.job(100, "build / build x64 arm64 (x64)", "success"),
            self.job(101, "package and release macOS dmg (x64)", "cancelled"),
            self.job(102, "package and release macOS dmg (arm64)", "success"),
            self.job(103, "sign and upload macOS dmg", "skipped"),
        ]}
        self.notes = {101: [
            {"annotation_level": "failure", "message": NO_RUNNER},
            {"annotation_level": "notice", "message": CAPACITY_NOTICE},
        ]}
        self.annotations = []
        self.releases = [{"tagName": "8.0.6.3", "isPrerelease": True}]
        self.other_runs = []
        self.unreadable = []
        self.refusal = None
        self.after_refusal = None

    @staticmethod
    def job(job_id: int, name: str, conclusion: str | None) -> dict:
        return {"id": job_id, "name": name, "conclusion": conclusion, "steps": [],
                "html_url": f"https://github.com/example/fork/actions/runs/1/job/{job_id}"}

    def report(self, runs: str | None = None) -> dict | None:
        if self.releases is not None:
            self.write_json("releases.json", self.releases)
        if self.other_runs is not None:
            tag_runs = [dict(id=self.run_id, status="completed"), *self.other_runs]
            self.write_json("tag-runs.json", {"workflow_runs": tag_runs})
        for job_id, notes in self.notes.items():
            self.write_json(f"annotations-{job_id}.json", notes)
        for job_id in self.unreadable:
            (self.work / f"unreadable-{job_id}").touch()
        if self.refusal:
            (self.work / "refusal.txt").write_text(self.refusal, encoding="utf-8")
        if self.after_refusal:
            self.write_json("run-after-refusal.json", self.after_refusal)
        return super().report(runs)

    def reruns(self) -> list[str]:
        requests = self.work / "reruns.txt"
        return requests.read_text(encoding="utf-8").split() if requests.exists() else []

    def assert_rerun_only(self) -> None:
        self.assertIsNone(self.report())
        self.assertEqual(self.reruns(), [f"repos/example/fork/actions/runs/{self.run_id}/rerun-failed-jobs"])

    def assert_issue_only(self) -> dict:
        issue = self.report()
        self.assertIsNotNone(issue)
        self.assertEqual(self.reruns(), [])
        return issue

    def assert_silent(self) -> None:
        self.assertIsNone(self.report())
        self.assertEqual(self.reruns(), [])

    def assert_starvation_text(self, issue: dict) -> None:
        self.assertIn("- `package and release macOS dmg (x64)`", issue["body"])
        # A platform build starts afresh under a new run id, which the watchdog
        # follows; this id has its issue and will not be looked at again.
        platform_build = self.run["path"].endswith("build-osx.yml")
        self.assertEqual(platform_build, "gh workflow run build-osx.yml" in issue["body"])
        self.assertNotEqual(platform_build, f"gh run rerun {self.run_id} --repo example/fork --failed" in issue["body"])
        self.assertNotIn("githubstatus.com", issue["body"])
        self.assertNotIn("Address the failed check", issue["body"])

    def test_starved_jobs_are_run_again_without_an_issue(self) -> None:
        self.assert_rerun_only()

    def test_a_starved_patch_check_is_run_again(self) -> None:
        self.run.update(name="build v2rayN.WebAPI", event="push", head_branch="patches",
                        path=".github/workflows/build-WebAPI.yml")
        self.assert_rerun_only()

    def test_a_release_nobody_waits_for_is_not_rebuilt(self) -> None:
        for newest in ({"tagName": "8.0.6.4", "isPrerelease": True}, {"tagName": "8.0.6.4", "isPrerelease": False},
                       {"tagName": "8.0.6.3", "isPrerelease": False}):
            with self.subTest(newest=newest):
                self.releases = [newest, {"tagName": "8.0.6.3", "isPrerelease": True}]
                self.assert_issue_only()

    def test_a_build_with_a_successor_or_a_rival_is_not_repeated(self) -> None:
        # Two builds of one tag upload the same files; the later one wins.
        for other in (dict(id=self.run_id + 1, status="completed"), dict(id=self.run_id + 1, status="queued"),
                      dict(id=self.run_id - 1, status="in_progress")):
            with self.subTest(other=other):
                self.other_runs = [other]
                self.assert_issue_only()

    def test_an_earlier_finished_build_does_not_prevent_the_rerun(self) -> None:
        self.other_runs = [dict(id=self.run_id - 1, status="completed")]
        self.assert_rerun_only()

    def test_a_release_that_cannot_be_checked_is_reported(self) -> None:
        # Waiting for the next sweep could outlast the day a run stays listed.
        for name in ("releases", "other_runs"):
            with self.subTest(unreadable=name):
                for file in ("releases.json", "tag-runs.json"):
                    (self.work / file).unlink(missing_ok=True)
                self.releases = [{"tagName": "8.0.6.3", "isPrerelease": True}]
                self.other_runs = []
                setattr(self, name, None)
                self.assert_issue_only()

    def test_a_pull_request_run_is_never_started_by_the_watchdog(self) -> None:
        self.run.update(event="pull_request", head_branch="topic")
        self.assertEqual(self.assert_issue_only()["label"], "pr-check-failure")

    def test_a_sibling_cancelled_by_the_matrix_does_not_prevent_the_rerun(self) -> None:
        self.jobs["jobs"][2]["conclusion"] = "cancelled"
        self.notes[102] = [{"message": 'The strategy configuration was canceled because "dmg.x64" failed'}]
        self.assert_rerun_only()

    def test_a_run_recorded_as_cancelled_is_run_again(self) -> None:
        self.run["conclusion"] = "cancelled"
        self.assert_rerun_only()

    def test_a_real_failure_is_reported_at_once_and_names_the_starved_job(self) -> None:
        for conclusion in ("failure", "timed_out", "action_required", None):
            with self.subTest(conclusion=conclusion):
                self.jobs["jobs"][2]["conclusion"] = conclusion
                issue = self.assert_issue_only()
                self.assertIn("- `package and release macOS dmg (x64)`", issue["body"])
                self.assertIn("gh workflow run build-osx.yml", issue["body"])

    def test_a_job_over_its_time_limit_is_reported(self) -> None:
        self.jobs["jobs"][2]["conclusion"] = "cancelled"
        self.notes[102] = [{"message": "The job has exceeded the maximum execution time of 6h0m0s"}]
        for conclusion in ("failure", "cancelled"):
            with self.subTest(conclusion=conclusion):
                self.run["conclusion"] = conclusion
                self.assertIn("exceeded the maximum execution time", self.assert_issue_only()["body"])

    def test_a_deliberate_cancel_is_never_undone(self) -> None:
        self.jobs["jobs"][2]["conclusion"] = "cancelled"
        for message in ("The run was canceled by @maintainer.",
                        "Canceling since a higher priority waiting request for report-failure exists"):
            with self.subTest(message=message):
                self.notes[102] = [{"message": message}]
                self.run["conclusion"] = "cancelled"
                self.assert_silent()
                self.run["conclusion"] = "failure"
                self.assert_issue_only()

    def test_the_capacity_notice_alone_is_not_starvation(self) -> None:
        self.run["conclusion"] = "cancelled"
        for others in ([{"message": "The run was canceled by @maintainer."}], []):
            with self.subTest(others=others):
                self.notes[101] = [*others, {"message": CAPACITY_NOTICE}]
                self.assert_silent()

    def test_unreadable_annotations_never_lead_to_a_rerun(self) -> None:
        self.jobs["jobs"][2]["conclusion"] = "cancelled"
        self.unreadable = [102]
        self.assert_issue_only()
        self.run["conclusion"] = "cancelled"
        self.assert_silent()

    def test_starvation_for_a_day_is_reported_with_the_way_out(self) -> None:
        self.run.update(created_at=hours_ago(25), run_attempt=9)
        for event, branch, path, label in (
                ("workflow_dispatch", "8.0.6.3", "build-osx.yml", "release-failure"),
                ("push", "patches", "build-WebAPI.yml", "ci-check-failure"),
                ("pull_request", "topic", "build-WebAPI.yml", "pr-check-failure")):
            with self.subTest(label=label):
                self.run.update(event=event, head_branch=branch, path=f".github/workflows/{path}")
                issue = self.assert_issue_only()
                self.assertEqual(issue["label"], label)
                self.assert_starvation_text(issue)
                self.assertIn("attempt 9", issue["body"])

    def test_a_run_without_a_creation_date_is_reported(self) -> None:
        del self.run["created_at"]
        self.assert_issue_only()

    def test_a_refused_rerun_is_reported_with_the_refusal(self) -> None:
        self.refusal = "Resource not accessible by integration"
        issue = self.report()
        self.assertEqual(len(self.reruns()), 1)
        self.assert_starvation_text(issue)
        self.assertIn(f"again: gh: {self.refusal} (HTTP 403)", issue["body"])

    def test_a_run_somebody_else_restarted_is_left_alone(self) -> None:
        self.refusal = "This workflow is already running"
        self.assertIsNone(self.report())
        self.refusal = "Server Error"
        self.after_refusal = dict(self.run, status="queued", conclusion=None)
        self.assertIsNone(self.report())

    def test_a_run_in_progress_is_not_judged(self) -> None:
        self.run.update(status="in_progress", conclusion=None, run_attempt=2)
        self.assert_silent()

    def test_a_reported_run_is_not_run_again(self) -> None:
        self.issues = [{"number": 40, "title": f"Release blocked: release macOS (run #{self.run_id})"}]
        self.assert_silent()


class RunSelection(ShellFixture):
    def collect(self, event: str, conclusion: str = "", trigger: str = "workflow_dispatch",
                branch: str = "8.0.6.3") -> str:
        (self.work / "sweep.json").write_text(json.dumps([
            {"databaseId": 77, "conclusion": "failure", "updatedAt": hours_ago(1),
             "name": "release macOS", "headBranch": "8.0.6.3", "event": "workflow_dispatch"},
            {"databaseId": 78, "conclusion": "failure", "updatedAt": hours_ago(1),
             "name": "release Linux", "headBranch": "master", "event": "push"},
        ]), encoding="utf-8")
        output = self.work / "output"
        output.unlink(missing_ok=True)
        result = self.shell(FAKE_GH + workflow_step("report-failure.yml", "report", step_id="collect"), {
            "FIXTURE_DIR": self.work.as_posix(), "GH_REPO": "example/fork", "EVENT": event,
            "GITHUB_OUTPUT": output.as_posix(), "TRIGGER_RUN": "4242", "TRIGGER_CONCLUSION": conclusion,
            "TRIGGER_EVENT": trigger, "TRIGGER_BRANCH": branch,
        })
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return output.read_text(encoding="utf-8").strip()

    def test_a_reportable_run_is_looked_at_directly(self) -> None:
        for conclusion in ("failure", "startup_failure", "timed_out", "cancelled"):
            with self.subTest(conclusion=conclusion):
                self.assertEqual(self.collect("workflow_run", conclusion), "runs=4242")

    def test_every_other_start_sweeps_for_unreported_failures(self) -> None:
        for start in (("schedule",), ("workflow_dispatch",), ("workflow_run", "success"), ("workflow_run", ""),
                      ("workflow_run", "failure", "push", "master")):
            with self.subTest(start=start):
                self.assertEqual(self.collect(*start), "runs=77")


if __name__ == "__main__":
    unittest.main(verbosity=2)
