# Contributing Guide

We would love for you to contribute to this project and help make it even better than it is today! 💎

As a contributor, here are the guidelines we would like you to follow:
 - [Code of Conduct](https://github.com/permitio/opal/blob/master/CODE_OF_CONDUCT.md)
 - [Question or Problem?](#question)
 - [Issues and Bugs](#issue)
 - [Feature Requests](#feature)
 - [Development Guidelines](#development)

## <a name="question"></a> Got a Question or Problem?
Come talk to us about OPAL, or authorization in general - we would love to hear from you ❤️

You can:
- Raise questions in our [GitHub discussions](https://github.com/permitio/opal/discussions)
- Report issues and ask for features in [GitHub issues](https://github.com/permitio/opal/issues)
- Follow us on [Twitter](https://twitter.com/opal_ac) to get the latest OPAL updates
- Join our [Slack community](https://io.permit.io/slack) to chat about authorization, open-source, realtime communication, tech or anything else! We are super available on Slack ;)

If you are using our project, please consider giving us a ⭐️
</br>
</br>

[![Join our Slack](https://i.ibb.co/wzrGHQL/Group-749.png)](https://bit.ly/opal-slack)</br> [![Follow us on Twitter](https://i.ibb.co/k4x55Lr/Group-750.png)](https://twitter.com/opal_ac)

### <a name="issue"></a> Found a Bug?
If you find a bug in the source code, you can help us by [submitting an issue](https://github.com/permitio/opal/issues) or even better, you can [submit a Pull Request](#submit-pr) with a fix.

Before you submit an issue, please search the issue tracker; maybe an issue for your problem already exists, and the discussion might inform you of workarounds readily available.

We want to fix all the issues as soon as possible, but before fixing a bug, we need to reproduce and confirm it.
In order to reproduce bugs, we require that you provide:
- Full logs of OPAL server and OPAL client
- Your configuration for OPAL server and OPAL client
  - i.e.: Docker Compose, Kubernetes YAMLs, environment variables, etc.
  - Redact any secrets/tokens/API keys in your config

### <a name="feature"></a> Missing a Feature?
You can *request* a new feature by [submitting an issue](https://github.com/permitio/opal/issues) to our GitHub Repository.
Please provide as much detail and context as possible, along with examples or references to similar features, as this will help us understand your request better.

We encourage you to contribute to OPAL by submitting a [Pull Request](#submit-pr) with your feature implementation and are happy to guide you through the process.

Custom Fetch Providers are a great way to extend OPAL, and we would love to see your implementation of a new fetch provider!
To get started, you can check out the tutorial on how to [Write Your Own Fetch Provider](https://opal.ac/tutorials/write_your_own_fetch_provider).

We are always looking to improve OPAL and would love to hear your ideas!

### <a name="submit-pr"></a> Submitting a Pull Request (PR)

Pull requests are welcome! 🙏

Please follow these guidelines:

1. **Create an Issue**: Open a [GitHub Issue](https://github.com/permitio/opal/issues) for your feature or bug fix.
2. **Fork & Branch**: Fork this repository and create a new branch based on `master`. Name your branch descriptively (e.g., `fix/issue-123`, `feature/new-fetch-provider`).
3. **Write Tests**: If your changes affect functionality, include tests.
4. **Update Documentation**: Ensure any new features or configurations are documented.
5. **Check Quality**: Run all tests and linters:
    ```bash
    uv run --locked pytest
    prek run --all-files
    ```
6. **Submit PR**: Open a pull request, linking to the issue and explaining your changes clearly.

Mutation testing of a PR's changed lines runs when the PR has the `mutation` label, which a maintainer can add; a weekly run covers the whole code base and only reports.

We aim to review all PRs promptly. After you submit a PR, here’s what you can expect:
1. **Initial Review:** A maintainer will review your PR within a few days. If there are any issues, they will provide feedback.
2. **Feedback:** If changes are needed, please make the necessary updates and push them to your branch. The PR will be updated automatically.
3. **Approval:** Once your PR is approved, it will be merged into the main branch.
4. **Release:** Your changes will be included in the next release of OPAL. We will update the changelog and release notes accordingly.
5. **Announcement:** We will announce your contribution in our community channels and give you a shoutout! 🎉

### Contributor Checklist

Before submitting your contribution, ensure the following:

- [ ] Issue created and linked in the PR
- [ ] Branch created from `master` and appropriately named
- [ ] Tests written and passing
- [ ] Documentation updated (if applicable)
- [ ] Code formatted and linted
- [ ] Changes thoroughly explained in the PR description

## <a name="development"></a> Development Guidelines

We are excited to have you onboard as a contributor to OPAL! 🎉

### Setting up Your Development Environment

#### Prerequisites
- [Python 3.14](https://www.python.org/downloads/)
- [Docker](https://docs.docker.com/get-docker/)
- [OPA](https://www.openpolicyagent.org/docs/latest/#running-opa)

1. Fork the repository and clone it to your local machine.
2. Install [uv](https://docs.astral.sh/uv/) 0.13.4 or later, then install the dependencies from the
   lock file. uv creates `.venv` and runs Python 3.14:
    ```bash
    uv sync --locked
    ```
   Run commands in that environment with `uv run --locked <command>`, for example
   `uv run --locked pytest`.
3. Install [prek](https://prek.j178.dev) 0.5.5 or later, which runs the hooks in
   `.pre-commit-config.yaml`, and install the hooks:
    ```bash
    prek install
    ```
   It installs two Git hooks: pre-commit, which checks the staged files, and commit-msg, which
   refuses a commit message with a Claude Code session link (`claude.ai/code`).

### Running OPAL Servers and Clients

You can run the OPAL server and client locally using the OPAL CLI or using uvicorn directly.
### Configuring OPAL
Configure OPAL by setting environment variables:
```bash
export OPAL_POLICY_REPO_URL=https://github.com/permitio/opal-example-policy-repo
export OPAL_DATA_CONFIG_SOURCES='{"config":{"entries":[{"url":"http://localhost:7002/policy-data","topics":["policy_data"],"dst_path":"/static"}]}}'
export OPAL_SERVER_URL=http://localhost:7002
# Local use only: without keys (OPAL_AUTH_PUBLIC_KEY), the server and the client start
# only with authentication turned off.
export OPAL_AUTH_DISABLED=true
# The data source above is on localhost, which the client refuses by default; its policy
# store stays refused.
export OPAL_DATA_UPDATE_ALLOW_LOCAL_ADDRESSES=true
```

More information about the available configurations can be found in the [OPAL documentation](https://opal.ac/getting-started/configuration).

#### Using OPAL CLI
```bash
uv run --locked opal-server run
uv run --locked opal-client run
```

#### Using uvicorn
```bash
uv run --locked uvicorn opal_server.main:app --reload
uv run --locked uvicorn opal_client.main:app --reload
```

### Building the Docker Images

You can build the Docker images for the OPAL server and client using the following commands:
```bash
docker build -t permitio/opal-server --target server -f docker/Dockerfile .
docker build -t permitio/opal-client --target client -f docker/Dockerfile .  # with inline OPA engine
docker build -t permitio/opal-client-cedar --target client-cedar -f docker/Dockerfile .  # with inline cedar agent engine
docker build -t permitio/opal-client-standalone --target client-standalone -f docker/Dockerfile .  # without inline engine
```

The images install their Python packages from `uv.lock`: their Dockerfile exports the `image`
dependency group with the pinned uv at build time, with every file's hash. After you change a
dependency in `pyproject.toml`, regenerate the lock from the repository root, and `uv lock --check`
fails until it is current:
```bash
uv lock
prek run --all-files
```

### Taking an Urgent Security Fix

uv resolves only releases that are at least 7 days old (`exclude-newer` in the root
`pyproject.toml`), and CI holds a pull request to the same: `.github/scripts/lock_age.py` fails it
when a file it adds to `uv.lock`, of a new release or of one the lock already holds, was uploaded
within the cooldown, however the lock was written. To take a security fix sooner, give its package
a later limit there: a time just after the fix was uploaded to PyPI, so that no later release comes
with it:
```toml
[tool.uv]
exclude-newer = "7 days"
exclude-newer-package = { some-package = "2026-01-31T12:00:00Z" }
```
If a `pyproject.toml` pins the package or sets its lowest version, raise that too. Then update the
lock, and commit it with the `pyproject.toml`:
```bash
uv lock --upgrade-package some-package
```
Once the release is 7 days old, remove the entry, which holds back the package's later releases, and
run `uv lock` again.

The docs site has the same limit for pnpm: list the fix's exact version (`some-package@1.2.3`)
under `minimumReleaseAgeExclude` in `documentation/pnpm-workspace.yaml`.

### Running the Documentation Locally

When contributing to the documentation, you can run the documentation locally and preview your changes live.

#### Prerequisites
- [Node.js](https://nodejs.org/en/download/)

#### Setting Up
1. Navigate to the `documentation` directory:
    ```bash
    cd documentation
    ```
2. Enable [Corepack](https://nodejs.org/api/corepack.html) (provides the pinned pnpm version) and install the dependencies:
    ```bash
    corepack enable
    pnpm install
    ```

#### Running the Documentation Live

You can run the documentation live using the following command:
```bash
pnpm start
```

### Linting and Formatting

You can run the linting and formatting checks using the following command:
```bash
prek run --all-files
```

### Running the Tests

You can run the tests using the following command:
```bash
uv run --locked pytest
```

The unit tests of the workflow scripts in `.github/scripts` run with their own settings:
```bash
uv run --locked pytest -c .github/scripts/tests/pytest.ini .github/scripts/tests
```

The files in `api-snapshots/` list what outside code can import and call in the three packages, and one of these tests fails when a change to the code is not in them. This command rewrites them:
```bash
uv run --locked python .github/scripts/api_snapshot.py --write
```
A line that your PR removes or changes there can break code that uses the packages, so it needs an entry in the release notes, `documentation/docs/release-updates.mdx`.

### Running E2E Tests

The E2E tests run OPAL Server and Client in a docker-compose environment and test the core features of OPAL.
They are external to the OPAL packages and are located in the `app-tests` directory.

Read more about how to run the E2E tests in the [app-tests README](app-tests/README.md).

### Slack Messages

Four workflows post to Permit's own Slack channels with the action [`permitio/actions/slack-notify`](https://github.com/permitio/actions/tree/main/slack-notify), which words each message and decides whether there is something to post:

- `tests.yml`: the CI check did not pass on `master`.
- `on_release.yml`: a release is out, or did not finish.
- `rebuild_images.yml`: an image rebuild failed or was cancelled.
- `security.yml`: the result of each security scan, and the weekly digest.

To change a text, change the `config` of the step; the action's README lists its options. The findings, counts and states come from `.github/scripts/scan-facts.sh` and `.github/scripts/digest-facts.sh`.

To try a message without posting it, copy the step with `dry-run: true` into a workflow that runs on your pull request, and remove it before the merge. The step fails when Slack would not take the message, and its output `payload` is the message as JSON. Do not print the payload of a security message: it holds every finding, and the logs are public.

The last step of each job that posts uses `curl` when the action did not start. Slack reads its text as it is, so never add a tag, a branch or other outside text to it.

### Release Process

A release is a GitHub release that a maintainer publishes with a tag. The tag is the version:
`0.8.0` for a final release, or a tag with a pre-release identifier such as `0.8.0-rc1`, which
must be marked as a pre-release on GitHub. The tag and the release's pre-release flag must agree,
or the workflow stops before it builds anything. A release tag starts with a digit: the workflow
stops at any other tag, such as `v0.8.0`, and the environments that publish to Docker Hub and PyPI
accept a run only from such a tag (and, for the weekly image rebuild, from `master`).

The `on_release.yml` workflow then:
1. Sets the version in each package's `pyproject.toml` (and in the `opal-common` pin of
   `opal-client` and `opal-server`), and builds the sdists and wheels of `opal-common`,
   `opal-client` and `opal-server` with `uv build`.
2. Builds the images for `linux/amd64` and `linux/arm64`, gates them on Trivy and Grype, and
   tests them.
3. Waits for a person from R&D or a maintainer to approve the release (the `release`
   environment). Nothing is published before that approval.
4. Publishes the images to Docker Hub and the packages to PyPI, then verifies the published
   digests and the bytes of each package file PyPI serves, moves the images' `latest` tag when
   this is the latest final release, and attests the images and the package files.

When a job fails, use "Re-run failed jobs" within 14 days: it publishes the same builds. "Re-run
all jobs" builds new ones, and stops at a version that is already published: release a new version
instead.

The workflow's dry run on a pull request builds and tests the same artifacts under a
`0.0.0-dev<run number>` version, and publishes nothing. The workflow runs on every pull request, and
builds only when the pull request changes a file that the release reads: `RELEASE_PATHS` in
`.github/scripts/release-paths-changed.sh` lists them, any script of `.github/scripts` among them.
Its check, `Release dry run`, reports either way: it passes when everything was built and tested, or
when nothing had to be. When you add a file that the release reads, add it to that list.

Before a release, move the pins that Dependabot does not, each to a release at least 7 days old:
- the tools of `.github/binaries.lock` (gitleaks, OPA, prek, Trivy, TruffleHog and uv), which the
  weekly security digest lists when a newer release can be taken: GitHub does not let Dependabot
  change a file under `.github/` other than a workflow;
- the Dockerfile frontend, the `# syntax=` line of `docker/Dockerfile` and of
  `.github/rebuild/Dockerfile`, the same in both, which Dependabot does not read;
- BuildKit, binfmt and the SBOM scanner of the image builds, by version and digest in
  `on_release.yml`, `rebuild_images.yml`, `tests.yml` and `e2e-github.yml`;
- the OPA image of `docker/Dockerfile` (`opa_tag` and `opa_digest`) and the Redis service image of
  `tests.yml`, which follows `app-tests/docker-compose-redis.yml`;
- in `uv.lock`, the packages that a `pyproject.toml` names with extras, such as `uvicorn[standard]`,
  `pydantic[email]` and `pyjwt[crypto]`: run `uv lock --upgrade-package <name>` for each, without the
  extras. Dependabot finds no current version for such a package, and can leave it out of its
  updates without a word
  ([dependabot-core#16431](https://github.com/dependabot/dependabot-core/issues/16431)).

The workflow tests fail when two of these that must match do not.

---

We’re excited to see your contributions and will do our best to support you through the process! 👏
