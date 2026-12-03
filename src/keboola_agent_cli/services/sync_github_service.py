"""``sync pr-labels`` and ``sync digest-publish``: leadership visibility on GitHub (#1065, W21).

Both change only GitHub (labels, one issue), never Keboola, so they are
read-class like ``sync drift``. ``gh`` goes through
:class:`._drift_github.GitHub` (timeouts, no prompts, structured errors).
A missing or signed-out ``gh`` is not an error here: the result carries
``applied: false`` / ``published: false`` and a ``GH_UNAVAILABLE`` warning
(exit 0), so a workstation without ``gh`` still works; any other failed
``gh`` call is ``GIT_COMMAND_FAILED``.

The digest is ONE issue per sync directory, titled ``kbagent weekly
digest``, labelled ``kbagent-digest`` and pinned. It is found by that label
(only users with triage rights can set a label, so a stranger's issue that
copies the marker is never picked) plus the marker first line and the
directory in the meta line. Each run replaces the body; when the body held
an earlier ISO week, that week is kept first as a comment (once: the
comment carries an archive marker, so a re-run after a failed edit does
not post it twice). Two runs in one week replace the body only.
"""

from __future__ import annotations

import json
import re
import subprocess
import tempfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from ..config_store import ConfigStore
from ..errors import ErrorCode, KeboolaApiError
from ..sync.dir_lock import REFUSE, locks_tree
from ..sync.manifest import load_manifest
from ._drift_github import GitHub, Runner
from ._drift_model import DRIFT_BRANCH_PREFIX, DRIFT_LABEL
from ._gh_labels import (
    CHANGE_LABEL,
    DIGEST_LABEL,
    apply_labels,
    area_of,
    ensure_label,
    label_update,
    risk_label,
)
from ._sync_owners import generate_codeowners, local_tree_configs
from .base import BaseService, ClientFactory
from .sync_service import SyncService

DIGEST_MARKER = "<!-- kbagent-digest -->"
DIGEST_TITLE = "kbagent weekly digest"
_META = re.compile(r"^<!-- kbagent-digest-meta (?P<json>\{.*\}) -->$")
_ARCHIVE = "<!-- kbagent-digest-archive {directory} {week} -->"
# A GitHub issue body or comment holds at most 65536 characters.
BODY_CHAR_LIMIT = 60000
GH_ISSUE_LIMIT = 100


def _gh(gh: GitHub) -> Any:
    """``gh`` runner for :mod:`._gh_labels` (args without the leading ``gh``)."""
    return lambda args: gh.run(["gh", *args])


def _unavailable(exc: KeboolaApiError) -> dict[str, str]:
    return {"code": "GH_UNAVAILABLE", "message": f"{exc.message} Nothing was changed on GitHub."}


def iso_week(when: str) -> str:
    """``2026-W49`` for an ISO timestamp."""
    year, week, _ = datetime.fromisoformat(when).isocalendar()
    return f"{year}-W{week:02d}"


def truncate(text: str, limit: int = BODY_CHAR_LIMIT) -> str:
    """``text`` cut to ``limit`` characters, with a note when cut."""
    if len(text) <= limit:
        return text
    note = "\n\n_Truncated: the full digest is in the workflow artifact `kbagent-digest`._\n"
    return text[: limit - len(note)] + note


def no_mentions(text: str) -> str:
    """``text`` with every ``@`` followed by a zero-width space.

    Commit subjects and author names reach the digest from git: an ``@team``
    there must not notify that team every week.
    """
    return text.replace("@", "@\u200b")


def same_text(a: str, b: str) -> bool:
    """Equal up to line endings and trailing whitespace (GitHub normalises both)."""

    def norm(text: str) -> str:
        return "\n".join(line.rstrip() for line in text.replace("\r\n", "\n").split("\n")).rstrip()

    return norm(a) == norm(b)


def plan_data(loaded: Any) -> dict[str, Any]:
    """The plan in a parsed ``kbagent --json sync plan`` output (envelope or bare data)."""
    data = loaded.get("data", loaded) if isinstance(loaded, dict) else None
    if not isinstance(data, dict) or not isinstance(data.get("changes"), list):
        raise _invalid("--file has no plan `changes`: write it with `kbagent --json sync plan`.")
    return data


def digest_meta(body: str) -> dict[str, Any] | None:
    """The meta of a digest body (first line the marker); None for any other body."""
    lines = (body or "").replace("\r\n", "\n").split("\n")
    if not lines or lines[0].strip() != DIGEST_MARKER:
        return None
    match = _META.match(lines[1].strip()) if len(lines) > 1 else None
    if match is None:
        return {}
    try:
        meta = json.loads(match.group("json"))
    except ValueError:
        return {}
    return meta if isinstance(meta, dict) else {}


def digest_summary(data: dict[str, Any], week: str, directory: str) -> str:
    """One line for Slack: counts only (no names, nothing from a pull request)."""
    activity = data.get("activity") or {}
    drift = (data.get("drift") or {}).get("github") or {}
    failures = data.get("failures") or {}
    glass = data.get("break_glass") or {}
    where = "" if directory == "." else f" ({directory})"
    parts = [
        f"{activity.get('commits', 0)} commit(s)",
        f"{len(activity.get('merged_prs') or [])} merged PR(s)",
    ]
    if drift.get("checked"):
        parts.append(f"{drift.get('open', 0)} open Drift PR(s)")
    if failures.get("checked"):
        parts.append(f"{len(failures.get('jobs') or [])} failed job(s)")
    parts.append(f"{glass.get('count', 0)} break-glass write(s)")
    return f"{DIGEST_TITLE} {week}{where}: " + ", ".join(parts) + "."


@dataclass(frozen=True)
class DigestInput:
    """What ``digest-publish`` reads from the ``sync report`` JSON."""

    markdown: str
    week: str
    data: dict[str, Any]


def digest_input(loaded: Any) -> DigestInput:
    """The digest in a parsed ``kbagent --json sync report --format markdown`` output."""
    data = loaded.get("data", loaded) if isinstance(loaded, dict) else None
    if not isinstance(data, dict) or not isinstance(data.get("markdown"), str):
        raise _invalid(
            "--file has no `markdown`: write it with "
            "`kbagent --json sync report --project ALIAS --days 7 --format markdown > FILE`."
        )
    try:
        week = iso_week(str((data.get("window") or {}).get("to")))
    except (TypeError, ValueError) as exc:
        raise _invalid("--file has no readable window.to timestamp.") from exc
    return DigestInput(markdown=data["markdown"], week=week, data=data)


def _invalid(message: str) -> KeboolaApiError:
    return KeboolaApiError(
        message=message, status_code=0, error_code=ErrorCode.INVALID_ARGUMENT, retryable=False
    )


class SyncGithubService(BaseService):
    """Labels on kbagent pull requests and the weekly digest issue."""

    def __init__(
        self,
        config_store: ConfigStore,
        client_factory: ClientFactory | None = None,
        runner: Runner = subprocess.run,
    ) -> None:
        super().__init__(config_store, client_factory)
        self._runner = runner

    # ---- owners generate-codeowners ----------------------------------------

    @locks_tree(outside=REFUSE)
    def generate_codeowners(
        self, project_root: Path, *, dry_run: bool = False, check: bool = False
    ) -> dict[str, Any]:
        """Write the kbagent block of CODEOWNERS from ``OWNERS.yml`` (see :mod:`._sync_owners`)."""
        manifest = load_manifest(project_root)
        sync = SyncService(config_store=self._config_store, client_factory=self._client_factory)
        return generate_codeowners(
            project_root,
            manifest,
            local_tree_configs(sync, manifest, project_root),
            dry_run=dry_run,
            check=check,
        )

    # ---- pr-labels ---------------------------------------------------------

    def pr_labels(
        self, project_root: Path, pr: int, plan: dict[str, Any], *, dry_run: bool = False
    ) -> dict[str, Any]:
        """Set the kind, risk and area labels of pull request ``pr`` from ``plan``.

        No ``gh``, a signed-out one or a repository without a GitHub remote
        (``GH_UNAVAILABLE``) is a warning: nothing is changed, exit 0.
        """
        result: dict[str, Any] = {
            "pr": pr,
            "dry_run": dry_run,
            "applied": False,
            "labels": [],
            "added": [],
            "removed": [],
            "warnings": [],
        }
        try:
            self._pr_labels(GitHub(project_root, self._runner), project_root, plan, result)
        except KeboolaApiError as exc:
            if exc.error_code != ErrorCode.GH_UNAVAILABLE:
                raise
            result["applied"] = False
            result["warnings"].append(_unavailable(exc))
        return result

    def _pr_labels(
        self, gh: GitHub, project_root: Path, plan: dict[str, Any], result: dict[str, Any]
    ) -> None:
        pr, dry_run = result["pr"], result["dry_run"]
        gh.check_gh()
        view = json.loads(
            gh.run(["gh", "pr", "view", str(pr), "--json", "number,state,headRefName,labels"])
            or "{}"
        )
        current = [str(label.get("name")) for label in view.get("labels") or []]
        wanted: set[str] = set()
        is_drift = str(view.get("headRefName", "")).startswith(DRIFT_BRANCH_PREFIX)
        if not is_drift and DRIFT_LABEL not in current:
            wanted.add(CHANGE_LABEL)
        risk = risk_label(plan)
        if risk:
            wanted.add(risk)
        wanted |= self._areas(gh, project_root, plan, pr)
        update = label_update(current, wanted)
        result.update(
            state=view.get("state"),
            labels=sorted(wanted | (set(current) - set(update.remove))),
            added=update.add,
            removed=update.remove,
        )
        if view.get("state") not in (None, "OPEN"):
            result["warnings"].append(
                {
                    "code": "PR_NOT_OPEN",
                    "message": f"PR #{pr} is {view.get('state')}; not relabelled.",
                }
            )
            return
        if not dry_run:
            apply_labels(_gh(gh), pr, update)
            result["applied"] = True

    @staticmethod
    def _areas(gh: GitHub, root: Path, plan: dict[str, Any], pr: int) -> set[str]:
        """``area:*`` from the planned changes and from ALL the PR's changed files.

        ``gh pr view --json files`` stops at 100 files; the REST listing is
        paginated (``--paginate``, up to GitHub's 3000-file limit).
        """
        paths = [
            str(c.get("path", ""))
            for key in ("changes", "skipped_deletions", "refused_creates")
            for c in plan.get(key) or []
        ]
        tree = str(plan.get("branch_path") or "")
        if tree:
            files = gh.run(
                ["gh", "api", "--paginate", f"repos/{{owner}}/{{repo}}/pulls/{pr}/files",
                 "--jq", ".[].filename"]
            ).splitlines()  # fmt: skip
            repo = gh.toplevel().resolve()
            resolved = root.resolve()
            directory = resolved.relative_to(repo).as_posix() if resolved != repo else ""
            prefix = f"{directory}/{tree}/" if directory else f"{tree}/"
            paths += [f[len(prefix) :] for f in files if f.startswith(prefix)]
        return {f"area:{a}" for a in (area_of(p) for p in paths) if a}

    # ---- digest-publish ----------------------------------------------------

    def digest_publish(
        self,
        project_root: Path,
        report: Any,
        *,
        dry_run: bool = False,
        allow_public: bool = False,
    ) -> dict[str, Any]:
        """Create or update the pinned weekly digest issue from a parsed ``sync report`` JSON.

        The digest names commit authors, merged PRs, configuration paths,
        break-glass writes and failed jobs. A PUBLIC repository is refused
        (``CONFIG_ERROR``, nothing posted) unless ``allow_public``.
        """
        digest = digest_input(report)
        result: dict[str, Any] = {
            "week": digest.week,
            "dry_run": dry_run,
            "published": False,
            "status": None,
            "issue": None,
            "archived_week": None,
            "pinned": False,
            "allow_public": allow_public,
            "summary": digest_summary(digest.data, digest.week, "."),
            "warnings": [],
        }
        try:
            self._digest_publish(GitHub(project_root, self._runner), project_root, digest, result)
        except KeboolaApiError as exc:
            if exc.error_code != ErrorCode.GH_UNAVAILABLE:
                raise
            result["warnings"].append(_unavailable(exc))
        return result

    def _digest_publish(
        self, gh: GitHub, project_root: Path, digest: DigestInput, result: dict[str, Any]
    ) -> None:
        dry_run = result["dry_run"]
        gh.check_gh()
        repo = gh.toplevel().resolve()
        self._refuse_public(gh, result["allow_public"])
        resolved = project_root.resolve()
        directory = resolved.relative_to(repo).as_posix() if resolved != repo else "."
        title = DIGEST_TITLE if directory == "." else f"{DIGEST_TITLE}: {directory}"
        meta = json.dumps({"week": digest.week, "directory": directory}, sort_keys=True)
        body = truncate(
            f"{DIGEST_MARKER}\n<!-- kbagent-digest-meta {meta} -->\n\n"
            f"{no_mentions(digest.markdown)}"
        )
        result.update(title=title, summary=digest_summary(digest.data, digest.week, directory))
        existing = self._find_issue(gh, directory, result["warnings"])
        if dry_run:
            result["status"] = "would_update" if existing else "would_create"
            result["issue"] = _issue_ref(existing)
            return
        with tempfile.TemporaryDirectory(prefix="kbagent-digest-") as tmp:
            body_file = Path(tmp) / "body.md"
            body_file.write_text(body, encoding="utf-8")
            if existing is None:
                ensure_label(_gh(gh), DIGEST_LABEL)
                url = gh.run(
                    ["gh", "issue", "create", "--title", title, "--body-file", str(body_file),
                     "--label", DIGEST_LABEL]
                ).strip().splitlines()[-1]  # fmt: skip
                number = int(url.rstrip("/").rsplit("/", 1)[-1])
                result.update(status="created", issue={"number": number, "url": url})
            else:
                number = int(existing["number"])
                result["issue"] = _issue_ref(existing)
                result["archived_week"] = self._archive(
                    gh, existing, directory, digest.week, Path(tmp)
                )
                if existing.get("state") != "OPEN":
                    gh.run(["gh", "issue", "reopen", str(number)])
                if same_text(str(existing.get("body") or ""), body) and (
                    existing.get("title") == title
                ):
                    result["status"] = "unchanged"
                else:
                    gh.run(
                        ["gh", "issue", "edit", str(number), "--title", title,
                         "--body-file", str(body_file)]
                    )  # fmt: skip
                    result["status"] = "updated"
        result["published"] = True
        result["pinned"] = self._pin(gh, number, result["warnings"])

    @staticmethod
    def _refuse_public(gh: GitHub, allow_public: bool) -> None:
        """``CONFIG_ERROR`` for a public repository unless ``allow_public``."""
        out = gh.run(["gh", "repo", "view", "--json", "visibility"])
        visibility = str((json.loads(out or "{}") or {}).get("visibility", "")).upper()
        if visibility == "PUBLIC" and not allow_public:
            raise KeboolaApiError(
                message="The repository is PUBLIC: the digest would show everyone commit "
                "authors, merged PRs, configuration paths, break-glass writes and failed jobs. "
                "Nothing was posted. Run it in a private repository, or pass --allow-public.",
                status_code=0,
                error_code=ErrorCode.CONFIG_ERROR,
                retryable=False,
                details={"visibility": visibility},
            )

    def _find_issue(
        self, gh: GitHub, directory: str, warnings: list[dict[str, str]]
    ) -> dict[str, Any] | None:
        out = gh.run(
            ["gh", "issue", "list", "--label", DIGEST_LABEL, "--state", "all",
             "--limit", str(GH_ISSUE_LIMIT), "--json", "number,title,body,state,url"]
        )  # fmt: skip
        found = []
        for issue in json.loads(out or "[]"):
            meta = digest_meta(str(issue.get("body") or ""))
            if meta is None or meta.get("directory", ".") != directory:
                continue
            found.append(issue)
        if not found:
            return None
        # The oldest open one; else the oldest closed one (reopened).
        found.sort(key=lambda i: (i.get("state") != "OPEN", int(i.get("number", 0))))
        if len(found) > 1:
            others = ", ".join(f"#{i['number']}" for i in found[1:])
            warnings.append(
                {
                    "code": "DIGEST_DUPLICATE_ISSUES",
                    "message": f"Several digest issues for '{directory}': using "
                    f"#{found[0]['number']}; close {others}.",
                }
            )
        return found[0]

    def _archive(
        self, gh: GitHub, issue: dict[str, Any], directory: str, week: str, tmp: Path
    ) -> str | None:
        """Keep the body's earlier week as a comment, once; the week archived, or None."""
        body = str(issue.get("body") or "")
        old_week = (digest_meta(body) or {}).get("week")
        if not old_week or old_week == week:
            return None
        marker = _ARCHIVE.format(directory=directory, week=old_week)
        view = json.loads(
            gh.run(["gh", "issue", "view", str(issue["number"]), "--json", "comments"]) or "{}"
        )
        trusted = publisher_logins(gh)
        for comment in view.get("comments") or []:
            # Anyone can comment: a marker posted by someone else must not stop
            # the archive (it would silently drop a week of the history).
            author = str((comment.get("author") or {}).get("login") or "")
            if author in trusted and str(comment.get("body") or "").lstrip().startswith(marker):
                return None
        lines = body.replace("\r\n", "\n").split("\n")
        content = "\n".join(line for line in lines[2:]).strip()
        comment_file = tmp / "archive.md"
        comment_file.write_text(
            truncate(f"{marker}\nDigest of {old_week}:\n\n{content}\n"), encoding="utf-8"
        )
        gh.run(["gh", "issue", "comment", str(issue["number"]), "--body-file", str(comment_file)])
        return str(old_week)

    @staticmethod
    def _pin(gh: GitHub, number: int, warnings: list[dict[str, str]]) -> bool:
        try:
            gh.run(["gh", "issue", "pin", str(number)])
        except KeboolaApiError as exc:
            text = f"{exc.message} {(exc.details or {}).get('stderr', '')}".lower()
            if "already pinned" in text:
                return True
            warnings.append(
                {
                    "code": "DIGEST_NOT_PINNED",
                    "message": f"Issue #{number} was updated but not pinned ({exc.message}). "
                    "A repository pins at most 3 issues; pin it by hand.",
                }
            )
            return False
        return True


# How the Actions bot appears: GraphQL (`gh issue view`) drops the `[bot]` suffix.
BOT_LOGINS = frozenset({"github-actions[bot]", "github-actions"})


def publisher_logins(gh: GitHub) -> frozenset[str]:
    """Logins whose archive markers count: the Actions bot and the token's own user.

    ``GITHUB_TOKEN`` cannot read ``/user`` (403): then only the bot counts.
    """
    try:
        login = gh.run(["gh", "api", "user", "--jq", ".login"]).strip()
    except KeboolaApiError:
        return BOT_LOGINS
    return BOT_LOGINS | {login} if login else BOT_LOGINS


def _issue_ref(issue: dict[str, Any] | None) -> dict[str, Any] | None:
    if issue is None:
        return None
    return {"number": int(issue["number"]), "url": issue.get("url"), "state": issue.get("state")}
