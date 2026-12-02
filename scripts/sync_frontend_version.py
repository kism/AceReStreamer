# ruff: noqa: INP001 Standalone script, not a package
"""Pre-commit hook: copy the version from pyproject.toml into frontend/package.json."""

import re
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PACKAGE_JSON = ROOT / "frontend" / "package.json"

version = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
text = PACKAGE_JSON.read_text()
# ponytail: regex instead of json round-trip, keeps package.json formatting untouched
new_text = re.sub(r'("version":\s*")[^"]*(")', rf"\g<1>{version}\g<2>", text, count=1)

if new_text != text:
    PACKAGE_JSON.write_text(new_text)
    print(f"frontend/package.json version set to {version}, re-stage it")  # noqa: T201
    sys.exit(1)
