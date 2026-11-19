# slurmkit Demo Project

This demo project is designed for two use cases:
- run realistic examples on a SLURM cluster
- run local dummy-data demos without submitting real SLURM jobs

The hyperparameter sweep is defined twice: as a Python collection (`experiments/hyperparameter_sweep/collection.py`, collection `demo/sweep-py`) and as a YAML spec plus template (`experiments/hyperparameter_sweep/slurmkit/`). Both produce the same 10 runs.

## Project Structure

```text
demo_project/
├── README.md
├── quickstart.sh
├── setup_dummy_jobs.py
├── utilities/
│   ├── paths.py
│   ├── experiments.py
│   └── slurmkit/
│       ├── ai_callbacks.py
│       └── formatters.py
├── experiments/
│   ├── hyperparameter_sweep/
│   │   ├── collection.py          # Python definition (demo/sweep-py)
│   │   ├── train.py               # writes metrics.json and final_summary.json into --out
│   │   └── slurmkit/              # YAML spec version
│   │       ├── job_spec.yaml
│   │       ├── training.job.j2
│   │       ├── params_logic.py
│   │       └── slurm_logic.py
│   └── model_comparison/
│       ├── evaluate.py
│       └── slurmkit/
│           ├── job_spec.yaml
│           └── training.job.j2
├── .slurmkit/
│   ├── config.yaml
│   ├── collections/
│   └── sync/
├── .jobs/
│   ├── demo/sweep-py/
│   ├── hyperparameter_sweep/
│   └── comparisons/
│       └── model_comparison/
└── results/                       # per-run results of the Python collection
```

## Quick Setup

```bash
cd examples/demo_project
python -m venv .venv
source .venv/bin/activate
pip install -e ../..
```

Initialize config if needed:

```bash
slurmkit init --yes
```

Run the guided quickstart (includes optional notification demos and lets you choose dry-run vs live delivery):

```bash
chmod +x quickstart.sh
./quickstart.sh
```

## Python Collection

`experiments/hyperparameter_sweep/collection.py` defines the sweep with `Collection`, `Run` and `grid`: the same grid, filter and per-run memory as the YAML spec, in one file. Each run calls `train.py --out results/demo/sweep-py/<run_id>`; `train.py` writes `metrics.json` (read by `collections export`) and `final_summary.json` (the `done_when` marker).

Without a cluster:

```bash
slurmkit plan experiments/hyperparameter_sweep/collection.py          # read-only
slurmkit generate experiments/hyperparameter_sweep/collection.py -y   # write scripts to .jobs/demo/sweep-py/
slurmkit submit experiments/hyperparameter_sweep/collection.py --dry-run
```

On a SLURM cluster:

```bash
slurmkit submit experiments/hyperparameter_sweep/collection.py
slurmkit status demo/sweep-py
slurmkit collections show demo/sweep-py --state failed
slurmkit resubmit demo/sweep-py --filter failed --dry-run
slurmkit collections export demo/sweep-py -o sweep.csv
```

Two combinations fail on purpose (`algo_b` + `optimized`, `algo_a` + `large`), so there are failures to inspect. Add a value to one of the lists in `collection.py` and run `plan` again: only the new runs show up as new.

## Webhook Setup (Brief)

To test real notification delivery (without `--dry-run`):

1. Create an incoming webhook URL in your target system (Slack, Discord, or custom endpoint).
2. Export the URL in your shell.
3. Reference it from `.slurmkit/config.yaml` notifications routes.
4. Validate with `slurmkit notify test` (first with `--dry-run`, then without).

Example:

```bash
export DEMO_WEBHOOK_URL="https://example.com/your-webhook"
```

```yaml
notifications:
  routes:
    - name: demo_webhook
      type: webhook
      url: "${DEMO_WEBHOOK_URL}"
      events: [job_failed, collection_failed, collection_completed]
```

## Email Setup (Local SMTP, No Real Provider Needed)

Use a local SMTP server for end-to-end email notification tests:

```bash
pip install aiosmtpd
python -m aiosmtpd -n -l 127.0.0.1:1025
```

In another terminal:

```bash
cd examples/demo_project
source .venv/bin/activate

export TEST_EMAIL_TO="you@example.com"
export TEST_EMAIL_FROM="slurmkit@example.com"
export TEST_SMTP_HOST="127.0.0.1"
export TEST_SMTP_PORT="1025"
```

Add/enable an email route in `.slurmkit/config.yaml`:

```yaml
notifications:
  routes:
    - name: local_email
      type: email
      enabled: true
      events: [test_notification, job_failed, collection_failed, collection_completed]
      to: "${TEST_EMAIL_TO}"
      from: "${TEST_EMAIL_FROM}"
      smtp_host: "${TEST_SMTP_HOST}"
      smtp_port: "${TEST_SMTP_PORT}"
      smtp_starttls: false
      smtp_ssl: false
```

Then verify route resolution and live delivery:

```bash
slurmkit notify test --route local_email --dry-run
slurmkit notify test --route local_email
```

## Local Dummy Setup (No SLURM Required)

Create deterministic dummy collections/logs:

```bash
./setup_dummy_jobs.py --include-non-terminal
slurmkit collections list
slurmkit status fixtures/mixed_30 --no-refresh
slurmkit collections show fixtures/mixed_30 --state failed --no-refresh
slurmkit collections analyze fixtures/mixed_30 --no-refresh
slurmkit collections export fixtures/mixed_30 -o fixtures.csv
```

The fixture job IDs are not real, so use `--no-refresh` (on a machine without SLURM the commands also work without it, after one warning).

## Collection-Specific Notification Overrides (`spec.yaml`)

This demo now includes both override modes:

- `experiments/hyperparameter_sweep/slurmkit/job_spec.yaml` defines a top-level `notifications` block.
  Collections linked to this spec use collection-specific notification config.
- `experiments/model_comparison/slurmkit/job_spec.yaml` intentionally has no `notifications` block.
  Collections linked to this spec fall back to global `.slurmkit/config.yaml`.
  It also demonstrates a nested jobs path via `job_subdir: comparisons/model_comparison`.

Each experiment directory is self-contained: the main entry script lives at the experiment root, and slurmkit-owned files live under `experiments/<name>/slurmkit/`.

The demo is organized into three layers:
- experiment entry scripts under `experiments/<name>/`
- per-experiment slurmkit assets under `experiments/<name>/slurmkit/`
- shared slurmkit integration hooks under `utilities/slurmkit/`

Refresh dummy collections with embedded `generation.spec_path` metadata:

```bash
./setup_dummy_jobs.py --include-non-terminal
export PYTHONPATH="$PWD:$PYTHONPATH"
```

This prepares four hierarchical collection IDs:

- `fixtures/mixed_30`
- `notifications/terminal_failed`
- `notifications/terminal_completed`
- `notifications/in_progress`

Compare behavior:

```bash
# Uses spec override (hyperparameter_sweep spec has notifications.job.ai.enabled=true)
slurmkit notify job --collection notifications/terminal_failed --job-id 991002 --exit-code 1 --dry-run

# Uses global fallback (model_comparison spec has no notifications block)
slurmkit notify job --collection notifications/terminal_completed --job-id 992011 --exit-code 0 --on always --dry-run
```

In dry-run payload preview, compare:
- `ai_status` / `ai_summary`
- output tail length behavior for failed jobs (`output_tail_lines`)

Collection-final behavior follows the same precedence:

```bash
slurmkit notify collection-final --collection notifications/terminal_failed --job-id 991002 --no-refresh --dry-run
slurmkit notify collection-final --collection notifications/terminal_completed --job-id 992011 --no-refresh --dry-run
```

If a collection references a missing/invalid spec, notify prints `[context-warning]` and falls back to global notifications.

Optional: force global AI callback behavior (for collections without spec overrides):

```bash
export PYTHONPATH="$PWD:$PYTHONPATH"
# then in .slurmkit/config.yaml:
# notifications.job.ai.enabled: true
# notifications.collection_final.ai.enabled: true
```

Create generated job-script projects (still no real submission):

```bash
slurmkit plan experiments/hyperparameter_sweep/slurmkit/job_spec.yaml --into generated/hyperparameter_sweep
slurmkit generate experiments/hyperparameter_sweep/slurmkit/job_spec.yaml --into generated/hyperparameter_sweep -y
slurmkit generate experiments/model_comparison/slurmkit/job_spec.yaml --into generated/model_comparison -y
```

Running `generate` again is safe: jobs already in the collection are skipped (`Already in collection (same params, skipped): 10`).

## Command Coverage Matrix

| Command | Demo status in this project | How to demo quickly |
|---|---|---|
| `slurmkit init` | Demoed | `slurmkit init --yes` |
| `slurmkit spec-template` | Demoed | `slurmkit spec-template --python -o /tmp/collection.py` |
| `slurmkit plan` | Demoed | `slurmkit plan experiments/hyperparameter_sweep/collection.py` |
| `slurmkit migrate` | Demoed | `slurmkit migrate` |
| `slurmkit status` | Demoed | `slurmkit status fixtures/mixed_30 --no-refresh` |
| `slurmkit clean outputs` | Partially demoed | Collection-first; works best when tracked outputs exist |
| `slurmkit clean wandb` | Not self-contained | Requires W&B setup/projects |
| `slurmkit generate` | Demoed | Use the `generate` commands above |
| `slurmkit submit` | Demoed (`--dry-run` locally) | `slurmkit submit experiments/hyperparameter_sweep/collection.py --dry-run` |
| `slurmkit resubmit` | Demoed (`--dry-run`/fixture collections) | `slurmkit resubmit fixtures/mixed_30 --filter failed --dry-run` |
| `slurmkit collections list` | Demoed | `slurmkit collections list` |
| `slurmkit collections show` | Demoed | `slurmkit collections show fixtures/mixed_30 --no-refresh` |
| `slurmkit collections analyze` | Demoed | `slurmkit collections analyze fixtures/mixed_30 --no-refresh` |
| `slurmkit collections export` | Demoed | `slurmkit collections export fixtures/mixed_30 -o fixtures.csv` |
| `slurmkit collections refresh` | Partially demoed | Works best with real SLURM job IDs |
| `slurmkit collections delete` | Demoed | `slurmkit collections delete generated/hyperparameter_sweep -y` (scripts and logs are kept) |
| `slurmkit notify test` | Demoed | `slurmkit notify test --dry-run` |
| `slurmkit notify job` | Demoed (dummy context + dry-run) | `slurmkit notify job --collection notifications/terminal_failed --job-id 991002 --exit-code 1 --dry-run` |
| `slurmkit notify collection-final` | Demoed | examples below |
| `slurmkit sync` | Partially demoed | `slurmkit sync`; `--push` needs git remote/workflow |

## Notification Demos (Dummy Data)

Use `setup_dummy_jobs.py` output collections:
- `fixtures/mixed_30`
- `notifications/terminal_failed`
- `notifications/terminal_completed`
- `notifications/in_progress`

### 1) Route sanity check

```bash
slurmkit notify test --dry-run
slurmkit notify test
slurmkit notify test --route local_email --dry-run
slurmkit notify test --route local_email
```

### 2) Job-level notification

```bash
slurmkit notify job --collection notifications/terminal_failed --job-id 991002 --exit-code 1 --dry-run
slurmkit notify job --collection notifications/terminal_completed --job-id 992011 --exit-code 0 --on always --dry-run
```

### 3) Collection-final failed/completed/non-terminal

```bash
slurmkit notify collection-final \
  --collection notifications/terminal_failed \
  --job-id 991002 \
  --no-refresh \
  --dry-run

slurmkit notify collection-final \
  --collection notifications/terminal_completed \
  --job-id 992011 \
  --no-refresh \
  --dry-run

slurmkit notify collection-final \
  --collection notifications/in_progress \
  --job-id 993020 \
  --no-refresh \
  --dry-run
```

### 4) Dedup and force behavior

```bash
slurmkit notify collection-final --collection notifications/terminal_failed --job-id 991002 --no-refresh
slurmkit notify collection-final --collection notifications/terminal_failed --job-id 991002 --no-refresh
slurmkit notify collection-final --collection notifications/terminal_failed --job-id 991002 --no-refresh --force
```

### 5) AI callback demo

```bash
export PYTHONPATH="$PWD:$PYTHONPATH"
# Already enabled by spec override for notifications/terminal_failed
slurmkit notify job --collection notifications/terminal_failed --job-id 991002 --exit-code 1 --dry-run

# Also enabled by spec override for notifications/terminal_failed
slurmkit notify collection-final --collection notifications/terminal_failed --job-id 991002 --no-refresh --dry-run

# For fallback collection (model_comparison spec has no notifications block),
# enable global config keys if you want AI summary there too:
# notifications.job.ai.enabled: true
# notifications.collection_final.ai.enabled: true
slurmkit notify job --collection notifications/terminal_completed --job-id 992011 --exit-code 0 --on always --dry-run
```

Look for `ai_status` and `ai_summary` in payload preview.

### 6) Formatter callback demo

This demo project includes shared formatter callbacks at `utilities/slurmkit/formatters.py`.
Add callback settings to `.slurmkit/config.yaml` like this:

- global callback: `utilities.slurmkit.formatters:format_notification`
- route override for `local_email`: `utilities.slurmkit.formatters:format_local_email`
- explicit global opt-out on `team_email` via `formatter_callback: null`

Run from the demo directory so callback modules resolve cleanly:

```bash
cd examples/demo_project
```

If you run notify from another working directory, set `PYTHONPATH` to this demo directory:

```bash
export PYTHONPATH="$PWD/examples/demo_project:$PYTHONPATH"
```

Dry-run still validates callback loading/shape:

```bash
slurmkit notify test --route local_email --dry-run
slurmkit notify job --collection notifications/terminal_failed --job-id 991002 --exit-code 1 --route local_email --dry-run
```

To inspect formatted email subject/body, run live against local SMTP (`aiosmtpd` from setup above):

```bash
slurmkit notify test --route local_email
slurmkit notify job --collection notifications/terminal_failed --job-id 991002 --exit-code 1 --route local_email
```

Use these edits to experiment with precedence behavior:

```yaml
notifications:
  formatter:
    callback: "utilities.slurmkit.formatters:format_notification"
  routes:
    - name: local_email
      formatter_callback: "utilities.slurmkit.formatters:format_local_email"
    - name: team_email
      formatter_callback: null
```

## End-to-End Cluster Workflow (Real SLURM)

Python collection:

```bash
slurmkit plan experiments/hyperparameter_sweep/collection.py
slurmkit submit experiments/hyperparameter_sweep/collection.py
slurmkit status demo/sweep-py
slurmkit resubmit demo/sweep-py --filter failed
slurmkit collections export demo/sweep-py -o sweep.csv
```

Add `notify=True` to the `Collection(...)` to get the notification trap below in every script.

YAML spec:

```bash
slurmkit generate experiments/hyperparameter_sweep/slurmkit/job_spec.yaml --into generated/hyperparameter_sweep -y
slurmkit submit generated/hyperparameter_sweep --delay 2
slurmkit status generated/hyperparameter_sweep
slurmkit collections refresh generated/hyperparameter_sweep
slurmkit collections show generated/hyperparameter_sweep
slurmkit collections analyze generated/hyperparameter_sweep
slurmkit resubmit generated/hyperparameter_sweep --filter failed
```

If you want notification hooks in a real job script:

```bash
trap 'rc=$?; slurmkit notify job --job-id "${SLURM_JOB_ID}" --exit-code "${rc}"; slurmkit notify collection-final --job-id "${SLURM_JOB_ID}" --trigger-exit-code "${rc}"; exit "${rc}"' EXIT
```

## Notes

- `setup_dummy_jobs.py` is for local testing only. It creates synthetic job IDs/states/logs.
- `clean wandb`, live `collections refresh`, and realistic `sync --push` are best validated in real environments.
- Notifications support webhook, Slack, Discord, and SMTP email routes; use `--dry-run` first before live sends.
