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
      # `always()` runs the job after a red one, so the job itself must fail then.
      - if: >-
          contains(needs.*.result, 'failure') || contains(needs.*.result, 'cancelled')
          || contains(needs.*.result, 'skipped')
        run: exit 1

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
      verified: ${{ needs.images.outputs.verified }}
```

## `app-images-verify.yml`

| Input | Default | What it is |
|---|---|---|
| `images` | required | JSON object from a compose service **with a `build`** to its lowercase `ghcr.io` repository. Each one is built and tagged `<repository>:<sha7>` |
| `compose_file` | `docker-compose.yml` | Builds and runs the images |
| `override_file` | none | Added for the run only, for example to stub the model. The build does not read it, and setting it disables automatic `compose.override.yaml` loading |
| `start_command` | required | Starts the stack and returns only when it is healthy |
| `journey_command` | required | Runs the journeys and writes a JUnit report to `$JOURNEY_JUNIT` |
| `publish` | `false` | Keeps the verified images for `app-images-publish.yml`. Without it this workflow writes the report |
| `write_cache` | `false` | Writes `<repository>:buildcache` for later builds |

Output `verified`: a JSON record of the commit, the test counts and the ID of each image, empty
when nothing was verified.

The steps of the journey job are: the setup action of the App, login, build, logout, start,
journeys, record.

- **Toolchain.** When the App has `.github/actions/app-images-setup/action.yml`, the job runs it
  before the build: install a language, dependencies, a browser, or make a build input.
- **Compose.** `COMPOSE_FILE` names the compose file, the override and a file that sets the
  `image` of each service of `images`, so a plain `docker compose up` runs the images of this
  commit. A command that passes `-f` leaves them out. Matching Docker Compose, a sibling
  `compose.override.yaml` is auto-loaded by both `plan` and `build` only when `compose_file` uses a
  default Compose filename (`compose.yaml`, `compose.yml`, `docker-compose.yaml`, or
  `docker-compose.yml`) and `override_file` is unset; non-default compose files (such as
  `compose.prod.yaml`) ignore `compose.override.yaml`, and passing `override_file` applies that
  file to the run only. `SERVICE_VERSION` (`<sha7>`) and
  `GIT_COMMIT_SHA` are set for interpolation, in the build too: declare the build argument in
  the compose file when the image needs it. A service of the override that reuses an image
  names it with these variables. Use `--no-build`, so the journeys meet the images that were
  built.
- **Verification.** The build step records the ID of each image. The output `verified` is set
  only when the journey command exits 0; its JUnit report has at least one passed test and no
  failure or error (no tests, or only skipped tests, verify nothing); each tag still has the
  ID of the build; and, for each service of `images`, a container of that service runs that ID,
  or ran it and exited 0. So the journeys leave the containers in place, and the compose files
  load with the variables of the job, not only with those of `start_command`
  (`docker compose ps` reads them).
- **An image that only a job uses** (a migration, a worker batch) needs a container too: give
  it a service that `start_command` runs to exit 0, with `docker compose up <service>` or
  `docker compose run` without `--rm`. That proves that the image starts, not what the job
  does: the journeys or the App's own checks prove that. An image that no service of the
  stack runs cannot be verified: leave it out of `images`.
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
| `verified` | `needs.<verify call>.outputs.verified` |

It checks out no file of the App. It pushes only `<repository>:<sha7>` of `images`, only when
`verified` is of this commit and each loaded image has the ID in it, and checks each image
before the first push. The IDs travel as a job output, because another job of the run can
overwrite an artifact: the tarball only carries the images. A tag that the registry holds is not pushed again and
is reported as such; a registry read that fails is an error, not an absent tag
(`scripts/registry_tag_digest.sh`). A push that fails is sent again, three times at most,
because GHCR can answer `unknown blob` to the first push of a new package; the tag is read
again before each, so a tag that exists is never written over. The run fails when
the verdict passed and nothing was verified.

## The report

The job summary and the artifact `image-report` (`report.md`, `verification.json`,
`publication.json`) say what was verified, how many journeys passed and were skipped, and what
was published with which digest, or why nothing was. After a partial push it names each image
that was not published or not confirmed.

## Limits

- Images on `ghcr.io` only, pushed with the token of the run; `linux/amd64` of the runner; no
  provenance or SBOM attestation.
- One verify call and one publish call in a run: the artifact names are fixed.
- The journey job gets no secret. Its stack uses literal test values.
