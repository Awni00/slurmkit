"""Mini slurmkit collection. Copy to experiments/<name>/collection.py.

    slurmkit submit experiments/my-experiment/collection.py --dry-run
    slurmkit submit experiments/my-experiment/collection.py
    slurmkit status my-experiment
    slurmkit results my-experiment -o runs.csv

Importing this file must have no side effects: slurmkit imports it for every command.
"""

from slurmkit import Collection, Resources, Run, grid

LEARNING_RATES = [1e-3, 1e-2]
BATCH_SIZES = [64, 256]
SEEDS = range(2)


def wanted(lr: float, bs: int) -> bool:
    """Skip combinations that are not worth running."""
    return not (bs == 256 and lr == 1e-3)


COLLECTION = Collection(
    name="my-experiment",
    # Jobs start in the project root. Params are appended as flags:
    #   python experiments/my-experiment/train.py --lr 0.001 --batch-size 64 --seed 0
    command=["python", "experiments/my-experiment/train.py"],
    # Over [defaults] in .slurmkit/config.toml (account, partition).
    resources=Resources(time="04:00:00", mem="16G", cpus=4, gpus="h100:1"),
    setup=["module load miniconda", "conda activate research"],
    results="results/{collection}/{run}",   # job.results_dir / $SLURMKIT_RESULTS_DIR
    done="final.json",                      # job.done(...): the run succeeded
    metrics="metrics.json",                 # job.log_metrics(...): shown by show/results
    signal_before_end="10m",                # USR1 ten minutes before the limit: checkpoint and stop
    runs=[
        Run(
            f"lr{lr:g}-bs{bs}-s{seed}",
            {"lr": lr, "batch_size": bs, "seed": seed},
            resources=Resources(mem="64G") if bs >= 256 else None,   # this run only
        )
        for lr, bs, seed in grid(LEARNING_RATES, BATCH_SIZES, SEEDS)
        if wanted(lr, bs)
    ],
)
