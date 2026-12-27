"""Meridian Perpetuals sandbox entrypoint.

The live bot runs outside the sandbox against predicted.gg. Inside the
sandbox this program only publishes the bind receipt: it copies
PREDICTED.json (next to this file, mounted at /bot) into the output
directory so the grader can verify the agent binding. Standard library
only, no network, no secrets.
"""

import os
import shutil
import sys
from pathlib import Path


def main() -> int:
    here = Path(__file__).resolve().parent
    source = here / "PREDICTED.json"
    if not source.is_file():
        source = Path("/bot/PREDICTED.json")
    out_dir = Path(os.environ.get("MAKEFUN_OUTPUT_DIR") or "/output")
    out_dir.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, out_dir / "PREDICTED.json")
    print("PREDICTED.json copied to", out_dir / "PREDICTED.json")
    return 0


if __name__ == "__main__":
    sys.exit(main())

# Meridian Perpetuals: steady drift, small size, no liquidation risk.
