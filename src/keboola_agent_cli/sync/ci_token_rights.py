"""What the CI tokens of a PR-mode repository must be allowed to do (#1065).

One place for the texts the errors, ``sync ci-init`` and ``sync doctor`` show.
Read from the platform sources (not tried with a live token):

- **Branch metadata** (the apply record): keboola/connection
  ``DevBranchManipulateVoter`` -- a limited token needs
  ``canManageDevBranches``, an admin token any project role but read-only.
- **Configurations**: keboola/connection ``ComponentsVoter`` -- a limited token
  writes every component's configurations with ``canManageBuckets``, else only
  those in its ``componentAccess``. With a ``componentAccess`` list
  ``ComponentsResponseProvider`` leaves every other component out of the
  listing, so ``sync`` would read their configurations as deleted in Keboola:
  a CI token must have no such list.
- **Schedules**: keboola/platform-libraries ``CanModifySchedules`` -- the
  token's project ROLE must be admin or share (production manager in a project
  with a protected default branch). A limited token has no role.
"""

from __future__ import annotations

SCHEDULE_RIGHTS = (
    "the Scheduler service changes a schedule only for an admin token whose project role is "
    "admin or share (production manager in a project with a protected default branch); it "
    "refuses every limited token."
)

MINT_APPLY_TOKEN = (
    "kbagent token create --project ALIAS --description 'kbagent apply' "
    "--can-manage-buckets --can-manage-dev-branches"
)

RECORD_RIGHTS = (
    "A limited token needs canManageDevBranches; an admin token needs a project role other "
    f"than read-only. A token's permissions cannot be added later: mint a new one with "
    f"`{MINT_APPLY_TOKEN}` and store it as the KBC_TOKEN secret."
)

# The write token: apply, deletions and reject workflows (the reject activates the
# schedules it writes back).
APPLY_TOKEN_RIGHTS = (
    "canManageBuckets (writes every component's configurations) and canManageDevBranches (the "
    "apply record); when pull requests or rejected Drift PRs change schedules, instead an admin "
    "token with the project role admin or share. Never restrict it to single components: their list would hide "
    "every other configuration from kbagent"
)

# The read token: check, drift and digest workflows.
READONLY_TOKEN_RIGHTS = (
    "the token of a project member with the read-only role (it reads every configuration and "
    "writes nothing)"
)
