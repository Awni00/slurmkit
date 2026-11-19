"""
Configuration management for slurmkit.

This module handles loading and merging configuration from multiple sources:
1. Built-in defaults (lowest priority)
2. Project-level config file (.slurmkit/config.yaml)
3. Environment variables
4. CLI arguments (highest priority, handled at CLI level)

Environment Variables:
    SLURMKIT_CONFIG: Path to config file (default: .slurmkit/config.yaml)
    SLURMKIT_JOBS_DIR: Default jobs directory
    SLURMKIT_WANDB_ENTITY: W&B entity
    SLURMKIT_WANDB_PROJECT: Default W&B project
    SLURMKIT_DRY_RUN: Global dry-run mode (1 or true)
"""

import os
import socket
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

import yaml


# =============================================================================
# Default Configuration
# =============================================================================

METADATA_DIRNAME = ".slurmkit"
CONFIG_FILENAME = "config.yaml"
COLLECTIONS_SUBDIR = "collections"
SYNC_SUBDIR = "sync"
BACKUPS_SUBDIR = "backups"
LOCKS_SUBDIR = "locks"
COLLECTION_LOCKS_SUBDIR = "collections"
JOB_SCRIPTS_SUBDIR = "job_scripts"
JOB_LOGS_SUBDIR = "logs"


DEFAULT_CONFIG = {
    # Directory structure
    "jobs_dir": ".jobs/",

    # Output file patterns (tried in order to match job outputs)
    # Supported placeholders: {job_name}, {job_id}
    "output_patterns": [
        "{job_name}.{job_id}.out",
        "{job_name}.{job_id}.*.out",
        "slurm-{job_id}.out",
    ],

    # Default SLURM arguments for job generation
    "slurm_defaults": {
        "partition": "compute",
        "time": "24:00:00",
        "mem": "16G",
        "nodes": 1,
        "ntasks": 1,
    },

    # How slurmkit talks to SLURM.
    "slurm": {
        # Seconds before an sbatch/sacct/squeue/scancel call is abandoned (0 = no limit).
        "command_timeout": 60,
        # Name of this cluster, recorded on every attempt so a collection synced
        # across clusters only refreshes jobs that ran here. Empty = auto-detect
        # ($SLURM_CLUSTER_NAME, then `scontrol show config`).
        "cluster_name": None,
    },

    # Defaults for `slurmkit collections export`.
    "export": {
        # Per-job metrics file read into metric.* columns. Placeholders:
        # {job_name}, {job_id}, {collection}, {results_dir}, and any job parameter.
        "metrics_path": None,
    },

    # W&B settings (optional)
    "wandb": {
        "entity": None,
        "default_projects": [],
    },

    # Cleanup defaults
    "cleanup": {
        "threshold_seconds": 300,  # Min runtime to keep (5 minutes)
        "min_age_days": 3,         # Min age before considering for cleanup
    },

    # CLI output UI defaults
    "ui": {
        "mode": "auto",
        "interactive": True,
        "columns": {
            "collections_show": [
                "job_name",
                "job_id",
                "state",
                "runtime",
                "eta_completion",
                "attempt",
                "submission_group",
                "resubmissions",
                "output_path",
            ],
        },
        "collections_show": {
            "pager": "less",  # less | none
        },
    },

    # Notifications (webhook transports)
    "notifications": {
        "defaults": {
            "events": ["job_failed"],
            "timeout_seconds": 5,
            "max_attempts": 3,
            "backoff_seconds": 0.5,
            "output_tail_lines": 40,
        },
        "job": {
            "ai": {
                "enabled": False,
                "callback": None,
            },
        },
        "collection_final": {
            "attempt_mode": "latest",
            "min_support": 3,
            "top_k": 10,
            "include_failed_output_tail_lines": 20,
            "ai": {
                "enabled": False,
                "callback": None,
            },
        },
        "routes": [],
    },
}

# Environment variable prefix
ENV_PREFIX = "SLURMKIT_"

# Mapping of environment variables to config paths
ENV_VAR_MAP = {
    "SLURMKIT_CONFIG": None,  # Special: path to config file itself
    "SLURMKIT_JOBS_DIR": "jobs_dir",
    "SLURMKIT_WANDB_ENTITY": "wandb.entity",
    "SLURMKIT_WANDB_PROJECT": "wandb.default_projects",
}


# =============================================================================
# Configuration Class
# =============================================================================

class Config:
    """
    Configuration manager for slurmkit.

    Loads configuration from multiple sources and provides access to settings.
    Configuration precedence (highest to lowest):
    1. Explicit overrides (passed to methods)
    2. Environment variables
    3. Project config file
    4. Built-in defaults

    Attributes:
        config_path: Path to the loaded config file (if any)
        project_root: Root directory of the project (where .slurmkit/ lives)
        hostname: Current machine's hostname (for cluster identification)

    Example:
        >>> config = Config()
        >>> config.get("jobs_dir")
        '.jobs/'
        >>> config.get("slurm_defaults.partition")
        'compute'
    """

    def __init__(
        self,
        config_path: Optional[Union[str, Path]] = None,
        project_root: Optional[Union[str, Path]] = None,
    ):
        """
        Initialize configuration.

        Args:
            config_path: Explicit path to config file. If None, searches for
                .slurmkit/config.yaml in project_root or current directory.
            project_root: Project root directory. If None, uses current directory.
        """
        self.hostname = socket.gethostname()

        explicit_config = Path(config_path) if config_path else None
        if explicit_config is None and os.environ.get("SLURMKIT_CONFIG"):
            explicit_config = Path(os.environ["SLURMKIT_CONFIG"])

        if project_root:
            self.project_root = Path(project_root)
        elif explicit_config is not None and explicit_config.parent.name == METADATA_DIRNAME:
            self.project_root = explicit_config.resolve().parent.parent
        else:
            self.project_root = find_project_root()

        self.config_path = explicit_config or (self.project_root / METADATA_DIRNAME / CONFIG_FILENAME)

        # Load configuration
        self._config = self._load_config()

    def _load_config(self) -> Dict[str, Any]:
        """
        Load and merge configuration from all sources.

        Returns:
            Merged configuration dictionary.
        """
        # Start with defaults
        config = _deep_copy(DEFAULT_CONFIG)

        # Merge project config file if it exists
        if self.config_path.exists():
            with open(self.config_path, "r") as f:
                file_config = yaml.safe_load(f) or {}
            config = _deep_merge(config, file_config)

        # Apply environment variable overrides
        config = self._apply_env_overrides(config)

        return config

    def _apply_env_overrides(self, config: Dict[str, Any]) -> Dict[str, Any]:
        """
        Apply environment variable overrides to config.

        Args:
            config: Current configuration dictionary.

        Returns:
            Configuration with environment overrides applied.
        """
        for env_var, config_path in ENV_VAR_MAP.items():
            if config_path is None:
                continue  # Skip special variables like SLURMKIT_CONFIG

            value = os.environ.get(env_var)
            if value is not None:
                # Handle boolean conversion for dry_run
                if config_path == "dry_run":
                    value = value.lower() in ("1", "true", "yes")
                elif config_path == "wandb.default_projects":
                    value = [item.strip() for item in value.split(",") if item.strip()]

                # Set nested config value
                _set_nested(config, config_path, value)

        return config

    def get(self, key: str, default: Any = None) -> Any:
        """
        Get a configuration value by dot-separated key path.

        Args:
            key: Dot-separated key path (e.g., "slurm_defaults.partition")
            default: Default value if key not found.

        Returns:
            Configuration value or default.

        Example:
            >>> config.get("jobs_dir")
            '.jobs/'
            >>> config.get("slurm_defaults.partition")
            'compute'
            >>> config.get("nonexistent", "fallback")
            'fallback'
        """
        return _get_nested(self._config, key, default)

    def get_path(self, key: str, default: Any = None) -> Optional[Path]:
        """
        Get a configuration value as a Path, resolved relative to project root.

        Args:
            key: Dot-separated key path.
            default: Default value if key not found.

        Returns:
            Resolved Path or None.
        """
        value = self.get(key, default)
        if value is None:
            return None
        path = Path(value)
        if not path.is_absolute():
            path = self.project_root / path
        return path

    @property
    def metadata_dir(self) -> Path:
        return self.project_root / METADATA_DIRNAME

    @property
    def collections_dir(self) -> Path:
        return self.metadata_dir / COLLECTIONS_SUBDIR

    @property
    def sync_dir(self) -> Path:
        return self.metadata_dir / SYNC_SUBDIR

    @property
    def backups_dir(self) -> Path:
        return self.metadata_dir / BACKUPS_SUBDIR

    @property
    def locks_dir(self) -> Path:
        return self.metadata_dir / LOCKS_SUBDIR

    @property
    def collection_locks_dir(self) -> Path:
        return self.locks_dir / COLLECTION_LOCKS_SUBDIR

    def get_output_patterns(self) -> List[str]:
        """
        Get output file patterns in priority order.

        Returns:
            List of output file pattern strings.
        """
        patterns = self.get("output_patterns", DEFAULT_CONFIG["output_patterns"])
        if isinstance(patterns, str):
            patterns = [patterns]
        return patterns

    def get_slurm_defaults(self) -> Dict[str, Any]:
        """
        Get default SLURM arguments.

        Returns:
            Dictionary of default SLURM arguments.
        """
        return self.get("slurm_defaults", DEFAULT_CONFIG["slurm_defaults"])

    def as_dict(self) -> Dict[str, Any]:
        """
        Return the full configuration as a dictionary.

        Returns:
            Complete configuration dictionary.
        """
        return _deep_copy(self._config)

    def save(self, path: Optional[Union[str, Path]] = None) -> Path:
        """
        Save current configuration to a YAML file.

        Args:
            path: Path to save to. Defaults to self.config_path.

        Returns:
            Path where config was saved.
        """
        save_path = Path(path) if path else self.config_path
        save_path.parent.mkdir(parents=True, exist_ok=True)

        with open(save_path, "w") as f:
            yaml.dump(self._config, f, default_flow_style=False, sort_keys=False)

        return save_path

    def __repr__(self) -> str:
        return f"Config(config_path={self.config_path}, project_root={self.project_root})"


# =============================================================================
# Module-level convenience functions
# =============================================================================

def find_project_root(start: Optional[Union[str, Path]] = None) -> Path:
    """Return the nearest directory at or above ``start`` that contains ``.slurmkit/``.

    Falls back to ``start`` (default: the current directory) when no project is found.
    """
    origin = Path(start) if start else Path.cwd()
    origin = origin.resolve()
    for candidate in (origin, *origin.parents):
        if (candidate / METADATA_DIRNAME).is_dir():
            return candidate
    return origin


# Global config instance (lazily initialized)
_global_config: Optional[Config] = None


def get_config(
    config_path: Optional[Union[str, Path]] = None,
    project_root: Optional[Union[str, Path]] = None,
    reload: bool = False,
) -> Config:
    """
    Get the global configuration instance.

    This function provides a singleton-like access to configuration.
    On first call (or when reload=True), it creates a new Config instance.

    Args:
        config_path: Explicit path to config file.
        project_root: Project root directory.
        reload: Force reload of configuration.

    Returns:
        Global Config instance.

    Example:
        >>> config = get_config()
        >>> config.get("jobs_dir")
        '.jobs/'
    """
    global _global_config

    if _global_config is None or reload:
        _global_config = Config(config_path=config_path, project_root=project_root)

    return _global_config


def init_config(
    project_root: Optional[Union[str, Path]] = None,
    overwrite: bool = False,
    **kwargs: Any,
) -> Path:
    """
    Initialize a new project configuration file.

    Creates .slurmkit/config.yaml with default values, optionally
    customized with provided kwargs.

    Args:
        project_root: Project root directory. Defaults to current directory.
        overwrite: If True, overwrite existing config file.
        **kwargs: Configuration values to set (e.g., jobs_dir="my_jobs/").

    Returns:
        Path to created config file.

    Raises:
        FileExistsError: If config file exists and overwrite=False.

    Example:
        >>> init_config(jobs_dir="experiments/", slurm_defaults={"partition": "gpu"})
        PosixPath('.slurmkit/config.yaml')
    """
    root = Path(project_root) if project_root else Path.cwd()
    config_path = root / METADATA_DIRNAME / CONFIG_FILENAME

    if config_path.exists() and not overwrite:
        raise FileExistsError(
            f"Config file already exists: {config_path}. "
            "Use overwrite=True to replace."
        )

    # Start with defaults and apply any overrides
    config_data = _deep_copy(DEFAULT_CONFIG)
    for key, value in kwargs.items():
        if isinstance(value, dict) and key in config_data:
            config_data[key] = _deep_merge(config_data[key], value)
        else:
            config_data[key] = value

    # Create directory and write config
    config_path.parent.mkdir(parents=True, exist_ok=True)
    (root / METADATA_DIRNAME / COLLECTIONS_SUBDIR).mkdir(parents=True, exist_ok=True)
    (root / METADATA_DIRNAME / SYNC_SUBDIR).mkdir(parents=True, exist_ok=True)
    (root / METADATA_DIRNAME / LOCKS_SUBDIR / COLLECTION_LOCKS_SUBDIR).mkdir(parents=True, exist_ok=True)
    with open(config_path, "w", encoding="utf-8") as f:
        f.write(format_config_yaml(config_data, with_comments=True))

    return config_path


# =============================================================================
# Helper Functions
# =============================================================================

def _deep_copy(d: Dict[str, Any]) -> Dict[str, Any]:
    """
    Create a deep copy of a dictionary.

    Args:
        d: Dictionary to copy.

    Returns:
        Deep copy of the dictionary.
    """
    import copy
    return copy.deepcopy(d)


def _deep_merge(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    """
    Deep merge two dictionaries, with override taking precedence.

    Args:
        base: Base dictionary.
        override: Dictionary with values to override.

    Returns:
        Merged dictionary.
    """
    result = _deep_copy(base)

    for key, value in override.items():
        if (
            key in result
            and isinstance(result[key], dict)
            and isinstance(value, dict)
        ):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = value

    return result


def _get_nested(d: Dict[str, Any], key: str, default: Any = None) -> Any:
    """
    Get a nested dictionary value using dot notation.

    Args:
        d: Dictionary to search.
        key: Dot-separated key path (e.g., "a.b.c").
        default: Default value if not found.

    Returns:
        Value at key path or default.
    """
    keys = key.split(".")
    value = d

    for k in keys:
        if isinstance(value, dict) and k in value:
            value = value[k]
        else:
            return default

    return value


def _set_nested(d: Dict[str, Any], key: str, value: Any) -> None:
    """
    Set a nested dictionary value using dot notation.

    Args:
        d: Dictionary to modify.
        key: Dot-separated key path (e.g., "a.b.c").
        value: Value to set.
    """
    keys = key.split(".")

    for k in keys[:-1]:
        if k not in d:
            d[k] = {}
        d = d[k]

    d[keys[-1]] = value


def format_config_yaml(data: Dict[str, Any], *, with_comments: bool = False) -> str:
    """Serialize config to YAML, optionally with user-facing comments."""
    if not with_comments:
        return yaml.dump(data, default_flow_style=False, sort_keys=False)

    def _yaml_block(value: Any, indent: int = 0) -> str:
        dumped = yaml.dump(value, default_flow_style=False, sort_keys=False).rstrip()
        if indent <= 0:
            return dumped
        return "\n".join(
            ((" " * indent) + line if line else "")
            for line in dumped.splitlines()
        )

    jobs_dir = data.get("jobs_dir", DEFAULT_CONFIG["jobs_dir"])
    output_patterns = data.get("output_patterns", DEFAULT_CONFIG["output_patterns"])
    slurm_defaults = data.get("slurm_defaults", DEFAULT_CONFIG["slurm_defaults"])
    cleanup = data.get("cleanup", DEFAULT_CONFIG["cleanup"])
    ui = data.get("ui", DEFAULT_CONFIG["ui"])
    if not isinstance(ui, dict):
        ui = _deep_copy(DEFAULT_CONFIG["ui"])
    columns = (ui.get("columns") if isinstance(ui, dict) else {}) or {}
    collections_show_columns = columns.get(
        "collections_show",
        DEFAULT_CONFIG["ui"]["columns"]["collections_show"],
    )
    collections_show_ui = (ui.get("collections_show") if isinstance(ui, dict) else {}) or {}
    pager_mode = collections_show_ui.get(
        "pager",
        DEFAULT_CONFIG["ui"]["collections_show"]["pager"],
    )
    notifications = data.get("notifications", DEFAULT_CONFIG["notifications"])
    wandb = data.get("wandb", DEFAULT_CONFIG["wandb"])
    slurm = data.get("slurm", DEFAULT_CONFIG["slurm"])
    export = data.get("export", DEFAULT_CONFIG["export"])

    lines = [
        "# slurmkit configuration",
        "# Paths are resolved relative to your project root unless absolute.",
        "",
        "# Root directory for generated job artifacts (scripts/logs).",
        f"jobs_dir: {jobs_dir}",
        "",
        "# Output filename patterns used to resolve job logs by {job_name}/{job_id}.",
        "output_patterns:",
        _yaml_block(output_patterns, indent=2),
        "",
        "# Default SLURM arguments used when generating jobs.",
        "slurm_defaults:",
        _yaml_block(slurm_defaults, indent=2),
        "",
        "# How slurmkit calls SLURM. command_timeout is in seconds (0 = no limit);",
        "# cluster_name tags each attempt (empty = $SLURM_CLUSTER_NAME or scontrol).",
        "slurm:",
        _yaml_block(slurm, indent=2),
        "",
        "# Defaults for `slurmkit collections export` (metrics_path supports",
        "# {job_name}, {job_id}, {collection}, {results_dir} and job parameters).",
        "export:",
        _yaml_block(export, indent=2),
        "",
        "# Cleanup defaults used by `slurmkit clean` commands.",
        "cleanup:",
        _yaml_block(cleanup, indent=2),
        "",
        "# CLI/UI behavior.",
        "ui:",
        f"  mode: {ui.get('mode', DEFAULT_CONFIG['ui']['mode'])}  # plain | rich | auto",
        f"  interactive: {str(bool(ui.get('interactive', DEFAULT_CONFIG['ui']['interactive']))).lower()}",
        "  # Jobs table columns for `slurmkit collections show` in display order.",
        "  columns:",
        "    collections_show:",
        _yaml_block(collections_show_columns, indent=6),
        "  collections_show:",
        f"    pager: {pager_mode}  # less | none",
        "",
        "# Notification configuration used by `slurmkit notify`.",
        "notifications:",
        _yaml_block(notifications, indent=2),
        "",
        "# Optional Weights & Biases defaults.",
        "wandb:",
        _yaml_block(wandb, indent=2),
        "",
    ]
    return "\n".join(lines)
