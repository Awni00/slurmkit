# Demo project

The project from [Getting started](../../docs/getting-started.md), with its files already written: an 8-run sweep comparing SGD and Adam over two learning rates, with two seeds each.

```
experiments/lr-sweep/
├── collection.py   # the collection: command, resources, results, done, metrics, runs
└── train.py        # a toy training script that reports through slurmkit.job()
```

`train.py` has a deliberate bug in its Adam branch (`eps` is never defined), so the walkthrough has a failure to find and fix.

## Run it

On a cluster's login node, with slurmkit installed in the environment your jobs use:

```bash
cd examples/demo_project
slurmkit init --account YOUR_ACCOUNT --partition YOUR_PARTITION
slurmkit run experiments/lr-sweep/collection.py sgd-lr0.01-s0      # one run, here, in seconds
slurmkit submit experiments/lr-sweep/collection.py --dry-run
slurmkit submit experiments/lr-sweep/collection.py
slurmkit show lr-sweep                                           # once the jobs end: 4 ok, 4 error
slurmkit logs lr-sweep adam-lr0.001-s0 --tail 6                   # NameError: name 'eps' is not defined
```

Fix the bug by adding `eps = 1e-8` above the training loop in `train.py`, then:

```bash
slurmkit resubmit lr-sweep --status failed
slurmkit show lr-sweep                                           # 8 ok
slurmkit results lr-sweep -o runs.csv
```

Each job takes a second or two of CPU. Uncomment the `setup` lines in `collection.py` if your jobs need a module or an environment activated. [Getting started](../../docs/getting-started.md) explains each step and shows the output.

To start over, delete `.slurmkit/` and `results/`.
