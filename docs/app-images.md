# App images: build, run the journeys, publish

Two reusable workflows give an App one image path: build the images of its compose file, start
them, run the App's own journeys against them, and publish `:<sha7>` only for images that
passed. The SDK holds the mechanism; the App holds the policy: which images, which compose
files, how to start, which journeys, and which jobs its verdict needs.

**Not here:** the CI verdict of the App, and the release tag of a verified commit
([app-release-tag.md](app-release-tag.md)).

## The caller

```yaml
jobs:
  images:
    permissions:
      contents: read
      packages: write   # for the cache job; the journey job itself gets packages: read
    uses: wangzitian0/infra2-sdk/.github/workflows/app-images-verify.yml@<an SDK tag that holds this file>
    with:
      images: '{"web": "ghcr.io/<owner>/<app>-web"}'
      override_file: docker-compose.e2e.yml
      start_command: bash scripts/start_stack.sh
      journey_command: pytest tests/journeys --junitxml="$JOURNEY_JUNIT"
      publish: ${{ github.ref == 'refs/heads/main' }}
      write_cache: ${{ github.ref == 'refs/heads/main' }}

  verdict:
    needs: [images]     # and every other job that must pass
    if: ${{ always() }}
    runs-on: ubuntu-latest
    steps:
      - run: echo "the App decides here"

  publish:
    needs: [images, verdict]
    if: ${{ !cancelled() && github.ref == 'refs/heads/main' }}   # the same condition as `publish`
    permissions:
      contents: read
      packages: write
    uses: wangzitian0/infra2-sdk/.github/workflows/app-images-publish.yml@<the same SDK tag>
    with:
      images: '{"web": "ghcr.io/<owner>/<app>-web"}'
      verdict: ${{ needs.verdict.result }}
```

## `app-images-verify.yml`

| Input | Default | What it is |
|---|---|---|
| `images` | required | JSON object from a compose service **with a `build`** to its lowercase `ghcr.io` repository. Each one is built and tagged `<repository>:<sha7>` |
| `compose_file` | `docker-compose.yml` | Builds and runs the images |
| `override_file` | none | Added for the run only, for example to stub the model. The build does not read it |
| `start_command` | required | Starts the stack and returns only when it is healthy |
| `journey_command` | required | Runs the journeys and writes a JUnit report to `$JOURNEY_JUNIT` |
| `publish` | `false` | Keeps the verified images for `app-images-publish.yml`. Without it this workflow writes the report |
| `write_cache` | `false` | Writes `<repository>:buildcache` for later builds |

The steps of the journey job are: the setup action of the App, login, build, logout, start,
journeys, record.

- **Toolchain.** When the App has `.github/actions/app-images-setup/action.yml`, the job runs it
  before the build: install a language, dependencies, a browser, or make a build input.
- **Compose.** `COMPOSE_FILE` names the compose file, the override and a file that sets the
  `image` of each service of `images`, so a plain `docker compose up` runs the images of this
  commit. A command that passes `-f` leaves them out. `SERVICE_VERSION` (`<sha7>`) and
  `GIT_COMMIT_SHA` are set for interpolation, in the build too: declare the build argument in
  the compose file when the image needs it. A service of the override that reuses an image
  names it with these variables. Use `--no-build`, so the journeys meet the images that were
  built.
- **Verification.** The image IDs are recorded only when the journey command exits 0 and its
  JUnit report has at least one passed test and no failure or error. No tests, or only skipped
  tests, verify nothing.
- **Evidence.** What the journeys put in `$JOURNEY_ARTIFACTS` (screenshots, traces; the JUnit
  report is there too) is the artifact `journey-artifacts`. A failed job prints
  `docker compose ps` and the logs.
- **Cache.** The build reads `:buildcache`, except on a pull request from a fork. The job `cache`
  writes it, apart from the journeys; it runs no command of the App, and its failure does not
  turn the run red. A build that needs the setup action cannot write the cache, because that
  job does not run it.

## `app-images-publish.yml`

| Input | What it is |
|---|---|
| `images` | The same JSON object as in the verify call |
| `verdict` | The result of the verdict job of the App. Only `success` publishes |

It checks out no file of the App. It pushes only `<repository>:<sha7>` of `images`, only when
the record of the verify job is of this commit and each loaded image has the recorded ID, and
checks each image before the first push. A tag that the registry holds is not pushed again and
is reported as such; a registry read that fails is an error, not an absent tag
(`scripts/registry_tag_digest.sh`). The run fails when the verdict passed and nothing was
verified.

## The report

The job summary and the artifact `image-report` (`report.md`, `verification.json`,
`publication.json`) say what was verified, how many journeys passed and were skipped, and what
was published with which digest, or why nothing was.

## Limits

- Images on `ghcr.io` only, pushed with the token of the run; `linux/amd64` of the runner; no
  provenance or SBOM attestation.
- One verify call and one publish call in a run: the artifact names are fixed.
- The journey job gets no secret. Its stack uses literal test values.
