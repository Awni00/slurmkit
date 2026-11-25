"""Render the array script (the job wrapper) and its task file.

The array script *is* the wrapper: SLURM signals only the batch script's own process, so the
wrapper must be that process to forward TERM/USR1 to the command (design, sections 6 and 12).
It is pure bash, so it works before ``setup`` activates any environment.

Per-task details (run, attempt, command, folders) live in a separate task file that the
wrapper sources, because clusters cap the batch script's size (Misha: 50,000 bytes).
"""

from __future__ import annotations

import re
import shlex
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

from .define import Collection, DefinitionError

__all__ = ["Task", "parse_duration", "render_script", "render_tasks"]


@dataclass(frozen=True)
class Task:
    index: int
    run: str
    attempt: int
    command: str
    log: str
    results: str | None
    resuming: bool = False


def parse_duration(text: str) -> int:
    """``"10m"`` -> 600; also ``s``, ``h`` and plain seconds."""
    m = re.fullmatch(r"\s*(\d+)\s*([smh]?)\s*", str(text))
    if not m:
        raise DefinitionError(f"Cannot read duration {text!r}; use e.g. 90s, 10m or 1h.")
    value = int(m.group(1)) * {"": 1, "s": 1, "m": 60, "h": 3600}[m.group(2)]
    if not 1 <= value <= 65535:
        raise DefinitionError(f"Duration {text!r} must be between 1s and 65535s (a SLURM limit).")
    return value


def render_tasks(tasks: Sequence[Task]) -> str:
    q = shlex.quote
    lines = [
        "# slurmkit task file: sourced by the array script. Generated; do not edit.",
        "sk_task() {",
        '  case "$1" in',
    ]
    for t in tasks:
        lines += [
            f"    {t.index})",
            f"      SK_RUN={q(t.run)}; SK_ATTEMPT={t.attempt}; SK_RESUMING={1 if t.resuming else 0}",
            f"      SK_LOG={q(t.log)}; SK_RESULTS={q(t.results or '')}",
            # Quoted, and run with eval by the wrapper: a syntax error in one run's command then
            # fails that task alone instead of breaking the file every task of the array sources.
            f"      SK_COMMAND={q(t.command)}",
            "      ;;",
        ]
    lines += ["    *) return 1 ;;", "  esac", "}", ""]
    return "\n".join(lines)


def render_script(
    collection: Collection,
    *,
    token: str,
    group: int,
    sbatch_args: Sequence[str],
    state_dir: Path,
    tasks_file: Path,
    sbatch_output_dir: Path,
    project_root: Path,
    python: str | None = None,
    notify_failures: bool = False,
) -> str:
    q = shlex.quote
    header = [
        "#!/bin/bash",
        f"# slurmkit: collection {collection.name}, submission {token}, group {group}. Generated; do not edit.",
        f"#SBATCH --output={sbatch_output_dir}/%A_%a.out",
        "#SBATCH --open-mode=append",
    ]
    header += [f"#SBATCH {arg}" for arg in sbatch_args]
    if collection.signal_before_end:
        header.append(f"#SBATCH --signal=B:USR1@{parse_duration(collection.signal_before_end)}")
    settings = [
        f"SK_STATE={q(str(state_dir))}",
        f"SK_TOKEN={token}",
        f"SK_GROUP={group}",
        f"SK_COLLECTION={q(collection.name)}",
        f"SK_TASKS={q(str(tasks_file))}",
        f"SK_DONE={q(collection.done or '')}",
        f"SK_METRICS={q(collection.metrics or '')}",
        f"SK_PROJECT={q(str(project_root))}",
        f"SK_PYTHON={q(python or sys.executable)}",
        f"SK_NOTIFY={1 if notify_failures else 0}",
    ]
    setup = []
    for i, line in enumerate(collection.setup, 1):
        setup += ["{ " + line, f"}} || sk_setup_failed {i}"]
    return "\n".join(header + [""] + settings + [_BODY_START] + setup + [_BODY_END])


_BODY_START = r'''
SK_ARRAY="${SLURM_ARRAY_JOB_ID:-${SLURM_JOB_ID:-local}}"
SK_INDEX="${SLURM_ARRAY_TASK_ID:-0}"
SK_RESTART="${SLURM_RESTART_COUNT:-0}"
SK_HOST="$(hostname -s 2>/dev/null || hostname)"
SK_BIND="@sub~$SK_TOKEN~g$SK_GROUP~bind"

# Publish a fact: write a temporary file, flush it, hard-link it to its name (fails if the name
# exists). Returns 0 if created, 1 if it already existed, 2 if the folder cannot be written.
sk_publish() {
  local tmp="$SK_STATE/.tmp~$SK_HOST~$$~$RANDOM$RANDOM"
  printf '%s' "$2" > "$tmp" 2>/dev/null || return 2
  sync "$tmp" >/dev/null 2>&1
  if ln "$tmp" "$SK_STATE/$1" 2>/dev/null; then rm -f "$tmp"; return 0; fi
  rm -f "$tmp"
  [ -e "$SK_STATE/$1" ] && return 1
  return 2
}

# 1. Run only if this array is the submission group's job (claim it if nobody has yet).
sk_publish "$SK_BIND" "{\"by\": \"job\", \"host\": \"$SK_HOST\", \"job\": \"$SK_ARRAY\", \"pid\": $$}"
case $? in
  0) ;;
  1) if ! grep -q "\"job\": \"$SK_ARRAY\"" "$SK_STATE/$SK_BIND"; then
       echo "slurmkit: submission $SK_TOKEN.g$SK_GROUP was cancelled or belongs to another job; not running."
       exit 0
     fi ;;
  *) echo "slurmkit: cannot write to $SK_STATE; not running."; exit 1 ;;
esac

# 2. Which run this task is, and where its log goes.
. "$SK_TASKS" || { echo "slurmkit: cannot read $SK_TASKS"; exit 1; }
sk_task "$SK_INDEX" || { echo "slurmkit: no task $SK_INDEX in $SK_TASKS"; exit 1; }
mkdir -p "$(dirname "$SK_LOG")" && exec >>"$SK_LOG" 2>&1
[ "$SK_RESTART" != 0 ] && SK_RESUMING=1
export SLURMKIT_COLLECTION="$SK_COLLECTION" SLURMKIT_RUN="$SK_RUN" SLURMKIT_ATTEMPT="$SK_ATTEMPT" \
  SLURMKIT_RESTART="$SK_RESTART" SLURMKIT_RESUMING="$SK_RESUMING" SLURMKIT_RESULTS_DIR="$SK_RESULTS" \
  SLURMKIT_STATE_DIR="$SK_STATE" SLURMKIT_PROJECT="$SK_PROJECT" SLURMKIT_JOB_ID="${SK_ARRAY}_${SK_INDEX}" \
  SLURMKIT_DONE_FILE="$SK_DONE" SLURMKIT_METRICS_FILE="$SK_METRICS"
echo "=== slurmkit $SK_COLLECTION run=$SK_RUN attempt=$SK_ATTEMPT restart=$SK_RESTART job=${SK_ARRAY}_${SK_INDEX} node=$SK_HOST start=$(date '+%Y-%m-%dT%H:%M:%S')"
cd "$SK_PROJECT" || { echo "slurmkit: cannot cd to $SK_PROJECT"; exit 1; }
[ -n "$SK_RESULTS" ] && mkdir -p "$SK_RESULTS"

SK_DONE_PATH=""
[ -n "$SK_DONE" ] && [ -n "$SK_RESULTS" ] && SK_DONE_PATH="$SK_RESULTS/$SK_DONE"
sk_fingerprint() {
  [ -n "$SK_DONE_PATH" ] && [ -e "$SK_DONE_PATH" ] || return 0
  stat -c '%i %s %y' "$SK_DONE_PATH" 2>/dev/null || stat -f '%i %z %Fm' "$SK_DONE_PATH" 2>/dev/null
}
SK_DONE_BEFORE="$(sk_fingerprint)"
SK_SIGNAL=""

# Record how the attempt ended: a done fact if the done file was created or changed during this
# restart, then the exit fact. A failed publish is reported but never changes the exit status.
sk_exit() {
  local after sig
  after="$(sk_fingerprint)"
  if [ -n "$after" ] && [ "$after" != "$SK_DONE_BEFORE" ]; then
    sk_publish "$SK_RUN~a$SK_ATTEMPT~done~r$SK_RESTART" "{\"time\": $(date +%s)}"
  fi
  sig=null; [ -n "$SK_SIGNAL" ] && sig="\"$SK_SIGNAL\""
  sk_publish "$SK_RUN~a$SK_ATTEMPT~exit~r$SK_RESTART~$1" "{\"host\": \"$SK_HOST\", \"signal\": $sig, \"time\": $(date +%s)}"
  [ $? = 2 ] && echo "slurmkit: could not record the exit status in $SK_STATE"
  echo "=== slurmkit exit=$1 end=$(date '+%Y-%m-%dT%H:%M:%S')"
  # A failed command (not a kill by SLURM: those are in the final summary) sends job_failed.
  if [ "$1" != 0 ] && [ -z "$SK_SIGNAL" ] && [ "$SK_NOTIFY" = 1 ]; then
    local t=""; command -v timeout >/dev/null 2>&1 && t="timeout 120"
    $t "$SK_PYTHON" -m slurmkit notify job-failed --state "$SK_STATE" --project "$SK_PROJECT" \
      --collection "$SK_COLLECTION" --run "$SK_RUN" --attempt "$SK_ATTEMPT" --restart "$SK_RESTART" \
      --status "$1" --token "$SK_TOKEN" --log "$SK_LOG" --host "$SK_HOST" --job "${SK_ARRAY}_${SK_INDEX}" </dev/null \
      || echo "slurmkit: could not send the job_failed notification"
  fi
}
sk_setup_failed() { echo "slurmkit: setup line $1 failed"; sk_exit setup; exit 1; }

# SLURM signals only this script, so forward TERM (time limit, cancel, requeue, preemption), USR1
# (--signal) and INT to the command once, then keep waiting so it can finish a checkpoint. The traps
# are set before setup: a signal that arrives before the command started (USR1 early on a short
# job) is kept and acted on below, instead of killing this script with no exit fact.
SK_CHILD=""
SK_PENDING=""
sk_forward() {
  SK_SIGNAL="$1"
  if [ -z "$SK_CHILD" ]; then
    SK_PENDING="$1"
    echo "slurmkit: received $1 at $(date '+%Y-%m-%dT%H:%M:%S'), before the command started"
    return
  fi
  echo "slurmkit: received $1 at $(date '+%Y-%m-%dT%H:%M:%S'), forwarding to the command"
  kill -s "$1" -- "-$SK_CHILD" 2>/dev/null || kill -s "$1" "$SK_CHILD" 2>/dev/null
}
trap 'sk_forward TERM' TERM
trap 'sk_forward USR1' USR1
trap 'sk_forward INT' INT

# 3. Setup (in this shell, so module loads and environment activation apply to the command).'''

_BODY_END = r'''
# 4. Run the command in its own process group, unless TERM or INT came during setup (the job is
#    ending: starting the command would only lose its work to SIGKILL).
if [ "$SK_PENDING" = TERM ] || [ "$SK_PENDING" = INT ]; then
  SK_STATUS=$((128 + $(kill -l "$SK_PENDING")))
  echo "slurmkit: not starting the command"
  sk_exit "$SK_STATUS"
  exit "$SK_STATUS"
fi
set -m
# The command runs in a subshell. That subshell traps the signals so it is not killed before the
# command finishes its checkpoint: bash runs a trap only after the foreground command returns, and
# this trap then exits with that command's status, so the rest of a multi-command line (a; b)
# does not start. Trapped (not ignored) signals reset to their defaults in the programs the
# subshell starts, so the command sees them normally.
( trap 'exit $?' TERM USR1 INT; eval "$SK_COMMAND" ) </dev/null &
SK_CHILD=$!
# A signal that came during setup (USR1) or just before SK_CHILD was set goes to the command now.
if [ -n "$SK_PENDING" ]; then SK_P="$SK_PENDING"; SK_PENDING=""; sk_forward "$SK_P"; fi
while :; do
  wait "$SK_CHILD"; SK_STATUS=$?
  if [ "$SK_STATUS" -gt 128 ] && kill -0 "$SK_CHILD" 2>/dev/null; then continue; fi
  break
done
wait "$SK_CHILD" 2>/dev/null; SK_S2=$?; [ "$SK_S2" -ne 127 ] && SK_STATUS=$SK_S2
sk_exit "$SK_STATUS"
exit "$SK_STATUS"
'''
