"""Load env vars from functions/.env and functions/.env.local (gitignored secrets)."""
import os
from pathlib import Path

_functions_dir = Path(__file__).parent.parent / "functions"


def _load(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip())


# Load .env first (non-secrets), then .env.local (secrets) so .env.local wins
_load(_functions_dir / ".env")
_load(_functions_dir / ".env.local")
