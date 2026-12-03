"""``sync pr-labels`` and ``sync digest-publish`` against a fake ``gh`` (#1065, W21).

``git`` runs for real in a temporary repository; every ``gh`` call goes to
:class:`FakeGh`, which keeps the GitHub state (labels, issues, comments) so
the tests can check what a run left behind, also across two runs.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from keboola_agent_cli.cli import app
from keboola_agent_cli.config_store import ConfigStore
from keboola_agent_cli.errors import ErrorCode, KeboolaApiError
from keboola_agent_cli.services._gh_labels import label_update, risk_label
from keboola_agent_cli.services.sync_github_service import (
    DIGEST_MARKER,
    SyncGithubService,
    digest_input,
    digest_meta,
    plan_data,
    same_text,
    truncate,
)

runner = CliRunner()


class FakeGh:
    """A tiny in-memory GitHub answering the ``gh`` commands the service runs."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.labels: set[str] = set()
        self.pr: dict[str, Any] = {
            "number": 5,
            "state": "OPEN",
            "headRefName": "rename-flow",
            "labels": [],
            "files": [],
        }
        self.issues: list[dict[str, Any]] = []
        self.pinned: set[int] = set()
        self.fail: dict[tuple[str, ...], str] = {}
        self.authenticated = True
        self.race_label = False
        self.visibility = "PRIVATE"

    def __call__(self, args: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        if args[0] != "gh":
            return subprocess.run(args, **kwargs)  # noqa: PLW1510 -- check comes in kwargs
        self.calls.append(args)
        for prefix, stderr in self.fail.items():
            if tuple(args[1 : 1 + len(prefix)]) == prefix:
                return subprocess.CompletedProcess(args, 1, stdout="", stderr=stderr)
        return self._answer(args[1:])

    def _ok(self, args: list[str], out: Any = "") -> subprocess.CompletedProcess:
        text = out if isinstance(out, str) else json.dumps(out)
        return subprocess.CompletedProcess(["gh", *args], 0, stdout=text, stderr="")

    def _issue(self, number: int) -> dict[str, Any]:
        return next(i for i in self.issues if i["number"] == number)

    def _answer(self, args: list[str]) -> subprocess.CompletedProcess:
        if args[:2] == ["auth", "status"]:
            if self.authenticated:
                return self._ok(args)
            return subprocess.CompletedProcess(args, 1, stdout="", stderr="run gh auth login")
        if args[:2] == ["pr", "view"]:
            return self._ok(args, {k: v for k, v in self.pr.items() if k != "files"})
        if args[:2] == ["api", "--paginate"] and args[2].endswith(
            f"/pulls/{self.pr['number']}/files"
        ):
            return self._ok(args, "".join(f"{f['path']}\n" for f in self.pr["files"]))
        if args[:2] == ["api", "user"]:
            # GITHUB_TOKEN cannot read /user.
            return subprocess.CompletedProcess(args, 1, stdout="", stderr="HTTP 403")
        if args[:2] == ["repo", "view"]:
            return self._ok(args, {"visibility": self.visibility})
        if args[:2] == ["label", "create"]:
            if args[2] in self.labels or self.race_label:
                stderr = f'label with name "{args[2]}" already exists; use `--force`'
                return subprocess.CompletedProcess(args, 1, stdout="", stderr=stderr)
            self.labels.add(args[2])
            return self._ok(args)
        if args[:2] == ["pr", "edit"]:
            names = {lab["name"] for lab in self.pr["labels"]}
            if "--add-label" in args:
                names |= set(args[args.index("--add-label") + 1].split(","))
            if "--remove-label" in args:
                names -= set(args[args.index("--remove-label") + 1].split(","))
            self.pr["labels"] = [{"name": n} for n in sorted(names)]
            return self._ok(args)
        if args[:2] == ["issue", "list"]:
            labelled = [i for i in self.issues if "kbagent-digest" in i["labels"]]
            return self._ok(
                args,
                [{k: i[k] for k in ("number", "title", "body", "state", "url")} for i in labelled],
            )
        if args[:2] == ["issue", "create"]:
            number = 100 + len(self.issues)
            body = Path(args[args.index("--body-file") + 1]).read_text(encoding="utf-8")
            self.issues.append(
                {
                    "number": number,
                    "title": args[args.index("--title") + 1],
                    "body": body,
                    "state": "OPEN",
                    "url": f"https://github.com/acme/data/issues/{number}",
                    "labels": [args[args.index("--label") + 1]],
                    "comments": [],
                }
            )
            return self._ok(args, f"https://github.com/acme/data/issues/{number}\n")
        if args[:2] == ["issue", "edit"]:
            issue = self._issue(int(args[2]))
            issue["body"] = Path(args[args.index("--body-file") + 1]).read_text(encoding="utf-8")
            issue["title"] = args[args.index("--title") + 1]
            return self._ok(args)
        if args[:2] == ["issue", "view"]:
            return self._ok(args, {"comments": self._issue(int(args[2]))["comments"]})
        if args[:2] == ["issue", "comment"]:
            body = Path(args[args.index("--body-file") + 1]).read_text(encoding="utf-8")
            self._issue(int(args[2]))["comments"].append(
                {"body": body, "author": {"login": "github-actions"}}
            )
            return self._ok(args)
        if args[:2] == ["issue", "reopen"]:
            self._issue(int(args[2]))["state"] = "OPEN"
            return self._ok(args)
        if args[:2] == ["issue", "pin"]:
            self.pinned.add(int(args[2]))
            return self._ok(args)
        raise AssertionError(f"unexpected gh call: {args}")

    def count(self, *prefix: str) -> int:
        return sum(1 for c in self.calls if c[1 : 1 + len(prefix)] == list(prefix))


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / "kbc" / ".keboola").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    return root


@pytest.fixture
def gh() -> FakeGh:
    return FakeGh()


def _service(tmp_path: Path, gh: FakeGh) -> SyncGithubService:
    return SyncGithubService(ConfigStore(config_dir=tmp_path / "cfg"), runner=gh)


def _plan(*changes: dict[str, Any], skipped: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return {"branch_path": "main", "changes": list(changes), "skipped_deletions": skipped or []}


def _report_file(
    tmp_path: Path, to: str = "2026-12-07T06:00:00+00:00", text: str = "# Sync report\n"
) -> dict[str, Any]:
    """The parsed `kbagent --json sync report --format markdown` envelope."""
    data = {
        "markdown": text,
        "window": {"days": 7, "from": "2026-11-30T06:00:00+00:00", "to": to},
        "activity": {"commits": 4, "merged_prs": [{"number": 1}]},
        "drift": {"github": {"checked": True, "open": 2}},
        "failures": {"checked": True, "jobs": [{}]},
        "break_glass": {"count": 0},
    }
    return {"status": "ok", "data": data}


def _report_path(tmp_path: Path) -> Path:
    path = tmp_path / "report.json"
    path.write_text(json.dumps(_report_file(tmp_path)), encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# Labels
# ---------------------------------------------------------------------------


class TestLabelRules:
    def test_risk_from_the_plan(self) -> None:
        assert risk_label(_plan()) is None
        assert risk_label(_plan({"risk": "write"})) == "risk:write"
        assert risk_label(_plan({"risk": "destructive"})) == "risk:destructive"
        # A delete a plain push holds back is still what the PR asks for.
        assert risk_label(_plan({"risk": "write"}, skipped=[{"path": "x"}])) == "risk:destructive"

    def test_update_removes_only_kbagent_namespaces(self) -> None:
        update = label_update(
            ["risk:destructive", "area:writer", "bug", "kbagent-change"],
            {"risk:write", "area:extractor", "kbagent-change"},
        )
        assert update.add == ["area:extractor", "risk:write"]
        assert update.remove == ["area:writer", "risk:destructive"]


class TestPrLabels:
    def test_pr_files_are_read_paginated(self, tmp_path: Path, repo: Path, gh: FakeGh) -> None:
        # 150 files: `gh pr view --json files` would stop at 100.
        gh.pr["files"] = [{"path": f"docs/{n}.md"} for n in range(149)]
        gh.pr["files"].append({"path": "kbc/main/writer/keboola.wr-db/out/_config.yml"})
        result = _service(tmp_path, gh).pr_labels(repo / "kbc", 5, _plan())
        assert "area:writer" in result["added"]
        api = next(c for c in gh.calls if c[1] == "api")
        assert api[2] == "--paginate"
        assert all("files" not in c for c in gh.calls if c[1:3] == ["pr", "view"])

    def test_labels_from_plan_and_pr_files(self, tmp_path: Path, repo: Path, gh: FakeGh) -> None:
        gh.pr["files"] = [
            {"path": "kbc/main/writer/keboola.wr-db/out/_config.yml"},
            {"path": "README.md"},
            {"path": "kbc/.keboola/manifest.json"},
        ]
        plan = _plan({"path": "extractor/keboola.ex-db/orders", "risk": "write"})
        result = _service(tmp_path, gh).pr_labels(repo / "kbc", 5, plan)
        assert result["applied"] is True
        assert result["added"] == ["area:extractor", "area:writer", "kbagent-change", "risk:write"]
        assert {lab["name"] for lab in gh.pr["labels"]} == set(result["added"])
        assert gh.labels == set(result["added"])

    def test_relabel_removes_a_stale_risk_and_area(
        self, tmp_path: Path, repo: Path, gh: FakeGh
    ) -> None:
        gh.pr["labels"] = [{"name": "risk:destructive"}, {"name": "area:writer"}, {"name": "bug"}]
        gh.labels = {"risk:destructive", "area:writer", "bug"}
        plan = _plan({"path": "extractor/keboola.ex-db/orders", "risk": "write"})
        result = _service(tmp_path, gh).pr_labels(repo / "kbc", 5, plan)
        assert result["removed"] == ["area:writer", "risk:destructive"]
        assert {lab["name"] for lab in gh.pr["labels"]} == {
            "bug",
            "kbagent-change",
            "risk:write",
            "area:extractor",
        }

    def test_drift_pr_never_gets_kbagent_change(
        self, tmp_path: Path, repo: Path, gh: FakeGh
    ) -> None:
        gh.pr["headRefName"] = "kbagent-drift/2026-12-01-1"
        gh.pr["labels"] = [{"name": "kbagent-drift"}]
        result = _service(tmp_path, gh).pr_labels(repo / "kbc", 5, _plan())
        assert "kbagent-change" not in result["labels"]
        assert result["added"] == []
        assert gh.count("pr", "edit") == 0  # nothing to change: no call

    def test_label_created_by_a_concurrent_run(
        self, tmp_path: Path, repo: Path, gh: FakeGh
    ) -> None:
        gh.race_label = True  # every create answers "already exists"
        plan = _plan({"path": "extractor/x/y", "risk": "write"})
        result = _service(tmp_path, gh).pr_labels(repo / "kbc", 5, plan)
        assert result["applied"] is True
        assert gh.count("pr", "edit") == 1

    def test_other_label_failure_is_an_error(self, tmp_path: Path, repo: Path, gh: FakeGh) -> None:
        gh.fail[("label", "create")] = "HTTP 403: Resource not accessible by integration"
        with pytest.raises(KeboolaApiError) as exc:
            _service(tmp_path, gh).pr_labels(repo / "kbc", 5, _plan({"risk": "write"}))
        assert exc.value.error_code == ErrorCode.GIT_COMMAND_FAILED
        assert gh.count("pr", "edit") == 0

    def test_closed_pr_is_not_relabelled(self, tmp_path: Path, repo: Path, gh: FakeGh) -> None:
        gh.pr["state"] = "MERGED"
        result = _service(tmp_path, gh).pr_labels(repo / "kbc", 5, _plan({"risk": "write"}))
        assert [w["code"] for w in result["warnings"]] == ["PR_NOT_OPEN"]
        assert gh.count("pr", "edit") == 0

    def test_dry_run_changes_nothing(self, tmp_path: Path, repo: Path, gh: FakeGh) -> None:
        result = _service(tmp_path, gh).pr_labels(
            repo / "kbc", 5, _plan({"risk": "write"}), dry_run=True
        )
        assert result["added"] == ["kbagent-change", "risk:write"]
        assert gh.count("label", "create") == 0 and gh.count("pr", "edit") == 0

    def test_signed_out_gh_is_a_warning(self, tmp_path: Path, repo: Path, gh: FakeGh) -> None:
        gh.authenticated = False
        result = _service(tmp_path, gh).pr_labels(repo / "kbc", 5, _plan({"risk": "write"}))
        assert result["applied"] is False
        assert [w["code"] for w in result["warnings"]] == ["GH_UNAVAILABLE"]

    def test_no_github_remote_is_a_warning(self, tmp_path: Path, repo: Path, gh: FakeGh) -> None:
        gh.fail[("pr", "view")] = "none of the git remotes point to a known GitHub host"
        result = _service(tmp_path, gh).pr_labels(repo / "kbc", 5, _plan({"risk": "write"}))
        assert [w["code"] for w in result["warnings"]] == ["GH_UNAVAILABLE"]

    def test_gh_not_installed_is_a_warning(self, tmp_path: Path, repo: Path) -> None:
        def no_gh(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
            if args[0] == "gh":
                raise FileNotFoundError("gh")
            return subprocess.run(args, **kwargs)  # noqa: PLW1510

        service = SyncGithubService(ConfigStore(config_dir=tmp_path / "cfg"), runner=no_gh)
        result = service.pr_labels(repo / "kbc", 5, _plan())
        assert result["warnings"][0]["code"] == "GH_UNAVAILABLE"


# ---------------------------------------------------------------------------
# Digest
# ---------------------------------------------------------------------------


class TestDigestInput:
    def test_reads_the_envelope_and_the_week(self, tmp_path: Path) -> None:
        digest = digest_input(_report_file(tmp_path))
        assert digest.week == "2026-W50"
        assert digest.markdown == "# Sync report\n"

    def test_no_markdown_is_invalid_argument(self) -> None:
        with pytest.raises(KeboolaApiError) as exc:
            digest_input({"data": {"window": {"to": "2026-12-07T00:00:00"}}})
        assert exc.value.error_code == ErrorCode.INVALID_ARGUMENT
        assert "--format markdown" in exc.value.message

    def test_not_a_mapping(self) -> None:
        with pytest.raises(KeboolaApiError):
            digest_input(["Error: something"])

    def test_plan_data(self) -> None:
        assert plan_data({"data": {"changes": [], "branch_path": "main"}})["branch_path"] == "main"
        with pytest.raises(KeboolaApiError) as exc:
            plan_data({"error": {"code": "CONFIG_ERROR"}})
        assert exc.value.error_code == ErrorCode.INVALID_ARGUMENT

    def test_same_text_ignores_line_endings_and_trailing_space(self) -> None:
        assert same_text("a  \r\nb\n\n", "a\nb")
        assert not same_text("a\nb", "a\nc")

    def test_truncate_and_meta(self) -> None:
        assert len(truncate("x" * 70000)) <= 60000
        assert truncate("short") == "short"
        assert digest_meta("other body") is None
        assert digest_meta(f"{DIGEST_MARKER}\nno meta") == {}


class TestDigestPublish:
    def test_creates_labels_and_pins_the_issue(
        self, tmp_path: Path, repo: Path, gh: FakeGh
    ) -> None:
        result = _service(tmp_path, gh).digest_publish(repo / "kbc", _report_file(tmp_path))
        assert result["status"] == "created"
        assert result["published"] is True and result["pinned"] is True
        issue = gh.issues[0]
        assert issue["title"] == "kbagent weekly digest: kbc"
        assert issue["body"].splitlines()[0] == DIGEST_MARKER
        assert digest_meta(issue["body"]) == {"directory": "kbc", "week": "2026-W50"}
        assert "kbagent-digest" in gh.labels
        assert gh.pinned == {100}
        assert result["summary"] == (
            "kbagent weekly digest 2026-W50 (kbc): 4 commit(s), 1 merged PR(s), "
            "2 open Drift PR(s), 1 failed job(s), 0 break-glass write(s)."
        )

    def test_two_digests_in_one_week_replace_the_body_only(
        self, tmp_path: Path, repo: Path, gh: FakeGh
    ) -> None:
        service = _service(tmp_path, gh)
        service.digest_publish(repo / "kbc", _report_file(tmp_path, text="first\n"))
        second = _report_file(tmp_path, to="2026-12-08T09:00:00+00:00", text="second\n")
        result = service.digest_publish(repo / "kbc", second)
        assert result["status"] == "updated"
        assert result["archived_week"] is None
        assert len(gh.issues) == 1
        assert gh.issues[0]["comments"] == []
        assert gh.issues[0]["body"].endswith("second\n")

    def test_public_repository_is_refused_unless_allowed(
        self, tmp_path: Path, repo: Path, gh: FakeGh
    ) -> None:
        gh.visibility = "PUBLIC"
        service = _service(tmp_path, gh)
        with pytest.raises(KeboolaApiError) as exc:
            service.digest_publish(repo / "kbc", _report_file(tmp_path))
        assert exc.value.error_code == ErrorCode.CONFIG_ERROR
        assert "--allow-public" in exc.value.message
        assert gh.issues == [] and gh.labels == set()
        result = service.digest_publish(repo / "kbc", _report_file(tmp_path), allow_public=True)
        assert result["status"] == "created"

    def test_github_normalised_body_is_unchanged(
        self, tmp_path: Path, repo: Path, gh: FakeGh
    ) -> None:
        service = _service(tmp_path, gh)
        report = _report_file(tmp_path)
        service.digest_publish(repo / "kbc", report)
        # GitHub hands the body back with CRLF and without the last newline.
        gh.issues[0]["body"] = gh.issues[0]["body"].rstrip("\n").replace("\n", "\r\n")
        assert service.digest_publish(repo / "kbc", report)["status"] == "unchanged"

    def test_same_report_again_is_unchanged(self, tmp_path: Path, repo: Path, gh: FakeGh) -> None:
        service = _service(tmp_path, gh)
        report = _report_file(tmp_path)
        service.digest_publish(repo / "kbc", report)
        result = service.digest_publish(repo / "kbc", report)
        assert result["status"] == "unchanged"
        assert gh.count("issue", "edit") == 0

    def test_new_week_keeps_the_previous_one_as_a_comment_once(
        self, tmp_path: Path, repo: Path, gh: FakeGh
    ) -> None:
        service = _service(tmp_path, gh)
        service.digest_publish(repo / "kbc", _report_file(tmp_path, text="week 50\n"))
        next_week = _report_file(tmp_path, to="2026-12-14T06:00:00+00:00", text="week 51\n")
        # The edit fails after the archive comment was posted (a partial run) ...
        gh.fail[("issue", "edit")] = "HTTP 502"
        with pytest.raises(KeboolaApiError):
            service.digest_publish(repo / "kbc", next_week)
        del gh.fail[("issue", "edit")]
        # ... and the retry does not post the archive a second time.
        result = service.digest_publish(repo / "kbc", next_week)
        assert result["status"] == "updated"
        comments = gh.issues[0]["comments"]
        assert len(comments) == 1
        assert comments[0]["body"].startswith("<!-- kbagent-digest-archive kbc 2026-W50 -->")
        assert "week 50" in comments[0]["body"]
        assert DIGEST_MARKER not in comments[0]["body"]
        assert gh.issues[0]["body"].endswith("week 51\n")

    def test_existing_closed_issue_is_reopened_not_duplicated(
        self, tmp_path: Path, repo: Path, gh: FakeGh
    ) -> None:
        service = _service(tmp_path, gh)
        service.digest_publish(repo / "kbc", _report_file(tmp_path))
        gh.issues[0]["state"] = "CLOSED"
        result = service.digest_publish(
            repo / "kbc", _report_file(tmp_path, to="2026-12-14T06:00:00+00:00")
        )
        assert result["issue"]["number"] == 100
        assert gh.issues[0]["state"] == "OPEN"
        assert len(gh.issues) == 1

    def test_issue_of_another_directory_or_without_label_is_ignored(
        self, tmp_path: Path, repo: Path, gh: FakeGh
    ) -> None:
        meta = json.dumps({"directory": "other", "week": "2026-W50"})
        gh.issues.append(
            {"number": 1, "title": "x", "state": "OPEN", "url": "u1", "comments": [],
             "labels": ["kbagent-digest"],
             "body": f"{DIGEST_MARKER}\n<!-- kbagent-digest-meta {meta} -->\n"}
        )  # fmt: skip
        # A stranger copied the marker but cannot set the label.
        gh.issues.append(
            {"number": 2, "title": "x", "state": "OPEN", "url": "u2", "comments": [],
             "labels": [], "body": f"{DIGEST_MARKER}\n"}
        )  # fmt: skip
        result = _service(tmp_path, gh).digest_publish(repo / "kbc", _report_file(tmp_path))
        assert result["status"] == "created"
        assert result["issue"]["number"] == 102

    def test_duplicates_use_the_oldest_open_and_warn(
        self, tmp_path: Path, repo: Path, gh: FakeGh
    ) -> None:
        meta = json.dumps({"directory": "kbc", "week": "2026-W50"})
        body = f"{DIGEST_MARKER}\n<!-- kbagent-digest-meta {meta} -->\n"
        for number, state in ((7, "CLOSED"), (9, "OPEN"), (8, "OPEN")):
            gh.issues.append(
                {"number": number, "title": "t", "state": state, "url": f"u{number}",
                 "labels": ["kbagent-digest"], "body": body, "comments": []}
            )  # fmt: skip
        result = _service(tmp_path, gh).digest_publish(repo / "kbc", _report_file(tmp_path))
        assert result["issue"]["number"] == 8
        assert [w["code"] for w in result["warnings"]] == ["DIGEST_DUPLICATE_ISSUES"]

    def test_pin_refused_is_a_warning(self, tmp_path: Path, repo: Path, gh: FakeGh) -> None:
        gh.fail[("issue", "pin")] = "GraphQL: Maximum 3 pinned issues"
        result = _service(tmp_path, gh).digest_publish(repo / "kbc", _report_file(tmp_path))
        assert result["published"] is True and result["pinned"] is False
        assert [w["code"] for w in result["warnings"]] == ["DIGEST_NOT_PINNED"]

    def test_already_pinned_is_fine(self, tmp_path: Path, repo: Path, gh: FakeGh) -> None:
        gh.fail[("issue", "pin")] = "Issue #100 is already pinned"
        result = _service(tmp_path, gh).digest_publish(repo / "kbc", _report_file(tmp_path))
        assert result["pinned"] is True and result["warnings"] == []

    def test_mentions_in_the_report_do_not_notify(
        self, tmp_path: Path, repo: Path, gh: FakeGh
    ) -> None:
        report = _report_file(tmp_path, text="- Merged by @acme/everyone\n")
        _service(tmp_path, gh).digest_publish(repo / "kbc", report)
        assert "@acme" not in gh.issues[0]["body"]
        assert "@\u200bacme/everyone" in gh.issues[0]["body"]

    def test_dry_run_creates_nothing(self, tmp_path: Path, repo: Path, gh: FakeGh) -> None:
        result = _service(tmp_path, gh).digest_publish(
            repo / "kbc", _report_file(tmp_path), dry_run=True
        )
        assert result["status"] == "would_create"
        assert gh.issues == [] and gh.labels == set()

    def test_signed_out_gh_is_a_warning(self, tmp_path: Path, repo: Path, gh: FakeGh) -> None:
        gh.authenticated = False
        result = _service(tmp_path, gh).digest_publish(repo / "kbc", _report_file(tmp_path))
        assert result["published"] is False
        assert [w["code"] for w in result["warnings"]] == ["GH_UNAVAILABLE"]
        assert result["summary"].startswith("kbagent weekly digest 2026-W50")


class TestCli:
    def test_digest_publish_without_gh_exits_0_with_a_warning(
        self, tmp_path: Path, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("PATH", str(tmp_path / "empty-bin"))
        result = runner.invoke(
            app,
            ["--config-dir", str(tmp_path / "cfg"), "--json", "sync", "digest-publish",
             "--file", str(_report_path(tmp_path)), "--directory", str(repo / "kbc")],
        )  # fmt: skip
        assert result.exit_code == 0, result.output
        envelope = json.loads(result.output)
        assert envelope["data"]["published"] is False
        assert "GH_UNAVAILABLE" in {w["code"] for w in envelope.get("warnings", [])}

    def test_digest_publish_bad_report_exits_2(self, tmp_path: Path, repo: Path) -> None:
        bad = tmp_path / "bad.json"
        bad.write_text("{}", encoding="utf-8")
        result = runner.invoke(
            app,
            ["--config-dir", str(tmp_path / "cfg"), "--json", "sync", "digest-publish",
             "--file", str(bad), "--directory", str(repo / "kbc")],
        )  # fmt: skip
        assert result.exit_code == 2, result.output
        assert json.loads(result.output)["error"]["code"] == "INVALID_ARGUMENT"


class TestPrLabelsCli:
    def test_plan_file_needs_no_project(self, tmp_path: Path, repo: Path) -> None:
        plan = tmp_path / "plan.json"
        plan.write_text(
            json.dumps({"data": {"changes": [{"risk": "write"}], "branch_path": "main"}})
        )
        (repo / "kbc" / ".keboola" / "manifest.json").write_text("{}", encoding="utf-8")
        result = runner.invoke(
            app,
            ["--config-dir", str(tmp_path / "cfg"), "--json", "sync", "pr-labels", "--pr", "3",
             "--file", str(plan), "--directory", str(repo / "kbc"), "--dry-run"],
            env={"PATH": str(tmp_path / "empty-bin"), "KBAGENT_PROJECT": None},
        )  # fmt: skip
        assert result.exit_code == 0, result.output
        envelope = json.loads(result.output)
        assert envelope["data"]["applied"] is False
        assert "GH_UNAVAILABLE" in {w["code"] for w in envelope.get("warnings", [])}


class TestReview:
    """Review follow-ups (#1077): stdin input, untrusted archive markers."""

    def test_digest_report_from_stdin(
        self, tmp_path: Path, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("PATH", str(tmp_path / "empty-bin"))
        result = runner.invoke(
            app,
            ["--config-dir", str(tmp_path / "cfg"), "--json", "sync", "digest-publish",
             "--file", "-", "--directory", str(repo / "kbc")],
            input=json.dumps(_report_file(tmp_path)),
        )  # fmt: skip
        assert result.exit_code == 0, result.output
        assert json.loads(result.output)["data"]["week"] == "2026-W50"

    def test_unreadable_report_file_exits_2(self, tmp_path: Path, repo: Path) -> None:
        result = runner.invoke(
            app,
            ["--config-dir", str(tmp_path / "cfg"), "--json", "sync", "digest-publish",
             "--file", str(tmp_path / "missing.json"), "--directory", str(repo / "kbc")],
        )  # fmt: skip
        assert result.exit_code == 2, result.output

    def test_archive_marker_from_another_user_is_ignored(
        self, tmp_path: Path, repo: Path, gh: FakeGh
    ) -> None:
        service = _service(tmp_path, gh)
        service.digest_publish(repo / "kbc", _report_file(tmp_path, text="week 50\n"))
        # Someone else posts the archive marker to suppress the archive of week 50.
        gh.issues[0]["comments"].append(
            {
                "body": "<!-- kbagent-digest-archive kbc 2026-W50 -->\nfake",
                "author": {"login": "mallory"},
            }
        )
        next_week = _report_file(tmp_path, to="2026-12-14T06:00:00+00:00", text="week 51\n")
        result = service.digest_publish(repo / "kbc", next_week)
        assert result["archived_week"] == "2026-W50"
        bot = [c for c in gh.issues[0]["comments"] if c["author"]["login"] == "github-actions"]
        assert len(bot) == 1 and "week 50" in bot[0]["body"]
