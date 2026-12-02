"""Build the Photoshop MCP bundle and its official Registry metadata."""

import hashlib
import json
from pathlib import Path
import sys
import tomllib
import zipfile

ROOT = Path(__file__).resolve().parents[1]
PACKAGING = ROOT / "packaging" / "photoshop"
REPO_URL = "https://github.com/MTrong2004/adobe-mcp"


def build(output: Path) -> None:
    manifest = json.loads((PACKAGING / "manifest.json").read_text(encoding="utf-8"))
    project = tomllib.loads((PACKAGING / "pyproject.toml").read_text(encoding="utf-8"))
    entry = manifest["server"]["entry_point"]
    script_metadata = tomllib.loads("\n".join(
        line.removeprefix("# ").removeprefix("#")
        for line in (ROOT / entry).read_text(encoding="utf-8").split("# ///")[1].splitlines()[1:]
    ))
    version = manifest["version"]
    if (manifest["name"], version) != (project["project"]["name"], project["project"]["version"]):
        raise ValueError("Bundle name and version must match pyproject.toml")
    for key in ("dependencies", "requires-python"):
        if project["project"][key] != script_metadata[key]:
            raise ValueError(f"Bundle {key} must match {entry}")
    if project["tool"]["uv"] != script_metadata["tool"]["uv"]:
        raise ValueError(f"Bundle uv settings must match {entry}")

    output.mkdir(parents=True, exist_ok=True)
    bundle = output / f'{manifest["name"]}-{version}.mcpb'
    with zipfile.ZipFile(bundle, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name in ("manifest.json", "pyproject.toml"):
            archive.write(PACKAGING / name, name)
        for name in (
            "LICENSE", entry, "photoshop/lib.jsx", "photoshop/uxp_tools.py",
            "core/__init__.py", "core/bridge.py", "core/client.py", "core/schemas.py",
        ):
            archive.write(ROOT / name, name)

    registry = {
        "$schema": "https://static.modelcontextprotocol.io/schemas/2025-12-11/server.schema.json",
        "name": "io.github.mtrong2004/adobe-mcp-photoshop",
        "title": manifest["display_name"],
        "description": manifest["description"],
        "repository": {"url": REPO_URL, "source": "github"},
        "version": version,
        "packages": [{
            "registryType": "mcpb",
            "identifier": f"{REPO_URL}/releases/download/v{version}/{bundle.name}",
            "fileSha256": hashlib.sha256(bundle.read_bytes()).hexdigest(),
            "transport": {"type": "stdio"},
        }],
    }
    (output / "server.json").write_text(json.dumps(registry, indent=2) + "\n", encoding="utf-8")
    print(bundle)


if __name__ == "__main__":
    build(Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / ".runtime" / "release")
