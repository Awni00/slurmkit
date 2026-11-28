"""Resubmit failed runs with per-run decisions.

    python mini_retry.py my-experiment            # dry run: prints what it would submit
    python mini_retry.py my-experiment --submit   # submits

Run it on the cluster's login node, inside the project. `resubmit` on the command line covers
selection by status, run or changed definition with absolute resources; this covers what depends
on each run: its last resources, its attempt count, its log.
"""

import sys

import slurmkit

MAX_ATTEMPTS = 4

name = sys.argv[1]
dry_run = "--submit" not in sys.argv
c = slurmkit.load(name)
print(c)

# Out of memory: 1.5x what each run's last attempt had (8G -> 12G -> 18G).
oom = [r for r in c.runs if r.status == "oom" and r.attempt < MAX_ATTEMPTS]

# Timed out: twice the time, resuming from the checkpoint.
slow = [r for r in c.runs if r.status == "timeout" and r.attempt < MAX_ATTEMPTS]

# A CUDA out-of-memory error is an ordinary non-zero exit to SLURM: find it in the log.
cuda = [r for r in c.runs if r.status == "error" and r.attempt < MAX_ATTEMPTS
        and "CUDA out of memory" in r.log_tail(200)]

# Runs that failed MAX_ATTEMPTS times are left for a person to look at.
stuck = [r.id for r in c.runs if r.failed and r.attempt >= MAX_ATTEMPTS]

for label, runs, kwargs in (
    ("oom", oom, {"resources": lambda r: r.resources.scaled(mem=1.5)}),
    ("timeout", slow, {"resources": lambda r: r.resources.scaled(time=2), "resume": True}),
    ("cuda oom", cuda, {"resources": lambda r: r.resources.scaled(mem=1.5).replace(gpus="h100:1")}),
):
    if runs:
        print(f"{label}: {len(runs)} run(s)")
        print(c.submit(runs, dry_run=dry_run, **kwargs))

if stuck:
    print(f"not retried after {MAX_ATTEMPTS} attempts: {', '.join(stuck)}")
if dry_run:
    print("dry run: nothing submitted (pass --submit)")
