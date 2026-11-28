"""The job's side of a slurmkit collection, with checkpoints.

slurmkit runs this as `python train.py --lr 0.001 --batch-size 64 --seed 0` from the project
root. `slurmkit.job()` gives the run's results folder and attempt, and turns TERM/USR1 into
`stop_requested` so the script can save a checkpoint before SLURM kills it.

Outside a slurmkit job the same script runs by hand: the results folder is the current directory.
"""

import argparse
import json

import slurmkit

parser = argparse.ArgumentParser()
parser.add_argument("--lr", type=float, required=True)
parser.add_argument("--batch-size", type=int, default=64)
parser.add_argument("--seed", type=int, default=0)
parser.add_argument("--steps", type=int, default=10_000)
args = parser.parse_args()

job = slurmkit.job()
ckpt = job.results_dir / "checkpoint.json"

# Resume when this attempt was submitted with --resume / resume=True, or after a requeue.
state = {"step": 0, "loss": None}
if job.resuming and ckpt.exists():
    state = json.loads(ckpt.read_text())
    print(f"resuming from step {state['step']}")

for step in range(state["step"], args.steps):
    state = {"step": step + 1, "loss": 1.0 / (step + 1)}   # one training step
    if job.stop_requested:                                  # USR1 before the limit, or TERM
        ckpt.write_text(json.dumps(state))
        print(f"{job.stop_requested} at step {step + 1}; checkpoint saved")
        raise SystemExit(0)   # no done file: the run is reported as timeout

job.log_metrics(loss=state["loss"], steps=state["step"])   # metrics.json
job.done(loss=state["loss"])                               # final.json: this run succeeded
