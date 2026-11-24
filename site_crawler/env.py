"""Load API keys from a `.env` file into os.environ (never overrides a variable already set)."""

import os
from pathlib import Path


def load_env(root: Path | None = None) -> None:
    """Load KEY=value lines from <root or cwd>/.env into os.environ."""
    env_path = (root or Path.cwd()) / ".env"
    if not env_path.exists():
        return
    for line in env_path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
