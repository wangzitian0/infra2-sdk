# App release tag

An App cuts its own release tag `vX.Y.Z` from green post-merge `push` CI runs on `main`
(`#462`), or from the legacy `wangzitian0/infra2` `delivery-ledger` Preview verdict (`#423`).
The reusable workflow `.github/workflows/app-release-tag.yml` runs `scripts/app_release_tag.py`
in the checkout of the App. It adds no Python name to the SDK.

## What it does

1. Finds the highest release tag on `origin/main` and takes the commits on the first-parent line of
   `main` after it. A merge commit counts, the commits of its branch do not, and the order is the
   order of the line, not the date of a commit. The next version is the highest version of any
   release tag in the repository plus one (the rule of `infra2`), so a tag off `main` never collides.
2. Evaluates verdicts for untagged candidate commits:
   - **`evidence: ci` (default):** queries the GitHub Actions API
     (`GET /repos/{repo}/actions/runs?event=push&branch=main`) and requires every completed push
     workflow run on `main` (excluding the release-tag workflow itself, or filtered strictly to
     `ci_workflow` when set) to finish with `success` or `skipped` (with at least one `success`).
     Commits with in-progress runs are skipped until completed.
   - **`evidence: ledger` (legacy):** reads the ledger of `infra2` (the branch `delivery-ledger`,
     folder `runs/deploy`, this month and the month before; a depth-1 `git clone`, no token) and
     keeps, for each commit, the newest Preview record of a run on `main`.
3. Picks the newest commit that has no tag and whose own verdict is `pass`. A record of a later
   commit never covers an earlier one. No such commit: it exits 0 and writes nothing.
4. If an image already carries the next version, a stopped run left it: the run finishes the
   newest commit for which every image that carries the version equals the source image of that
   commit (even when a newer commit has passed since). When no waiting commit matches, it stops. Then it looks the tag up again through the API and
   stops when the tag exists now. It reads the source image `<source_tag_prefix><7 hex of the commit>` of every image. A missing
   one stops the run.
5. Gives each image the tag image (`docker buildx imagetools create --prefer-index=false`: a plain
   manifest stays one and keeps its digest; an index is copied). A tag image that exists with
   another digest stops the run, and one with the same digest is kept.
6. Reads each tag image again and compares the digest.
7. Creates the git tag at the commit through the API. An existing tag stops the run.

The images come before the git tag. A run that stops leaves no git tag without images, and the
next run finishes it (step 4). A tag that a workflow pushes with its
own `GITHUB_TOKEN` starts no workflow that runs on a tag push, so the images cannot be left to
one.

## Evidence

The workflow reads these fields of a stage record, and the `head_branch` and `records` of its run:

| Field | Value that counts |
|---|---|
| entry `schema`, record `schema` | `1`; any other value is an error |
| entry `head_branch` | `main` |
| record `env`, `phase` | `preview.runtime`, `post` |
| record `subject` | `sha:<40 hex>` |
| record `units` | contains `app:<app>@<same 40 hex>` |
| record `verdict`, `finished_at` | `pass` or `fail`; the newest `finished_at` of a commit wins |

An unreadable ledger, an unknown `schema`, an entry without `head_branch` or `records`, or a
record that misses a field makes the run red (exit 3). It is never read as "no verdict". A
ledger with no Preview record of the app in the window gives a warning: check the name in `app`.
A malformed record of any app also makes every caller red until it leaves the window; that is
the price of failing closed. A newer failing record of the same commit that the ledger does not
hold yet cannot be seen: a Preview recheck after a pass needs the ledger to be fresh. `infra2` owns the record (`common/deploy/stage_record.py`).

## Call it

```yaml
name: Release tag
on:
  workflow_run:
    workflows: ["CI"]
    types: [completed]
    branches: [main]
  workflow_dispatch:
    inputs:
      bump: {type: choice, options: [patch, minor, major], default: patch}
      dry_run: {type: boolean, default: false}
jobs:
  tag:
    permissions: {contents: write, packages: write, actions: read}
    uses: wangzitian0/infra2-sdk/.github/workflows/app-release-tag.yml@<an SDK tag that holds this file>
    with:
      images: '["ghcr.io/<owner>/<image>"]'
      source_tag_prefix: "sha-"            # "" when CI tags the image with the 7-hex only
      evidence: ci                         # or "ledger" with app: <app-name>
      ci_workflow: ci.yml                  # optional workflow file or name filter
      bump: ${{ inputs.bump || 'patch' }}
      dry_run: ${{ inputs.dry_run || false }}
```

Pin the workflow to an SDK tag: the script is read from the same commit (`job.workflow_sha`).
The job runs for `schedule`, `workflow_dispatch`, or `push` on `main`, or for a successful
`workflow_run` on `main`.
`app_release_tag.py` exits 0 (done, a dry run, or nothing to tag), 1 (a step failed), 2 (a wrong
argument, for example an image outside `ghcr.io`) or 3 (the evidence cannot be read). A new Preview verdict reaches the ledger
within minutes only after `wangzitian0/infra2#2550`; before that, the harvest of the ledger runs
every 4 hours.

## A run that stays red

The run stops, and the next run stops the same way, until the cause is gone. None of these cases
tags a wrong commit.

| Message | Cause | What to do |
|---|---|---|
| `... exist with digests that no commit waiting for a tag has` | A stopped run renamed the images of a commit that does not wait any more: its newest record turned red, CI pushed its `sha-` image again, or a person tagged a lower version by hand | Cut the tag by hand: tag the commit whose source image has the digest of `vX.Y.Z` (`docker buildx imagetools inspect <image>:vX.Y.Z` and `<image>:<source prefix><7 hex>`), then the next run takes the next version. When no commit has that digest any more (CI pushed a `sha-` image again, or the registry answered another digest after a rename), delete the package version that carries `vX.Y.Z`, after you look at its other tags: a rename keeps the digest, so `vX.Y.Z` and the `sha-` source image usually share one version, and the delete removes both. A version that carries only `vX.Y.Z` is safe to delete |
| `... is not in the registry` | CI has not pushed the source image of the chosen commit yet | Nothing: it clears when CI pushes it |
| `create tag vX.Y.Z at <sha>: HTTP 403` (`workflows` permission) | GitHub asks for the `workflows` permission to create the tag when the commit's `.github/workflows` differs from `main` tip, and the token of an Actions run cannot hold it (#445, #455). The images already carry `vX.Y.Z` | Automatic since #455: the run skips that commit and version (leaving `vX.Y.Z` image tags untouched), records them in stdout and `GITHUB_STEP_SUMMARY`, and tries the next free patch version on the remaining eligible commits newest-first (or exits 0 with `action: none` if none can be tagged). A person may still create `vX.Y.Z` at `<sha>` manually if wanted. Any other HTTP 403 (without `workflows` in `X-Accepted-Github-Permissions`) still fails the run |
| `vX.Y.Z exists in the repository now` | A person or another run cut that tag after this run started | Nothing: the next run takes the next version. If the images of `vX.Y.Z` belong to another commit, tag that commit by hand as above |
| `... reads ... after the rename` | The registry answered another digest after the rename | Look at the `imagetools` output of the run, then delete that version as in the first row (it usually carries only `vX.Y.Z`). The next run renames again |
| exit 3, the ledger cannot be read | The clone of the ledger failed or timed out | Nothing: the next run reads it again |
| exit 3, an unknown `schema` or a missing field | `infra2` changed the record | Re-pin the workflow to an SDK tag that reads the new schema |
| exit 3, `cannot read ...`, `no entry under ...` or a record row without a `record` object | An entry of the ledger is corrupt, or the window of two months holds no entry | Repair the entry on the `delivery-ledger` branch of `infra2` (open an issue there); a re-pin does not help |

A dry run reads no registry, so it names the newest commit where a real run would first finish a
stopped one.

## Not covered

- The first tag of an App (no release tag on `main`) is cut by hand; until it exists,
  `app_release_tag.py` exits 0 with `action: none` and a summary explaining the skip.
- A hotfix or an older line: the workflow tags `main` only.
- The `bump` of a minor or major version still needs a green Preview record.
