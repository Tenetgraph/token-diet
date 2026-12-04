"""Token Diet entrypoint. The implementation lives in src/token_diet/."""

import sys
from pathlib import Path

if __name__ == "__main__":
    # Claude runs this file directly from the plugin directory.
    sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

    from token_diet.cli import main

    raise SystemExit(main())
