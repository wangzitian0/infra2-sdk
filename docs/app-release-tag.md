# App release tag

An App cuts its own release tag `vX.Y.Z` from the green Preview verdict of `wangzitian0/infra2`
(`#423`). The reusable workflow `.github/workflows/app-release-tag.yml` runs
`scripts/app_release_tag.py` in the checkout of the App. It adds no Python name to the SDK.

## What it does

1. Finds the highest release tag on `origin/main` and takes the commits of `main` after it.
2. Reads the ledger of `infra2` (the branch `delivery-ledger`, folder `runs/deploy`, this month
   and the month before; a depth-1 `git clone`, no token) and keeps, for each commit, the newest
   Preview record of a run on `main`.
3. Picks the newest commit that has no tag and whose newest record of its own has `verdict`
   `pass`. A record of a later commit never covers an earlier one. No such commit: it exits 0 and
   writes nothing.
4. Reads the source image `<source_tag_prefix><7 hex of the commit>` of every image. A missing
   one stops the run.
5. Gives each image the tag image (`docker buildx imagetools create`). A tag image that exists
   with another digest stops the run, and one with the same digest is kept.
6. Reads each tag image again and compares the digest.
7. Creates the git tag at the commit through the API. An existing tag stops the run.

The images come before the git tag. A run that stops leaves no git tag without images, and the
next run computes the same version and the same digests. A tag that a workflow pushes with its
own `GITHUB_TOKEN` starts no workflow that runs on a tag push, so the images cannot be left to
one.

## Evidence

The workflow reads six fields of a stage record and the `head_branch` of its run:

| Field | Value that counts |
|---|---|
| entry `schema`, record `schema` | `1`; any other value is an error |
| entry `head_branch` | `main` |
| record `env`, `phase` | `preview.runtime`, `post` |
| record `subject` | `sha:<40 hex>` |
| record `units` | contains `app:<app>@<same 40 hex>` |
| record `verdict`, `finished_at` | `pass` or `fail`; the newest `finished_at` of a commit wins |

An unreadable ledger, an unknown `schema` or a record that misses a field makes the run red
(exit 2). It is never read as "no verdict". `infra2` owns the record (`common/deploy/stage_record.py`).

## Call it

```yaml
name: Release tag
on:
  schedule:
    - cron: "*/15 * * * *"
  workflow_dispatch:
    inputs:
      bump: {type: choice, options: [patch, minor, major], default: patch}
      dry_run: {type: boolean, default: false}
jobs:
  tag:
    permissions: {contents: write, packages: write}
    uses: wangzitian0/infra2-sdk/.github/workflows/app-release-tag.yml@v4.17.0
    with:
      app: truealpha                       # the unit name in the Preview record
      images: '["ghcr.io/<owner>/<image>"]'
      source_tag_prefix: "sha-"            # "" when CI tags the image with the 7-hex only
      bump: ${{ inputs.bump || 'patch' }}
      dry_run: ${{ inputs.dry_run || false }}
```

Pin the workflow to an SDK tag: the script is read from the same commit (`job.workflow_sha`).
The job runs only when the caller runs on `main`. A new Preview verdict reaches the ledger
within minutes only after `wangzitian0/infra2#2550`; before that, the harvest of the ledger runs
every 4 hours.

## Not covered

- The first tag of an App (no release tag on `main`) is cut by hand.
- A hotfix or an older line: the workflow tags `main` only.
- The `bump` of a minor or major version still needs a green Preview record.
