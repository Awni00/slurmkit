"""Mini slurmkit collection file (slurmkit >= 0.2).

    slurmkit plan experiments/my_experiment/collection.py
    slurmkit submit experiments/my_experiment/collection.py -y
    slurmkit status my_experiment/v1
    slurmkit collections export my_experiment/v1 -o runs.csv

Importing this file must not have side effects: slurmkit imports it for
plan, generate, submit and resubmit.
"""

from slurmkit import Collection, Run, grid

LEARNING_RATES = [1e-3, 1e-2]
BATCH_SIZES = [32, 64]
SEEDS = range(2)


def include(lr: float, bs: int) -> bool:
    """Skip combinations that are not worth running."""
    return not (bs == 64 and lr == 1e-3)


def resources(run: Run) -> dict:
    """Per-run SLURM overrides, merged over `slurm` below."""
    return {"mem": "32G"} if run.params["batch_size"] >= 64 else {}


COLLECTION = Collection(
    name="my_experiment/v1",
    description="lr x batch size, 2 seeds",
    # Params are appended as flags: python train.py --out DIR --learning-rate 0.001 --batch-size 32 --seed 0
    command=["python", "experiments/my_experiment/train.py", "--out", "{results_dir}"],
    slurm={"partition": "gpu", "time": "04:00:00", "mem": "16G", "gres": "gpu:1"},
    resources=resources,
    setup=["module load miniconda", "conda activate research"],
    results="results/{collection}/{run_id}",
    done_when="final_summary.json",  # written by train.py at the end; done runs are skipped
    metrics="metrics.json",          # flat JSON read into metric.* columns by `collections export`
    runs=[
        Run(f"lr{lr}_bs{bs}_s{seed}", {"learning_rate": lr, "batch_size": bs, "seed": seed})
        for lr, bs, seed in grid(LEARNING_RATES, BATCH_SIZES, SEEDS)
        if include(lr, bs)
    ],
)
