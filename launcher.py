"""Starts the Garmin MCP server: the installed version, or a newer one the update tool fetched.

Claude desktop runs this file (manifest.json's entry point), so what is installed in Claude
never changes when the code is updated, and its tool approvals stay. update_extension
(server.py) puts newer code in VERSIONS_DIR and records it in CURRENT_FILE after checking
that it imports with this Python and these packages. This file only picks a folder:

- the newer version from CURRENT_FILE if it's newer than the installed one and complete,
- otherwise the installed code next to this file (also after a manual install of a newer .mcpb).

Keep this file small and stable: an installed launcher only changes with a manual install.
"""

import json
import os
import re
import runpy
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
UPDATES_DIR = Path(os.getenv("GARMIN_MCP_HOME", Path.home() / ".garmin-mcp"))
VERSIONS_DIR = UPDATES_DIR / "versions"
CURRENT_FILE = UPDATES_DIR / "current.json"
NEEDED = ("server.py", "manifest.json")


def version_key(v: str) -> tuple[int, ...]:
    """'1.4.0' -> (1, 4, 0, 1, 0); a test version sorts before its release:
    '1.4.0-beta.2' -> (1, 4, 0, 0, 2). Also used by server.py's update check."""
    main_part, _, pre = v.strip().lstrip("v").partition("-")
    nums = [int(x) for x in re.findall(r"\d+", main_part)[:3]]
    nums += [0] * (3 - len(nums))
    return (*nums, 0 if pre else 1, int((re.findall(r"\d+", pre) or [0])[-1]))


def version_of(folder: Path) -> tuple[int, ...]:
    try:
        return version_key(json.loads((folder / "manifest.json").read_text(encoding="utf-8"))["version"])
    except Exception:  # noqa: BLE001
        return (0, 0, 0)


def pick() -> Path:
    try:
        cur = json.loads(CURRENT_FILE.read_text(encoding="utf-8"))
        folder = (VERSIONS_DIR / cur["version"]).resolve()
        if (folder.parent == VERSIONS_DIR.resolve() and all((folder / f).is_file() for f in NEEDED)
                and version_of(folder) > version_of(HERE)):
            return folder
    except Exception:  # noqa: BLE001
        pass  # nothing fetched yet, or unreadable: run the installed code
    return HERE


def main() -> None:
    code = pick()
    os.environ["GARMIN_MCP_LAUNCHER"] = str(HERE)  # tells server.py it can update itself
    sys.path.insert(0, str(code))
    runpy.run_path(str(code / "server.py"), run_name="__main__")


if __name__ == "__main__":
    main()
