"""The hyperparameter sweep from slurmkit/job_spec.yaml, defined in Python.

Same grid, same filter and the same resources, in one file:

    slurmkit plan experiments/hyperparameter_sweep/collection.py
    slurmkit submit experiments/hyperparameter_sweep/collection.py
    slurmkit status demo/sweep-py
    slurmkit collections export demo/sweep-py -o sweep.csv

Edit the lists below and run `plan` again: only new runs are added.
"""

from slurmkit import Collection, Run, grid

ALGORITHMS = ["algo_a", "algo_b"]
DATASETS = ["small", "large"]
CONFIGS = ["default", "optimized"]
SEEDS = range(2)


def include(algorithm: str, dataset: str, seed: int) -> bool:
    """algo_b is not run on the small dataset, and small runs need only one seed."""
    if algorithm == "algo_b" and dataset == "small":
        return False
    return not (dataset == "small" and seed > 0)


def resources(run: Run) -> dict:
    """Large-dataset runs get more memory."""
    return {"mem": "2G"} if run.params["dataset"] == "large" else {}


COLLECTION = Collection(
    name="demo/sweep-py",
    description="Algorithm x dataset x config sweep (Python-defined)",
    command=["python", "experiments/hyperparameter_sweep/train.py", "--out", "{results_dir}"],
    slurm={"time": "00:05:00", "mem": "1G", "cpus_per_task": 1},
    resources=resources,
    results="results/{collection}/{run_id}",
    done_when="final_summary.json",
    metrics="metrics.json",
    runs=[
        Run(
            f"{algorithm}_{dataset}_{config}_s{seed}",
            {"algorithm": algorithm, "dataset": dataset, "config": config, "seed": seed, "duration": 15},
            tags=(algorithm, dataset),
            group=f"{algorithm}/{dataset}",
        )
        for algorithm, dataset, config, seed in grid(ALGORITHMS, DATASETS, CONFIGS, SEEDS)
        if include(algorithm, dataset, seed)
    ],
)
