# ci-quality-gate

A CI quality gate built twice: as a **GitLab CI** pipeline and as a **GitHub Actions** workflow, running the same
checks on a small Python library. Every push runs lint, the tests on several Python versions and the Terraform checks;
any failure turns the pipeline red.

## The GitLab pipeline (`.gitlab-ci.yml`)

```
lint             test                               infra
ruff  ───────►   pytest [3.11, shard 1 of 2]  ───►  terraform-validate
                 pytest [3.11, shard 2 of 2]        (fmt -check, init -backend=false, validate)
                 pytest [3.12, shard 1 of 2]
                 pytest [3.12, shard 2 of 2]
                 └─ 4 JUnit reports → one Tests tab
```

- **Stages run in order; jobs in a stage run in parallel.** If a stage fails, the later ones don't start.
- **`parallel: matrix`** runs the test job once per Python version × shard: four jobs at the same time.
- **Sharding** (`pytest-split`): each shard runs only its share of the tests. `--splits 2 --group $SHARD` picks the
  share, and `--splitting-algorithm least_duration` balances the shards by the run times stored in
  `.test_durations`, because the slowest shard decides when the stage finishes.
- **pytest-xdist** (`-n auto`): inside each job, the shard's tests are spread over the CPU cores.
- **JUnit report:** `pytest --junitxml` plus `artifacts: reports: junit`. GitLab shows each test's result in the
  pipeline's **Tests** tab and in merge requests, so you don't read logs to find a failure. `when: always` keeps
  the report when tests fail, which is when it's needed.
- **pip cache:** `PIP_CACHE_DIR` inside the project, cached per job image, so later pipelines don't download
  every package again.
- Each job starts in a fresh container (`image:`), so nothing leaks from one job to the next.

**Seen working:** a test broken on purpose made both `pytest` jobs fail; `ruff` passed and `terraform-validate` was
skipped, because the stage before it failed. After the fix the pipeline is green: 24 test results (12 tests × 2
Python versions), all passed.

## The same gate in GitHub Actions (`.github/workflows/ci.yml`)

| | GitLab CI | GitHub Actions |
|---|---|---|
| File | `.gitlab-ci.yml` | `.github/workflows/ci.yml` |
| Order | stages: lint → test → infra | `lint`, `test` and `terraform` in parallel; `test-report` after `test` |
| Python versions × shards | 3.11, 3.12 × 2 shards with `parallel: matrix` (4 jobs) | 3.11, 3.12, 3.13 × 2 shards with `strategy: matrix` (6 jobs) |
| Inside each test job | `pytest -n auto` (xdist) | `pytest -n auto` (xdist) |
| Runs in | a container per job (`image:`) | a VM per job (`runs-on: ubuntu-latest`) |
| Test results | JUnit reports combined in the Tests tab | `test-report` combines the shards' JUnit reports into a table on the run page and fails if any test didn't run on every Python version |
| Dependency cache | `cache:` | none yet |
| Terraform | the `hashicorp/terraform` image | a pinned version installed in a shell step |

## Running tests in parallel: what to watch for

The 12 tests here finish in under a second, so sharding doesn't save time in this repo. It shows the setup that pays
off when a suite takes 30 minutes or more.

- **Balance by run time, not by test count.** One slow shard holds up the whole stage. Rerun
  `pytest --store-durations` when tests change. A test that isn't in `.test_durations` yet is counted at the
  average time.
- **Every shard pays the setup cost again** (install, image pull), so more shards isn't always faster. Caching
  dependencies (the GitLab pipeline's pip cache) keeps that cost down.
- **Shards must not share state.** Parallel tests that write to the same database or account become flaky. These
  tests are pure functions, so nothing is shared.
- **Check that nothing was skipped.** On GitHub, `test-report` fails if the shards together didn't run every test
  on every Python version.

## What's tested

- `cidr_utils.py`: three IP/CIDR helpers (`ip_in_cidr`, `cidrs_overlap`, `num_usable_hosts`), standard library only.
- `test_cidr_utils.py`: 12 pytest cases. No network or services, so they run the same on a laptop and in CI.
- `terraform/`: a reproducible test-environment definition. Each `apply` gets a unique name (e.g. `ci-test-4c6e73b0`)
  and writes an environment manifest. It uses the `random` and `local` providers, so it runs offline with no cloud
  account. CI checks formatting and validity on every change, so broken infrastructure code is caught like broken
  Python.

## Run it locally

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
ruff check .      # lint
pytest -v         # tests
pytest -n auto    # tests, spread over your CPU cores

# what one CI shard runs (shard 1 of 2)
pytest -n auto --splits 2 --group 1 --splitting-algorithm least_duration

# after adding or changing tests: record new run times so the shards stay balanced
pytest --store-durations

cd terraform
terraform init && terraform fmt -check && terraform validate   # what CI checks
terraform apply   # create a uniquely named test environment manifest
terraform destroy # remove it
```

`confluence-howto.md` is a step-by-step guide to setting up the GitHub Actions workflow.
