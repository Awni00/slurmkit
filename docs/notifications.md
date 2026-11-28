# Notifications

slurmkit sends one message per submission: a summary of how its runs ended, once they all have. It can go to Slack, Discord, a webhook, or any shell command (email, ntfy, a file).

```text
slurmkit: width-sweep summary, 4 ok, 1 no_result, 1 cancelled

ok 4  no_result 1  cancelled 1

w256-s1: no_result, attempt 1, job 1_1
w1024-s1: cancelled, attempt 2, job 2_1

Resubmit: slurmkit resubmit width-sweep --status no_result,cancelled
```

That is the summary of the whole collection, as `slurmkit notify final width-sweep` sends it by hand. A submission's own summary says `submission ended` instead of `summary` and counts only that submission's runs. The message lists up to 15 failed runs and the `resubmit` command for them, and says how many runs of other submissions of the collection are still active.

## Routes

A route is a `[[notify.routes]]` table. Put personal routes in `~/.config/slurmkit/config.toml` (outside git, since webhook URLs are secrets); routes in the project's `.slurmkit/config.toml` are added to them.

```toml
# ~/.config/slurmkit/config.toml
[[notify.routes]]
type = "slack"                      # slack | discord | webhook | command
url_env = "SLACK_WEBHOOK_URL"       # or url = "https://hooks.slack.com/services/..."

[[notify.routes]]
name = "mail"
type = "command"
command = 'mail -s "$SLURMKIT_SUBJECT" me@example.org'
```

| Key | Meaning |
|---|---|
| `type` | `slack`, `discord` or `webhook` (an HTTPS POST), or `command` (a shell command) |
| `url` | the webhook URL; must start with `https://` |
| `url_env` | instead of `url`: an environment variable that holds it, so the URL stays out of files |
| `command` | for `type = "command"`: run by the shell, with the message on stdin |
| `name` | optional; shown by `notify routes` and in errors (default: the type and its number) |

- **Slack and Discord** get the subject and the message as text. Discord's are cut to 2,000 characters.
- **`webhook`** gets the whole event as JSON: `event`, `collection`, `token`, `subject`, `text`, `counts`, `failed` (run, status, exit code, attempt, job id), `others_active`, `host`, `time`.
- **`command`** gets the subject and message on stdin, and `SLURMKIT_EVENT`, `SLURMKIT_SUBJECT`, `SLURMKIT_COLLECTION`, `SLURMKIT_TOKEN` and `SLURMKIT_EVENT_JSON` in its environment. Use it for anything else: email, ntfy, Pushover, a file, your own summarizer.

slurmkit shows only a URL's host and a command's program name, in listings and in errors. A failed HTTP send is retried twice (on a 429 or 5xx response, honouring `Retry-After`, or a connection failure), except a request that timed out, which may have arrived. One failing route does not stop the others.

## Checking routes

```bash
slurmkit notify routes
```

```text
  inbox (command: cat …)  from ~/my-project/.slurmkit/config.toml
```

```bash
slurmkit notify test               # a test message to every route; --route NAME for one
```

```text
  inbox: sent
```

`slurmkit doctor` checks the routes too, including that each `url_env` variable is set.

## How the summary is sent

When at least one route is set, `submit` and `resubmit` (and `slurmkit.load(...).submit(...)`) add a small **finalizer** job to each submission:

- It waits for the submission's arrays to end (`--dependency=afterany`), whatever happened to them.
- It asks for 1 CPU, 1 GB and 15 minutes, with the collection's account and QOS. The partition is `[submit.finalizer]`'s if set, else the project default's: a GPU partition may refuse a CPU-only job.
- When it starts, it waits until SLURM has recorded how every run ended (accounting can lag a few seconds), asking every 30 seconds for at most 10 minutes. Then it sends the summary.
- It runs `python -m slurmkit notify final ...` with the Python that ran `submit`, so that environment must be reachable from the compute nodes. Environment variables go with the job, so `url_env` works.
- `slurmkit cancel` leaves finalizers alone, so cancelled runs are reported too.

Each summary is sent at most once: the finalizer first claims it with an exclusive file, so a second finalizer (after a requeue, say) sends nothing. `status` reports failed sends, and `slurmkit notify final NAME` sends a summary of the whole collection by hand.

Turn finalizers off with `[submit] finalizer = false`, or choose where they run:

```toml
# .slurmkit/config.toml
[submit]
finalizer = { partition = "day" }
```

## Compute nodes without network

The finalizer sends from a compute node. On a cluster whose compute nodes cannot reach the internet, use a `command` route that the node can reach (the cluster's `mail`, a file on shared storage), or set `finalizer = false` and check with `slurmkit status`, or with a script on the login node (see [Scripting](scripting.md#scripts-that-watch)).

## Anything else

There is one event, the submission summary. A message per failure, a daily digest or "tell me at 90 %" is a short script over `slurmkit.load(...)`, run by cron or by an agent polling `slurmkit status NAME --json`, or a `command` route that does its own filtering with `SLURMKIT_EVENT_JSON`.
