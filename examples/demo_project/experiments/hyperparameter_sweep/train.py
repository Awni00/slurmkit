#!/usr/bin/env python3
"""Simulated training run for the slurmkit demos.

Sleeps for ``--duration`` seconds while printing progress, then writes
``metrics.json`` and ``final_summary.json`` into ``--out``. Two combinations
fail on purpose so the demo has failures to inspect and resubmit:

- algo_b + optimized config exits 1 (incompatible settings)
- algo_a + large dataset exits 2 (simulated out-of-memory)
"""

from __future__ import annotations

import argparse
import json
import random
import sys
import time
from pathlib import Path

BASE_ACCURACY = {"algo_a": 0.82, "algo_b": 0.78}
CONFIG_BONUS = {"default": 0.0, "optimized": 0.04}
DATASET_BONUS = {"small": -0.03, "large": 0.02}


def main() -> int:
    parser = argparse.ArgumentParser(description="Simulated training script for slurmkit demos.")
    parser.add_argument("--algorithm", required=True)
    parser.add_argument("--dataset", required=True)
    parser.add_argument("--config", required=True)
    parser.add_argument("--duration", type=int, default=10)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--out", default=None, help="Results directory (metrics.json, final_summary.json).")
    args = parser.parse_args()

    print(f"train.py algorithm={args.algorithm} dataset={args.dataset} config={args.config} seed={args.seed}")
    if args.algorithm == "algo_b" and args.config == "optimized":
        print("ERROR: algo_b is incompatible with the optimized config", file=sys.stderr)
        return 1
    if args.algorithm == "algo_a" and args.dataset == "large":
        print("ERROR: CUDA out of memory (simulated) on the large dataset", file=sys.stderr)
        return 2

    rng = random.Random(f"{args.algorithm}-{args.dataset}-{args.config}-{args.seed}")
    steps = max(args.duration, 1)
    loss = 2.0
    for step in range(1, steps + 1):
        loss *= 0.9 + 0.05 * rng.random()
        print(f"step {step}/{steps} loss={loss:.3f}", flush=True)
        time.sleep(1)

    accuracy = (
        BASE_ACCURACY.get(args.algorithm, 0.7)
        + CONFIG_BONUS.get(args.config, 0.0)
        + DATASET_BONUS.get(args.dataset, 0.0)
        + rng.uniform(-0.015, 0.015)
    )
    metrics = {"val_acc": round(accuracy, 4), "train_loss": round(loss, 4), "steps": steps}
    print(f"done: {metrics}")
    if args.out:
        out = Path(args.out)
        out.mkdir(parents=True, exist_ok=True)
        (out / "metrics.json").write_text(json.dumps(metrics, indent=2), encoding="utf-8")
        (out / "final_summary.json").write_text(json.dumps({"status": "ok", **metrics}), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
