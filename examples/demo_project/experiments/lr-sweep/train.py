"""A toy training script: fit w in y = 3x by gradient descent."""

import argparse
import random

import slurmkit

parser = argparse.ArgumentParser()
parser.add_argument("--optimizer", choices=["sgd", "adam"], required=True)
parser.add_argument("--lr", type=float, required=True)
parser.add_argument("--seed", type=int, default=0)
parser.add_argument("--steps", type=int, default=2000)
args = parser.parse_args()

job = slurmkit.job()  # this run's results folder, attempt number and helpers
random.seed(args.seed)
w = m = v = 0.0
for step in range(args.steps):
    x = random.uniform(-1, 1)
    grad = 2 * (w - 3) * x * x
    if args.optimizer == "sgd":
        w -= args.lr * grad
    else:
        m = 0.9 * m + 0.1 * grad
        v = 0.999 * v + 0.001 * grad * grad
        w -= args.lr * m / (v ** 0.5 + eps)

loss = (w - 3) ** 2
print(f"step {args.steps}: w={w:.4f} loss={loss:.6f}")
job.log_metrics(loss=round(loss, 6), w=round(w, 4))
job.done(loss=loss)  # final.json in the results folder: this run succeeded
