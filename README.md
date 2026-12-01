# ci-quality-gate

A CI quality gate built twice: as a **GitLab CI** pipeline and as a **GitHub Actions** workflow, running the same
checks on a small Python library. Every push first checks that the servers the pipeline depends on can be reached,
then runs lint, the tests on several Python versions and the Terraform checks; any failure turns the pipeline red.

## The GitLab pipeline (`.gitlab-ci.yml`)

```
preflight              lint             test                               infra
DNS, ping, TCP port    ruff  ───────►   pytest [3.11, shard 1 of 2]  ───►  terraform-validate
+ Vault health  ────►                   pytest [3.11, shard 2 of 2]        (fmt -check, init -backend=false, validate)
                                        pytest [3.12, shard 1 of 2]
                                        pytest [3.12, shard 2 of 2]
                                        └─ 4 JUnit reports → one Tests tab
```

- **Preflight first:** `preflight.py` checks every server the pipeline needs (see below). If one can't be reached,
  the pipeline stops there with the reason, before any test runs.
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
| Order | stages: preflight → lint → test → infra | `preflight` first; then `lint`, `test` and `terraform` in parallel; `test-report` after `test` |
| Vault for the preflight check | `services:` (reached as host `vault`) | `services:` (reached as `localhost:8200`) |
| ping in preflight | not installed in `python:*-slim`: reported, not required | ICMP is blocked to the internet: reported, not required |
| Python versions × shards | 3.11, 3.12 × 2 shards with `parallel: matrix` (4 jobs) | 3.11, 3.12, 3.13 × 2 shards with `strategy: matrix` (6 jobs) |
| Inside each test job | `pytest -n auto` (xdist) | `pytest -n auto` (xdist) |
| Runs in | a container per job (`image:`) | a VM per job (`runs-on: ubuntu-latest`) |
| Test results | JUnit reports combined in the Tests tab | `test-report` combines the shards' JUnit reports into a table on the run page and fails if any test didn't run on every Python version |
| Dependency cache | `cache:` | none yet |
| Terraform | the `hashicorp/terraform` image | a pinned version installed in a shell step |

## Preflight: check the servers before depending on them

Tests that need an unreliable server (a password server, Vault, a package index) fail on the network, not on the
product, and that looks like 200 red tests. `preflight.py` checks the server first and stops the pipeline with the
reason:

| Check | Like | A failure usually means |
|---|---|---|
| DNS | `nslookup` | wrong name or a DNS problem; the other checks are skipped, since there's no address |
| ping | `ping` | host down, or ICMP blocked: `--ping-optional` reports it without stopping |
| TCP port | `telnet host port` | **refused**: the host is up but the service isn't listening; **timed out**: a firewall or the network |
| Vault health | `GET /v1/sys/health` | the port is open but Vault can't serve secrets, e.g. **sealed** (HTTP 503) |

Each check is tried 3 times, 2 seconds apart, so one dropped packet doesn't stop a pipeline (an optional ping is
tried once: it can only warn). Exit code 0 lets the
pipeline continue; 1 stops it. It uses only the standard library, so it runs before `pip install`.

```
Preflight checks for localhost:8201
  PASS  DNS (nslookup)       127.0.0.1, ::1
  PASS  ping                 3 packets transmitted, 3 packets received, 0.0% packet loss
  PASS  TCP 8201 (telnet)    port 8201 open (3 ms)
  FAIL  Vault health         HTTP 503: SEALED (failed 3 times)

Stopping the job: Vault health failed. The tests would fail on infrastructure, not on the product, so they were not run.
```

In CI it checks the package index and the Terraform servers the pipeline downloads from, and a throwaway Vault in
dev mode, run as a service container. That Vault is a stand-in: it holds no secrets, and only its health is
checked.

## Running tests in parallel: what to watch for

The 27 tests here finish in under a second, so sharding doesn't save time in this repo. It shows the setup that pays
off when a suite takes 30 minutes or more.

- **Balance by run time, not by test count.** One slow shard holds up the whole stage. Rerun
  `pytest --store-durations` when tests change. A test that isn't in `.test_durations` yet is counted at the
  average time. Here the split is 24 tests and 3 tests: the 3 that start a local HTTP server are the slowest, so
  they get a shard to themselves.
- **Every shard pays the setup cost again** (install, image pull), so more shards isn't always faster. Caching
  dependencies (the GitLab pipeline's pip cache) keeps that cost down.
- **Shards must not share state.** Parallel tests that write to the same database or account become flaky. These
  tests are pure functions, so nothing is shared.
- **Check that nothing was skipped.** On GitHub, `test-report` fails if the shards together didn't run every test
  on every Python version.

## What's tested

- `cidr_utils.py`: three IP/CIDR helpers (`ip_in_cidr`, `cidrs_overlap`, `num_usable_hosts`), standard library only.
- `test_cidr_utils.py`: 12 pytest cases. No network or services, so they run the same on a laptop and in CI.
- `preflight.py`: the server checks above. `test_preflight.py`: 15 cases using local sockets and a fake Vault
  that answers with any status code, so they need no outside network either.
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

# check a server before depending on it
python3 preflight.py --host pypi.org --port 443
python3 preflight.py --host vault.example.internal --port 8200 --vault-health https://vault.example.internal:8200

cd terraform
terraform init && terraform fmt -check && terraform validate   # what CI checks
terraform apply   # create a uniquely named test environment manifest
terraform destroy # remove it
```

`confluence-howto.md` is a step-by-step guide to setting up the GitHub Actions workflow.
