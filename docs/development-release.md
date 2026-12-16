# Development and release administration

## Intended result

Feature PRs go to `dev`; tested releases go from this repository's `dev` to `main`.
`main` stays the public default. Both branches run the existing `lint-and-test` and
`custody-security` jobs plus `Enforce Source Branch`. No staging branch, hosted environment,
wallet configuration change or deployment credentials are introduced. Tagged publication
follows a reviewed dev-to-main merge and successful main CI, as described below.
Public users can clone either branch; they cannot push without repository write access.

## Activation after review

This is a manual maintainer runbook, not an automatic setup script. The JSON files under
`.github/branch-protection/` are proposed GitHub REST API payloads, not active protection.
Local branches are not remote branches. Nothing in this change pushes or applies settings.

1. Review the workflow, policy tests and protection payloads. Confirm the engineering team in
   CODEOWNERS exists, has write access and has an available reviewer other than the author/
   latest pusher. Check the current GitHub Actions app ID against a real CI check run (the
   payloads use 15368). Preserve any newer organization/repository protections when applying
   these payloads: updating classic branch protection replaces that configuration.
2. At activation, create remote `dev` from the then-current stable `main`, and publish the
   reviewed setup feature branch. Target its first PR at `dev`, not `main`. Rebase/update the
   feature first if main has advanced; do not reset any existing dev branch.
3. Run the setup PR's CI. The source gate is self-contained in the workflow, so it works
   before the gate exists on the target branch. No `pull_request_target`, secrets, external
   source checkout or privileged token is used for the source check.
4. Once all three check names have been reported, apply the reviewed `dev` policy through
   Settings -> Branches, or the API below. Require an engineering code-owner approval and
   fresh approval after the latest push. Then merge the setup PR into `dev`.
5. Open the initial `dev` -> `main` release PR, run its CI, and apply the reviewed `main`
   policy before merging. The initial workflow/configuration changes need explicit review;
   checks cannot protect their own initial installation. Avoid concurrent unrelated merges
   during activation. Use a merge commit for this and later release PRs.
6. Verify both branches' protection through the API/UI. Check that the three checks, one
   code-owner approval, stale-review dismissal, last-push approval, resolved discussions and
   up-to-date base are required; admin enforcement is on; force pushes and deletion are off.
   Apply `.github/branch-protection/main-merge-method.json` as an active repository
   ruleset for main so only merge commits are offered there; retain other rulesets.
   Keep default branch `main` and retain remote `dev` after releases. Do not enable automatic
   head-branch deletion without protecting the permanent dev branch.
7. Retarget existing feature and dependency PRs to `dev`. Dependabot's configuration targets
   dev after this setup reaches the default branch. GitHub security-update PRs can still
   target the default branch; route their fixes through dev rather than bypassing release
   checks. There is deliberately no special hotfix exemption.

Only after authorization, a maintainer can apply each reviewed payload from the repository
root (these commands change remote settings):

```sh
gh api --method PUT repos/MangroveTechnologies/mangrove-agent/branches/dev/protection \
  --input .github/branch-protection/dev.json
gh api --method PUT repos/MangroveTechnologies/mangrove-agent/branches/main/protection \
  --input .github/branch-protection/main.json
```

Verify without changing settings:

```sh
gh api repos/MangroveTechnologies/mangrove-agent/branches/dev/protection
gh api repos/MangroveTechnologies/mangrove-agent/branches/main/protection
```

Do not mark setup complete until the remote branches, required checks and protections are
verified. Administrators can still edit repository settings; admin enforcement prevents
routine bypass during merges, not an authorized administrator changing the policy itself.
The source check validates PR metadata, while code-owner review protects edits to CI/policy.
It is not a tamper-proof policy against an administrator or a malicious approved workflow.

## Daily development

The Engineering team is secret and GitHub rejects it as a CODEOWNER. The default
CODEOWNERS entry lists its current members with repository write access instead.
Keep that list current when team membership changes. A different eligible reviewer
must approve after the last push; author self-approval does not satisfy protection.

Create a feature branch from dev, make the change, and open a PR to dev. Fork contributors
follow the same target. Checks run for every PR to either branch without path filters.
In-progress checks for an older version of the same PR may be cancelled; branch-push checks
are not cancelled. Required jobs retain their existing names. No application/security job is
conditionally skipped. The source gate runs on PRs and is intentionally skipped on pushes.

The existing local Claude main-commit hook remains unchanged; it does not enforce dev or
all clients. GitHub branch protection is the authoritative cross-client enforcement.

Do not use an active user installation as a development checkout. Setup keeps saved wallet
selection and spending state across reruns, and application startup restores scheduled jobs
and runs migrations. Separate local state is essential even with unchanged config defaults.
Do not reset custody budgets, copy wallet keys, or run paid acceptance tests automatically.

## Release acceptance

Record the candidate commit and relevant manual/integration results in the dev -> main PR.
For documentation-only changes, CI and review are sufficient. For behavior changes, exercise
the affected setup, tools and auth paths in an independent development installation. For
wallet/trading changes, preserve human authorization and use the existing protected custody.
Linux CI does not establish macOS custody/installation behavior; test that platform when
changed. New candidate commits or merge conflicts require renewed checks and review.

Before merging, verify the release includes only intended work, both existing CI jobs pass,
the source gate passes, and the relevant acceptance is recorded. Branch protection requires
an up-to-date base. Retain merge history for promotions; do not squash dev into main. Check
the post-merge CI on main before announcing a release. Normal clone installs still use main;
this workflow does not remotely upgrade existing user installations.

## Prepare Release button

After this workflow reaches `main`, maintainers can use **Actions -> Prepare Release
-> Run workflow**, selecting **main**. The action opens a `dev` -> `main` release PR
with an acceptance checklist, or links to the existing open PR without overwriting
its description or review evidence. It reports a no-op when there is no file change.
If dev is behind main, first synchronize main into dev through a reviewed PR.
The PR follows the live dev branch: later dev changes join the release and require
fresh checks and review. The comparison at preparation time does not freeze a candidate.

The action uses the temporary built-in `GITHUB_TOKEN` with contents read and
pull-requests write permissions. It checks out no code, runs only from upstream
main, and never merges, pushes branches, deploys, tags, or approves a PR. Concurrent
button runs are serialized. An API failure stops the run; inspect existing PRs
before retrying, since a creation request may have succeeded before a response failed.

During authorized remote activation, verify **Settings -> Actions -> General ->
Workflow permissions -> Allow GitHub Actions to create and approve pull requests**
is enabled (organization policy must permit it). This setting permits creation;
this workflow contains no approval operation. No personal access token is required.
These repository settings are not applied by the local changes.

GitHub-created PRs using `GITHUB_TOKEN` require a maintainer with write access to
select **Approve workflows to run** on the PR before CI starts. See
[GitHub's token event documentation](https://docs.github.com/en/actions/concepts/security/github_token).
Do not merge until all required checks and code-owner review pass. If organization
policy prevents automated PR creation, open the same dev -> main PR manually.
No check bypass or alternative token is installed by this change.

For the initial setup release, open the PR manually: a manually dispatched workflow
must already exist on the default branch before its button is available. Verify the
button end to end after activation by creating a release PR, approving its CI runs,
and running the button again to confirm it links to the same PR. Keep dev after
merging with a merge commit. Local mocked tests cannot verify live permissions or
GitHub's approval UI.

## Tagged releases

`main` remains the stable public default; feature and dependency PRs target `dev`.
Before promoting dev, update the version together in `server/pyproject.toml`,
`server/src/__init__.py`, `.claude-plugin/plugin.json`, `.codex-plugin/plugin.json`,
`.cursor-plugin/plugin.json`, and `gemini-extension.json`. Add
`release-notes/<version>.md`. The Perplexity hosted-service plugin has its own
version and is not the local-agent distribution. Versions use stable
`major.minor.patch`; the first tagged release uses the existing local-agent 0.3.0.
Release PR CI checks these files against the live tag/release registry before
merge, so a missing note, mismatched version, or already-used version fails early.

After the human merges dev into main with a merge commit, main CI runs the full
application and real custody checks. The **Publish Release** workflow then reads
the exact tested source as data and verifies its upstream dev-to-main PR, merge
parents, successful main-push CI jobs, matching version files, and release notes.
It rejects a stale source when main has advanced, a squash/rebase promotion, a
reused version pointing elsewhere, or a version older than the latest release.
Only trusted main controller code executes with the release-writing token.

The workflow creates `v<version>` and the GitHub release on that exact commit,
then reads both back. It never merges, pushes main/dev, deploys, or restarts user
installations. An existing stable release at the same source is an idempotent
no-op. A tag at another source is never moved. A failed or uncertain write is not
retried automatically: inspect the release and tag, then rerun the successful
main CI to invoke qualification again. A same-source tag without a release can
be recovered without moving it. No personal access token or organization policy
bypass is installed.

The organization currently denies Actions-created PRs. Use the documented
maintainer fallback to open `dev` -> `main`; that restriction does not prevent
the separate release workflow from using its scoped `contents: write` permission.
The Prepare Release button remains available when organization policy permits
creation, and it can find an existing PR without modifying it.

Read-only qualification (no tag or release write) uses actual GitHub state:

```sh
python scripts/publish_release.py --source <full-main-merge-sha> --run-id <successful-main-ci-id>
```

## Recovery

A failed check blocks promotion. Fix it on a feature branch into dev; do not weaken custody
or skip a required job. Urgent fixes follow the same path. Remove unfinished changes through
reviewed reverts if necessary, rather than shipping them with the urgent fix.

For a bad release, prepare a fix or reviewed revert through dev, then promote it. Code
rollback is not a database rollback: inspect migration compatibility and external operations
first. Never overwrite current payment/order records with an old snapshot and assume those
operations did not occur. Keep main and dev synchronized through reviewed PRs.

## Local verification

```sh
python -m unittest discover -s scripts/tests -p 'test_release_policy.py' -v
python -m unittest discover -s scripts/tests -p 'test_prepare_release.py' -v
python scripts/agent_context.py --check
```

The policy suite executes the actual inline workflow gate with synthetic events, including
forks named dev, direct feature/hotfix releases, malformed events and main-to-dev sync. It
also checks CI triggers and the proposed protection payloads. These tests do not create
branches remotely, validate live GitHub settings or run wallet/provider operations.
