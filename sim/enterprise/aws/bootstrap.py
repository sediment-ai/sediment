# SPDX-License-Identifier: AGPL-3.0-or-later
"""Render only. This module has no cloud client."""

import json
from pathlib import Path

import yaml


def render():
    root = Path(__file__).parent
    template = yaml.safe_load((root / "watch.yaml").read_text())
    template["Resources"]["Watch"]["Properties"]["Code"]["ZipFile"] = (
        root / "guard.py"
    ).read_text()
    # Inline Lambdas have one index.py. Assemble the same tested modules.
    import ast

    sources = []
    for name in ("guard", "audit", "rescue"):
        tree = ast.parse((root / f"{name}.py").read_text())
        tree.body = [
            node
            for node in tree.body
            if not (isinstance(node, ast.ImportFrom) and node.level)
        ]
        sources.append(ast.unparse(tree))
    template["Resources"]["Recovery"]["Properties"]["Code"]["ZipFile"] = "\n".join(
        sources
    )
    return template


if __name__ == "__main__":
    print(json.dumps(render()))
