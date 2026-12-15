"""Build the .plugin archive that Cowork installs."""

import json
import zipfile
from pathlib import Path

from . import common

#: What a plugin package holds, relative to the plugin root.
PACKAGE_PATHS = (".claude-plugin", "commands", "hooks", "prompts", "src", "tokendiet.py", "README.md", "LICENSE")
#: Folders whose files Cowork offers the user for download, most preferred first.
COWORK_OUTPUTS = (Path("/mnt/user-data/outputs"), Path("/mnt/attach/outputs"))


def cowork_outputs():
    return next((d for d in COWORK_OUTPUTS if d.is_dir()), Path.cwd())


def build_package(dest, threshold, reduce_output):
    """Zip the plugin with the settings baked into defaults.json."""
    root = common.PLUGIN_ROOT
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as zf:
        for name in PACKAGE_PATHS:
            top = root / name
            files = [top] if top.is_file() else sorted(f for f in top.rglob("*") if f.is_file())
            for f in files:
                rel = f.relative_to(root)
                if "__pycache__" in rel.parts or f.name == ".DS_Store" or f.name.endswith(".test.ts"):
                    continue
                zf.write(f, rel.as_posix())
        zf.writestr("defaults.json", json.dumps({"compact_at": threshold, "reduce_output": reduce_output}) + "\n")
