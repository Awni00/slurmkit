"""lr-sweep: SGD vs Adam over two learning rates, two seeds each."""

from slurmkit import Collection, Resources, Run, grid

COLLECTION = Collection(
    name="lr-sweep",
    # Jobs start in the project root. Params are appended as flags:
    #   python experiments/lr-sweep/train.py --optimizer sgd --lr 0.001 --seed 0
    command=["python", "experiments/lr-sweep/train.py"],
    resources=Resources(time="01:00:00", mem="8G", cpus=4),
    setup=[
        # "module load miniconda",
        # "conda activate myenv",
    ],
    results="results/{collection}/{run}",   # SLURMKIT_RESULTS_DIR in the job
    done="final.json",                      # written by slurmkit.job().done(...)
    metrics="metrics.json",                 # written by slurmkit.job().log_metrics(...)
    runs=[
        Run(f"{p['optimizer']}-lr{p['lr']:g}-s{p['seed']}", p)
        for p in grid(optimizer=["sgd", "adam"], lr=[1e-3, 1e-2], seed=range(2))
    ],
)
