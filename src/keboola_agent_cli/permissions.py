"""Firewall-style permission engine for CLI commands.

Provides an operation registry mapping every CLI command to a risk level, and
a PermissionEngine that evaluates allow/deny policies with pattern matching
(exact, glob, category).
"""

import fnmatch

from .errors import PermissionDeniedError
from .models import PermissionPolicy

# Risk categories for all CLI operations.
# read = no side effects, write = creates/modifies, destructive = deletes, admin = org-level
OPERATION_REGISTRY: dict[str, str] = {
    # Programmatic auth (browser login). login/logout mutate local credential
    # state in auth.json but never touch the project registry, so they sit below
    # the admin class `project add` uses for a pasted static token; status is a
    # read-only local + introspect check. `auth logout --remove-projects` does
    # touch the registry and is escalated via FLAG_ESCALATIONS below.
    "auth.login": "write",
    "auth.login-password": "write",
    "auth.logout": "write",
    "auth.status": "read",
    # register-projects only ever writes config.json (session-sentinel
    # tokens, never a real credential) -- same risk class as login/logout,
    # not the "admin" class `project add` uses for a pasted static token.
    "auth.register-projects": "write",
    # Serve-only (since 0.90.1): `GET /auth/projects` lists the session's
    # registerable project candidates. It has no CLI leaf command -- the
    # terminal equivalent is the interactive picker inside
    # `auth register-projects` -- so it is exempted from the dead-key check
    # in scripts/check_command_sync.py via SERVE_ONLY_OPERATIONS below.
    "auth.projects": "read",
    # Project management
    "project.add": "admin",
    # `project create` provisions a REAL organization, project and credit
    # grant on the stack -- the most consequential write in this group, and
    # irreversible from the CLI. Same admin class as `project add`.
    "project.create": "admin",
    "project.list": "read",
    "project.remove": "admin",
    "project.edit": "admin",
    "project.status": "read",
    "project.refresh": "admin",
    "project.description-get": "read",
    "project.description-set": "write",
    "project.use": "write",
    "project.current": "read",
    "project.info": "read",
    "project.invite": "admin",
    "project.member-list": "read",
    "project.invitation-list": "read",
    "project.invitation-cancel": "admin",
    "project.member-remove": "destructive",
    "project.member-set-role": "admin",
    # Feature flags (super-admin manage token). Reads are safe; enabling a
    # feature is an org-level decision (admin); removing one is destructive.
    "feature.list": "read",
    "feature.project-show": "read",
    "feature.project-add": "admin",
    "feature.project-remove": "destructive",
    "feature.user-show": "read",
    "feature.user-add": "admin",
    "feature.user-remove": "destructive",
    # Data Streams (OTLP). Listing/inspecting sources is read-only; creating a
    # source provisions ingest infrastructure (write); deleting one is destructive.
    "stream.list": "read",
    "stream.detail": "read",
    "stream.create-source": "write",
    "stream.delete": "destructive",
    # Storage API scoped tokens: creating one is a write (a new credential);
    # rotating and revoking are destructive (a live token value stops working).
    "token.list": "read",
    "token.create": "write",
    "token.refresh": "destructive",
    "token.delete": "destructive",
    # Config browsing & management
    "config.list": "read",
    "config.detail": "read",
    "config.search": "read",
    "config.examples": "read",
    "config.update": "write",
    "config.set-default-bucket": "write",
    "config.rename": "write",
    "config.delete": "destructive",
    "config.restore": "write",
    "config.trash-list": "read",
    "config.new": "write",
    # Creates a new configuration; never modifies or deletes the source.
    "config.clone": "write",
    "config.variables-set": "write",
    "config.variables-get": "read",
    "config.variables-clear": "destructive",
    "config.metadata-list": "read",
    "config.get-metadata": "read",
    "config.set-metadata": "write",
    "config.delete-metadata": "destructive",
    "config.set-folder": "write",
    "config.row-create": "write",
    "config.row-update": "write",
    "config.row-delete": "destructive",
    "config.oauth-url": "read",
    "config.state-get": "read",
    "config.state-set": "write",
    # Job history
    "job.list": "read",
    "job.detail": "read",
    "job.run": "write",
    "job.terminate": "destructive",
    # Lineage
    "lineage.build": "read",
    "lineage.info": "read",
    "lineage.show": "read",
    "lineage.server": "read",
    # Sharing
    "sharing.list": "read",
    "sharing.edges": "read",
    "sharing.share": "write",
    "sharing.unshare": "write",
    "sharing.link": "write",
    "sharing.unlink": "destructive",
    # Organization
    "org.setup": "admin",
    # Branch lifecycle
    "branch.list": "read",
    "branch.create": "write",
    "branch.use": "write",
    "branch.reset": "write",
    "branch.delete": "destructive",
    "branch.metadata-list": "read",
    "branch.metadata-get": "read",
    "branch.metadata-set": "write",
    "branch.metadata-delete": "destructive",
    # Merge requests (non-SOX Branches 2.0). Classification is STATIC -- a
    # property of the command, never of a flag or of the MR's state -- so a
    # policy can be evaluated from the command name alone, before any network
    # call (docs/merge-requests-layer1.md, "What is destructive").
    # Destructive = moves a merge request toward, or into, production:
    # `merge` (deletes the source branch, rewrites production); `request-review`
    # (on the non-SOX default of 0 approvals it lands the MR directly in
    # `approved`, where an armed auto-merge fires); `approve` (the last approval
    # is what an armed auto-merge waits for); `resolve` (removes the blocker a
    # merge is waiting on); `auto-merge` (arms the backend scheduler that merges
    # on its own -- a delayed production merge, and the disarm rides the same
    # command). Write = shapes the MR without moving it: `create`, `update`
    # (title/description/reviewers/external id -- auto-merge is NOT a field
    # here), `request-changes` (moves it AWAY from approved). Reads are
    # ungated on the server.
    "merge-request.list": "read",
    "merge-request.detail": "read",
    "merge-request.conflicts": "read",
    "merge-request.diff": "read",
    "merge-request.create": "write",
    "merge-request.update": "write",
    "merge-request.request-changes": "write",
    "merge-request.request-review": "destructive",
    "merge-request.approve": "destructive",
    "merge-request.resolve": "destructive",
    "merge-request.merge": "destructive",
    "merge-request.auto-merge": "destructive",
    # Serve-only: `GET /merge-requests/{project}/by-branch/{branch_id}` exposes
    # the branch->MR resolver that the CLI hides behind an omitted
    # --merge-request-id (there is no active-branch idiom over HTTP). No CLI
    # leaf command -- exempted from the dead-key check via SERVE_ONLY_OPERATIONS.
    "merge-request.by-branch": "read",
    # Workspace lifecycle
    "workspace.create": "write",
    "workspace.list": "read",
    "workspace.detail": "read",
    "workspace.delete": "destructive",
    # Resets the password: the old one stops working for every client that uses it.
    "workspace.password": "destructive",
    "workspace.load": "write",
    "workspace.query": "write",
    "workspace.from-transformation": "write",
    "workspace.gc": "destructive",
    # Scheduled agent tasks (kbagent agent ...; touches only local
    # agents.json + spawns subprocesses via the runner).
    "agent.list": "read",
    "agent.show": "read",
    "agent.create": "write",
    "agent.update": "write",
    "agent.delete": "destructive",
    # Run is classified write -- ai_agent/cli_command actions can mutate
    # external state via subprocesses; deny-writes should block this.
    "agent.run": "write",
    "agent.runs": "read",
    "agent.run-detail": "read",
    "agent.run-events": "read",
    "agent.test": "write",
    "agent.cron-preview": "read",
    "agent.prompt-improve": "write",
    # Kai (Keboola AI Assistant)
    "kai.ping": "read",
    "kai.preflight": "read",
    "kai.ask": "read",
    "kai.chat": "write",
    "kai.chat-detail": "read",
    "kai.history": "read",
    # Component discovery
    "component.list": "read",
    "component.detail": "read",
    # sync-action executes component-defined code (testConnection, ...) --
    # freeform action names, so conservatively a write (issue #395).
    "component.sync-action": "write",
    # Docs Q&A (issue #392)
    "docs.query": "read",
    # SQL transformation authoring (issue #396)
    "transformation.create": "write",
    "transformation.show": "read",
    "transformation.edit": "write",
    # Developer Portal (since 0.48.0)
    # Developer Portal — top-level commands on `dev-portal` (the identity
    # sub-app's leaves are listed separately below under dev-portal.identity.*).
    # Categories follow data-app.secrets-* precedent: credential add/edit are
    # `write`, not `admin` (admin is reserved for org-level operations).
    "dev-portal.identity": "read",  # parent-callback descent (allow into sub-app)
    "dev-portal.list": "read",
    "dev-portal.get": "read",
    "dev-portal.create": "write",
    "dev-portal.patch": "write",
    "dev-portal.upload-icon": "write",
    "dev-portal.publish": "admin",
    "dev-portal.deprecate": "destructive",
    # Data apps (Data Science API + keboola.data-apps Storage component)
    "data-app.list": "read",
    "data-app.detail": "read",
    "data-app.password": "read",
    "data-app.logs": "read",
    "data-app.runs": "read",
    "data-app.create": "write",
    "data-app.deploy": "write",
    "data-app.start": "write",
    "data-app.stop": "write",
    "data-app.delete": "destructive",
    # Data apps - secrets + validate-repo (new in 0.28.0)
    "data-app.secrets-set": "write",
    "data-app.secrets-list": "read",
    "data-app.secrets-get": "read",
    "data-app.secrets-remove": "destructive",
    # Writable tables (storage.output.tables, direct-grant): removing takes away
    # the app's write access at the next deploy, like secrets-remove.
    "data-app.writable-tables-list": "read",
    "data-app.writable-tables-add": "write",
    "data-app.writable-tables-remove": "destructive",
    "data-app.validate-repo": "read",
    # Data apps - git-repo introspection + managed-repo credentials
    "data-app.git-repo": "read",
    "data-app.git-credentials": "read",
    "data-app.git-credentials-create": "write",
    "data-app.git-auth-set": "write",
    "data-app.git-change": "destructive",
    # Developer Portal — identity sub-app leaves (composed by the
    # identity_app callback as "dev-portal.identity.<subcommand>")
    "dev-portal.identity.add": "write",
    "dev-portal.identity.list": "read",
    "dev-portal.identity.remove": "write",
    "dev-portal.identity.edit": "write",
    "dev-portal.identity.use": "write",
    "dev-portal.identity.current": "read",
    "dev-portal.identity.verify": "read",
    # Storage browsing
    "storage.buckets": "read",
    "storage.bucket-detail": "read",
    "storage.tables": "read",
    "storage.table-detail": "read",
    "storage.download-table": "read",
    "storage.job-detail": "read",
    # Storage write
    "storage.create-bucket": "write",
    "storage.create-table": "write",
    "storage.add-column": "write",
    "storage.upload-table": "write",
    # clone-table pulls a prod table into a dev branch (materialization); it
    # creates a branch-local copy and never deletes -- write, not destructive.
    "storage.clone-table": "write",
    # Storage files
    "storage.files": "read",
    "storage.file-detail": "read",
    "storage.file-download": "read",
    "storage.file-upload": "write",
    "storage.file-tag": "write",
    "storage.load-file": "write",
    "storage.unload-table": "read",
    # Storage destructive
    "storage.delete-table": "destructive",
    "storage.delete-column": "destructive",
    "storage.delete-bucket": "destructive",
    "storage.file-delete": "destructive",
    "storage.swap-tables": "destructive",
    "storage.truncate-table": "destructive",
    # Storage snapshots (issue #512). snapshot-delete removes only the backup
    # (source table untouched) but forecloses restores -- destructive.
    "storage.snapshots": "read",
    "storage.snapshot-detail": "read",
    "storage.snapshot-create": "write",
    "storage.table-from-snapshot": "write",
    "storage.snapshot-delete": "destructive",
    # Storage descriptions
    "storage.describe-bucket": "write",
    "storage.describe-table": "write",
    "storage.clustering-set": "write",
    "storage.describe-column": "write",
    "storage.describe-batch": "write",
    "storage.describe-migrate": "write",
    # Encryption
    "encrypt.values": "write",
    # Semantic layer (metastore) — new in 0.41.0
    "semantic-layer.show": "read",
    "semantic-layer.schema": "read",
    "semantic-layer.validate": "read",
    "semantic-layer.export": "read",
    "semantic-layer.diff": "read",
    "semantic-layer.search-context": "read",
    "semantic-layer.get-context": "read",
    # The `model` sub-app: the parent `semantic-layer` callback fires first
    # with ctx.invoked_subcommand == "model" and synthesizes operation key
    # ``semantic-layer.model``. We expose that key at the LEAST-privileged
    # leaf risk (read) so the parent permits descent — the model sub-app's
    # own callback then runs with the per-leaf keys below and enforces the
    # actual gate. Without the parent-level key the fail-closed default
    # treats ``semantic-layer.model`` as ``write`` and denies even
    # ``model list`` under ``--deny-writes``.
    "semantic-layer.model": "read",
    "semantic-layer.model.list": "read",
    "semantic-layer.model.create": "write",
    "semantic-layer.model.delete": "destructive",
    # The add/edit/remove sub-apps: same parent-callback pattern as `model`
    # above -- the parent semantic-layer callback fires with the collapsed
    # key, then the sub-app callback composes per-leaf operation keys via
    # the standard ``check_cli_permission`` helper. Every leaf inside one
    # sub-app shares the same risk class (add=write, edit=write,
    # remove=destructive), so the per-leaf keys all carry that class.
    "semantic-layer.add": "write",
    "semantic-layer.add.metric": "write",
    "semantic-layer.add.dataset": "write",
    "semantic-layer.add.relationship": "write",
    "semantic-layer.add.constraint": "write",
    "semantic-layer.add.glossary": "write",
    "semantic-layer.edit": "write",
    "semantic-layer.edit.metric": "write",
    "semantic-layer.edit.dataset": "write",
    "semantic-layer.edit.constraint": "write",
    "semantic-layer.edit.relationship": "write",
    "semantic-layer.edit.glossary": "write",
    "semantic-layer.import": "write",
    "semantic-layer.promote": "write",
    "semantic-layer.build": "write",
    # `token --encrypt` calls EncryptService, same blast radius as
    # `encrypt.values` which is `write`. Classified `write` for parity:
    # users opting out via --deny-writes block both consistently.
    "semantic-layer.token": "write",
    "semantic-layer.remove": "destructive",
    "semantic-layer.remove.metric": "destructive",
    "semantic-layer.remove.dataset": "destructive",
    "semantic-layer.remove.constraint": "destructive",
    "semantic-layer.remove.relationship": "destructive",
    "semantic-layer.remove.glossary": "destructive",
    # `reference-data` sub-app: dimension-member records (e.g. a Chart of
    # Accounts). Parent key at the least-privileged level (read) so the
    # top-level `semantic-layer` callback does not over-block `list` / `get`;
    # per-leaf keys carry the real classification.
    "semantic-layer.reference-data": "read",
    "semantic-layer.reference-data.list": "read",
    "semantic-layer.reference-data.get": "read",
    "semantic-layer.reference-data.set": "write",
    "semantic-layer.reference-data.delete": "destructive",
    # Row-level security (metastore) -- CLI-17. Writes are `admin` (policy authorship is an org-level
    # concern); `setup` performs `create`'s write, so it carries the same class. `delete` is
    # `destructive` like every remote delete; `create --scope organization` is escalated to
    # `destructive` too (FLAG_ESCALATIONS).
    "rls.list": "read",
    "rls.detail": "read",
    "rls.schema": "read",
    "rls.create": "admin",
    "rls.update": "admin",
    "rls.delete": "destructive",
    "rls.setup": "admin",
    "rls.subject": "read",
    # Policy bindings (`rls bind` & co.): `bind` writes like `create`; `unbind` deletes;
    # `bindings-sweep` only reports unless --yes (FLAG_ESCALATIONS), which deletes.
    "rls.bind": "admin",
    "rls.unbind": "destructive",
    "rls.bindings": "read",
    "rls.bindings-sweep": "read",
    # Column-level security: same classes as rls.* for the same reason.
    "cls.list": "read",
    "cls.detail": "read",
    "cls.schema": "read",
    "cls.create": "admin",
    "cls.update": "admin",
    "cls.delete": "destructive",
    # `scope` sub-app: visibility scope / target-project grants / elevation
    # requests (PSGO-140). Parent key at the least-privileged level (read),
    # same pattern as `reference-data` above. `set --scope organization` is
    # escalated to `destructive` (FLAG_ESCALATIONS): it is one-way (no
    # downgrade endpoint exists) and widens an item's visibility to every
    # project in the organization.
    "semantic-layer.scope": "read",
    "semantic-layer.scope.get": "read",
    "semantic-layer.scope.request-list": "read",
    "semantic-layer.scope.add": "write",
    "semantic-layer.scope.remove": "write",
    "semantic-layer.scope.set": "write",
    "semantic-layer.scope.request-create": "write",
    "semantic-layer.scope.request-cancel": "write",
    # Serve-only AI helpers (since 0.99.0). Neither touches Keboola, but both
    # spawn a local `claude` / `codex` / `gemini` process on the host, exactly
    # like `agent prompt-improve` -- classified `write` for the same reason, so
    # one --deny-writes keeps an agent from spawning subprocesses through any
    # of the three. Exempted from the dead-key check via SERVE_ONLY_OPERATIONS.
    "ai.chat": "write",
    "workspace.sql-improve": "write",
    # Raw HTTP client against `kbagent serve` (used by AI subprocesses).
    # Categorised by the underlying HTTP method under the taxonomy at the top
    # of this registry: GET = read, POST/PATCH = write (they create/modify),
    # DELETE = destructive (it deletes). DELETE is deliberately a rung above
    # the other mutating verbs -- lumping it in as `write` would let a
    # `--deny-destructive` session delete through the REST boundary.
    # The `http` group callback checks these keys against the caller's own
    # policy and session flags (`--deny-writes`, `--deny-destructive`) before
    # any request is sent. Since 0.99.0 (issue #655) the serve's own routes
    # also enforce the served config dir's policy, so a denied operation is
    # refused at both ends.
    "http.get": "read",
    "http.post": "write",
    "http.patch": "write",
    "http.delete": "destructive",
    # Sync / git workflow
    "sync.init": "read",
    "sync.ci-init": "read",
    "sync.pull": "read",
    "sync.status": "read",
    "sync.diff": "read",
    # The PR checks of a PR-mode tree (#1065): plan computes what push would
    # do without writing, so it needs no write permission (push --dry-run does).
    "sync.validate": "read",
    "sync.plan": "read",
    "sync.push": "write",
    "sync.clone": "write",
    "sync.branch-link": "write",
    "sync.branch-unlink": "write",
    "sync.branch-status": "read",
    "sync.report": "read",
    # Reads git, GitHub (gh) and the project; writes nothing (#1065).
    "sync.doctor": "read",
    "sync.pr-mode-status": "read",
    # PR-mode changes (#1065): local git only (finish pushes to git, not Keboola).
    "change.create": "write",
    "change.detail": "read",
    "change.finish": "write",
    "change.delete": "destructive",
    # PR-mode drift (#1065). Classes describe the effect on Keboola (spec S1):
    # `drift` (also with --open-pr) and `drift-merge` change only git and GitHub,
    # so they are `read`; `reconcile` overwrites production configs.
    "sync.drift": "read",
    "sync.reconcile": "destructive",
    "sync.drift-merge": "read",
    # Apply receipts (#1065, W14): `receipt prs` reads git and gh; `receipt
    # finalize` writes a local receipt file only, but is write-class so
    # --deny-writes stops it; `recover` writes the local manifest and the
    # apply record (branch metadata) in Keboola.
    "sync.receipt": "read",
    "sync.receipt.prs": "read",
    "sync.receipt.finalize": "write",
    "sync.recover": "write",
    # Leadership visibility and ownership (#1065, W21/W25): GitHub labels, the
    # digest issue and the CODEOWNERS file only -- never Keboola, so `read`.
    "sync.pr-labels": "read",
    "sync.digest-publish": "read",
    "sync.owners": "read",
    "sync.owners.generate-codeowners": "read",
    # PR preview (#1065 W24): writes a dev branch (configs, jobs), never production.
    # `preview` also deletes the PR's earlier preview branch before recreating it,
    # so it implies branch.delete (IMPLIED_OPERATIONS); `preview-delete` deletes it.
    "sync.preview": "write",
    "sync.preview-delete": "destructive",
    # Flow operations
    "flow.list": "read",
    "flow.detail": "read",
    "flow.triggers": "read",
    "flow.schema": "read",
    "flow.examples": "read",
    "flow.validate": "read",
    "flow.new": "write",
    "flow.update": "write",
    "flow.run": "write",
    "flow.delete": "destructive",
    "flow.schedule": "write",
    "flow.schedule-remove": "destructive",
    # Notification subscription audit + write path (issue #600, #690)
    "notification.list": "read",
    "notification.detail": "read",
    "notification.create": "write",
    "notification.delete": "destructive",
    "notification.replace-recipient": "write",
    "notification.clone": "write",
    # Schedule discovery / audit (read-only)
    "schedule.list": "read",
    "schedule.detail": "read",
    "schedule.find": "read",
    # PAYG credit balance (issue #594) -- read-only, GET /credits only.
    "billing.credits": "read",
    # Top-level commands
    "search": "read",
    "init": "admin",
    "doctor": "read",
    "version": "read",
    "update": "admin",
    "changelog": "read",
    "context": "read",
    "repl": "read",
    "serve": "admin",
    # Permissions (always allowed -- listed for completeness)
    "permissions.list": "read",
    "permissions.show": "read",
    "permissions.set": "admin",
    "permissions.reset": "admin",
    "permissions.check": "read",
}

# Flags that carry a higher risk class than their command's registry entry.
# Keys are `<operation> <flag>`; they are deliberately NOT in
# OPERATION_REGISTRY, which must contain exactly one key per live command.
#
# `auth logout` clears local credentials, but `--remove-projects` also deletes
# config.json project entries -- the same observable effect as the admin-class
# `project remove`. Without this, a policy denying `cli:admin` to keep an agent
# out of the project registry would still let it de-register projects through
# `auth`.
#
# `sync push --force` applies the deletions push plans. For a SQL workspace
# (CLI-25) that also deletes its SQL editor sessions and their workspaces,
# which a config restore does not bring back, so it is destructive while a
# plain push is only a write.
FLAG_ESCALATIONS: dict[str, str] = {
    "auth.logout --remove-projects": "admin",
    "sync.push --force": "destructive",
    # `--replace` drops every variable value that is not in `--var`.
    "config.variables-set --replace": "destructive",
    # `--scope organization` makes an item (and its revision history) visible to
    # every project in the org with no downgrade endpoint -- irreversible.
    "semantic-layer.scope.set --scope organization": "destructive",
    "semantic-layer.model.create --scope organization": "destructive",
    "semantic-layer.add.metric --scope organization": "destructive",
    "semantic-layer.add.dataset --scope organization": "destructive",
    "semantic-layer.add.relationship --scope organization": "destructive",
    "semantic-layer.add.constraint --scope organization": "destructive",
    "semantic-layer.add.glossary --scope organization": "destructive",
    # `import`, `promote` and `build --model` create new items at the TARGET model's scope, so
    # into an organization-scope model they widen visibility like a typed `--scope organization`.
    "semantic-layer.import --scope organization": "destructive",
    "semantic-layer.promote --scope organization": "destructive",
    "semantic-layer.build --scope organization": "destructive",
    # An organization-scope policy governs its table in EVERY project of the
    # organization (one invalid policy refuses all of their queries).
    "rls.create --scope organization": "destructive",
    "cls.create --scope organization": "destructive",
    # Deletes every orphaned policy binding it finds.
    "rls.bindings-sweep --yes": "destructive",
    # PR mode (#1065 W17): `sync init --pr-mode` writes the project marker
    # (Storage branch metadata); `--no-pr-mode` removes it, turning the guard
    # rail off for every kbagent outside the tree.
    "sync.init --pr-mode": "write",
    "sync.init --no-pr-mode": "destructive",
    # PR mode (#1065): `--direct` writes to production without review.
    "config.update --direct": "destructive",
    "flow.update --direct": "destructive",
    "flow.schedule --direct": "destructive",
    "transformation.edit --direct": "destructive",
    "config.row-create --direct": "destructive",
    "config.row-update --direct": "destructive",
    "config.row-delete --direct": "destructive",
}

# Operations that also need ANOTHER operation's permission, because they do
# what that operation does. `flow run` creates a Queue job exactly like
# `job run`, so a policy that denies `job.run` must stop `flow run` as well
# (#725). The engine checks the operation itself first, then each key listed
# here, so this covers the CLI group callback, the serve route table and
# `permissions check` alike. An allow-list policy (`mode: deny`) must
# therefore allow both keys.
IMPLIED_OPERATIONS: dict[str, tuple[str, ...]] = {
    "flow.run": ("job.run",),
    "sync.preview": ("sync.push", "job.run", "branch.create", "branch.delete"),
    "sync.preview-delete": ("branch.delete",),
}

# Operations that exist ONLY on the `kbagent serve` REST surface. They are real
# OPERATION_REGISTRY entries (a policy must be able to name and deny them), but
# they have no CLI leaf command, so the command-sync gate would otherwise report
# them as dead keys -- `scripts/check_command_sync.py` subtracts this set before
# its "key matching no live command" check.
SERVE_ONLY_OPERATIONS: frozenset[str] = frozenset(
    {
        "auth.projects",
        "merge-request.by-branch",
        # Both back a web-UI affordance with no terminal equivalent: the
        # dashboard's Local AI chat tile and the workspace SQL editor's
        # "improve this query" helper.
        "ai.chat",
        "workspace.sql-improve",
    }
)


# The hint for a pattern that matches no known operation (a typo, or the
# `tool:` namespace removed with the MCP passthrough in 0.85.0). One wording,
# so `permissions show`, `GET /permissions/show` and `kbagent doctor` cannot
# drift apart.
UNMATCHED_PATTERN_HINT = (
    "Check for typos against `kbagent permissions list`, or use a cli:* category "
    "(cli:read, cli:write, cli:destructive, cli:admin)."
)

# The four risk-category patterns `_matches_pattern` special-cases. Exported
# so `pattern_matches_known_operation` cannot drift from the engine's own
# notion of "valid category pattern".
CLI_CATEGORY_PATTERNS: frozenset[str] = frozenset(
    {"cli:read", "cli:write", "cli:destructive", "cli:admin"}
)


def apply_firewall_flags(
    persisted: PermissionPolicy | None,
    *,
    deny_writes: bool,
    deny_destructive: bool,
) -> PermissionPolicy | None:
    """Merge --deny-writes / --deny-destructive into the active policy for this invocation.

    Session-only: does NOT touch config.json. If neither flag is set, the
    persisted policy is returned unchanged (possibly None).

    Merge semantics:
    - A fresh session policy synthesized from the flags uses mode='allow'
      so everything is allowed unless matched by the deny list.
    - When a persisted policy already exists, the flag-implied deny patterns
      are appended to its deny list (dedup); the mode is preserved. This is
      strictly additive -- adding a flag never relaxes the persisted policy.

    Lives here rather than in ``cli.py`` because it has two callers that must
    not drift: the CLI callback (``cli.py``, which re-exports this name) and
    ``server.app.create_app``, which composes the same policy for the REST
    surface out of the config dir it actually serves.
    """
    if not deny_writes and not deny_destructive:
        return persisted

    extra_deny: list[str] = []
    if deny_writes:
        # The cli:write pattern intentionally spans write+destructive+admin
        # (see _matches_pattern below). Wide net: --deny-writes blocks
        # anything that mutates state.
        extra_deny.append("cli:write")
    if deny_destructive:
        # cli:destructive narrowly matches only ops categorized 'destructive'
        # (data destruction). Admin and pure-write are left allowed by design:
        # the two flags exist precisely so callers can opt into the narrower
        # block without forfeiting writes (e.g. allow create-bucket, block
        # delete-bucket).
        extra_deny.append("cli:destructive")

    if persisted is None:
        return PermissionPolicy(mode="allow", allow=[], deny=extra_deny)

    # Preserve persisted mode, allow list; extend deny list without duplicates.
    merged_deny = list(persisted.deny)
    for pattern in extra_deny:
        if pattern not in merged_deny:
            merged_deny.append(pattern)

    return PermissionPolicy(
        mode=persisted.mode,
        allow=list(persisted.allow),
        deny=merged_deny,
    )


# Operation names of the 1.5.0 betas, before PR mode was renamed (#1065). A
# persisted policy may still carry them: they keep matching the renamed
# operation (a deny must not silently stop applying), and `permissions show`
# and `kbagent doctor` name the new spelling.
LEGACY_PATTERN_ALIASES: dict[str, str] = {
    "sync.init --gitops": "sync.init --pr-mode",
    "sync.init --no-gitops": "sync.init --no-pr-mode",
}


def find_legacy_patterns(policy: PermissionPolicy | None) -> dict[str, str]:
    """``{old: new}`` for each 1.5.0 beta operation name in a persisted policy."""
    if policy is None:
        return {}
    return {
        p: LEGACY_PATTERN_ALIASES[p]
        for p in [*policy.allow, *policy.deny]
        if p in LEGACY_PATTERN_ALIASES
    }


def pattern_matches_known_operation(pattern: str) -> bool:
    """True if the pattern is a cli:* category or matches >=1 known operation.

    Known operations are ``OPERATION_REGISTRY`` keys plus ``FLAG_ESCALATIONS``
    keys (flag-escalated strings like ``auth.logout --remove-projects`` are
    real operation strings passed to ``PermissionEngine.is_allowed()``, see
    ``commands/auth.py``). A glob pattern counts as valid when it matches at
    least one of those operation strings via ``fnmatch.filter``.

    Used both to reject unknown patterns at write time (``permissions set``)
    and to flag ones already on disk (``find_inert_patterns``) -- kept as a
    single source of truth so the two checks cannot drift apart.
    """
    pattern = LEGACY_PATTERN_ALIASES.get(pattern, pattern)
    if pattern in CLI_CATEGORY_PATTERNS:
        return True
    return bool(fnmatch.filter([*OPERATION_REGISTRY, *FLAG_ESCALATIONS], pattern))


def find_inert_patterns(policy: PermissionPolicy | None) -> list[str]:
    """Patterns in a persisted policy that can no longer match any operation.

    Generalized (issue #688): flags ANY pattern that matches zero known
    operations, not only the retired ``tool:`` namespace. That namespace --
    gone since the MCP passthrough was removed in 0.85.0 -- is simply the
    most common historical cause; a typo'd operation name or a stale glob is
    just as inert and just as worth surfacing. Surfaced by ``permissions
    show`` and ``kbagent doctor`` so a policy does not silently carry dead
    rules. ``permissions set`` (issue #688) additionally REJECTS such
    patterns at write time -- this function stays for what is already
    persisted (pre-fix policies, or the engine's own leniency).

    Returns the offending patterns in policy order (allow first, then deny),
    de-duplicated -- the same dead pattern listed twice is one problem.
    """
    if policy is None:
        return []

    inert: list[str] = []
    for pattern in [*policy.allow, *policy.deny]:
        if not pattern_matches_known_operation(pattern) and pattern not in inert:
            inert.append(pattern)
    return inert


def _matches_pattern(operation: str, pattern: str) -> bool:
    """Check if an operation matches a permission pattern.

    Supports:
    - Exact: 'branch.delete' matches 'branch.delete'
    - Glob: 'sync.*' matches 'sync.push', 'config.*' matches 'config.update'
    - Category 'cli:read' matches all CLI ops with category 'read'
    - Category 'cli:write' matches all CLI ops with category 'write' or 'destructive' or 'admin'

    A policy persisted before v0.85.0 may still carry `tool:read|write|
    destructive` category patterns or `tool:*` globs from the removed MCP
    passthrough. They are not special-cased any more: no operation string
    starts with `tool:`, so they fall through to the plain fnmatch below,
    match nothing, and stay inert instead of raising.
    """
    pattern = LEGACY_PATTERN_ALIASES.get(pattern, pattern)
    # Category patterns: cli:read, cli:write, cli:destructive, cli:admin
    if pattern in CLI_CATEGORY_PATTERNS:
        target_category = pattern.split(":")[1]
        # Fail-closed: unknown CLI ops default to 'write' so they are
        # blocked by cli:write policies. This prevents new commands from
        # bypassing restrictions if OPERATION_REGISTRY is not updated.
        op_category = FLAG_ESCALATIONS.get(operation) or OPERATION_REGISTRY.get(operation, "write")
        if target_category == "write":
            # cli:write matches write, destructive, and admin
            return op_category in ("write", "destructive", "admin")
        return op_category == target_category

    # Exact or glob match
    return fnmatch.fnmatch(operation, pattern)


class PermissionEngine:
    """Evaluates permission policies against operations.

    Thread-safe and stateless per call -- safe to share across contexts.
    """

    def __init__(self, policy: PermissionPolicy | None) -> None:
        self._policy = policy

    @property
    def active(self) -> bool:
        """Whether a permission policy is configured."""
        return self._policy is not None

    @property
    def policy(self) -> PermissionPolicy | None:
        """The EFFECTIVE policy this engine evaluates, or None when unrestricted.

        On the serve side the engine is built by ``create_app`` from the served
        directory's persisted policy already merged with ``--deny-writes`` /
        ``--deny-destructive`` (:func:`apply_firewall_flags`), so this is what
        ``GET /permissions/show`` must report: a caller needs the rules that
        actually apply, not the persisted half of them.

        Read-only by design -- a policy is chosen once, at engine construction.
        """
        return self._policy

    def is_allowed(self, operation: str) -> bool:
        """Check if an operation is allowed by the active policy.

        Returns True if no policy is configured (no restrictions).

        Fail-closed: CLI operations not in OPERATION_REGISTRY are treated as
        'write' for category matching. This ensures new commands added without
        updating the registry are blocked by policies like 'deny cli:write'.

        An operation in ``IMPLIED_OPERATIONS`` is allowed only when each key
        it implies is allowed too.
        """
        return self._denied_by(operation) is None

    def _denied_by(self, operation: str) -> str | None:
        """The key that denies ``operation``: itself, an implied key, or None."""
        for key in (operation, *IMPLIED_OPERATIONS.get(operation, ())):
            if not self._allows_one(key):
                return key
        return None

    def _allows_one(self, operation: str) -> bool:
        """Whether the policy allows ``operation`` itself, implied keys aside."""
        if self._policy is None:
            return True

        # permissions.* commands are always allowed (prevent lockout)
        if operation.startswith("permissions."):
            return True

        denied = any(_matches_pattern(operation, p) for p in self._policy.deny)
        allowed = any(_matches_pattern(operation, p) for p in self._policy.allow)

        if self._policy.mode == "allow":
            # Default-allow: blocked only if deny matches (and allow doesn't override)
            return not (denied and not allowed)
        # Default-deny: allowed only if allow matches (and deny doesn't override)
        return bool(allowed and not denied)

    def check_or_raise(self, operation: str) -> None:
        """Check if an operation is allowed, raising PermissionDeniedError if not."""
        denied_by = self._denied_by(operation)
        if denied_by is None:
            return
        if denied_by == operation:
            raise PermissionDeniedError(operation)
        raise PermissionDeniedError(
            operation,
            f"Operation '{operation}' is blocked by the active permission policy: "
            f"it also needs '{denied_by}', which the policy denies.",
        )

    def list_operations(self) -> list[dict[str, str]]:
        """List all known operations with their category and allowed/denied status.

        Returns a list of dicts with keys: name, category, status ('allowed' or 'denied').
        """
        ops: list[dict[str, str]] = []

        # CLI operations, plus the flag-scoped escalations so a caller can see
        # that a flag carries a higher risk class than its bare command.
        for name, category in sorted({**OPERATION_REGISTRY, **FLAG_ESCALATIONS}.items()):
            status = "allowed" if self.is_allowed(name) else "denied"
            ops.append({"name": name, "type": "cli", "category": category, "status": status})

        return ops
