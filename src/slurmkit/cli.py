"""Command line. The commands arrive with the submission and tracking layers (design, section 9)."""

from __future__ import annotations

import argparse
import sys

from ._version import __version__


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="slurmkit", description="Define, submit and track experiment sweeps on SLURM.")
    parser.add_argument("--version", action="version", version=f"slurmkit {__version__}")
    parser.parse_args(argv)
    parser.print_help()
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
