# Cross-Cluster Sync

`slurmkit sync` refreshes collections from SLURM and writes a summary of their job states to `.slurmkit/sync/<hostname>.yaml`. Commit these files to share progress across clusters and with collaborators.

## What it writes

Collections in `.slurmkit/collections/` remain the source of truth. A sync file is a read-only export for one host:

```text
.slurmkit/sync/
├── login1.cluster-a.yaml
├── login2.cluster-b.yaml
└── workstation.yaml
```

Each file lists, per collection, the state counts and each job's ID and state (with resubmissions), plus when the sync ran. slurmkit itself does not read sync files back; open them, or parse them in your own scripts.

## Usage

```bash
slurmkit sync                       # all collections
slurmkit sync --collection exp1     # only some (repeatable)
slurmkit sync --push                # also git commit and push the sync file
```

`--push` runs `git add` and `git commit` on the sync file only (nothing else you have staged is committed), then `git push`. Use it only where the repository allows pushing from that machine.

To commit by hand instead:

```bash
git add .slurmkit/sync/
git commit -m "slurmkit sync"
git push
```

## Typical workflow

On each cluster, after submitting or from a cron job:

```bash
slurmkit sync --push
```

Elsewhere:

```bash
git pull
cat .slurmkit/sync/*.yaml
```

## Sharing collection files between clusters

If you also commit `.slurmkit/collections/`, each attempt records the cluster it was submitted on (`slurm.cluster_name`, auto-detected from `$SLURM_CLUSTER_NAME` or `scontrol show config`). A refresh only queries attempts from the current cluster, so one cluster never overwrites another cluster's states with "unknown". Set `slurm.cluster_name` explicitly if detection does not work on your system. See [Configuration](configuration.md).

## Conflicts

Each sync file is written by one host, so conflicts are limited to `.slurmkit/sync/<hostname>.yaml`. Keep the version from the host that owns the file, and re-run `slurmkit sync` there if needed.
