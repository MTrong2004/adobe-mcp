# Adobe MCP

Use Claude Code or another Model Context Protocol (MCP) client to inspect and edit Photoshop documents, After Effects compositions, and Premiere Pro timelines on Windows. This independently maintained project runs one local MCP server per app. Adobe applications are installed separately.

| App | Tools | Connection | Verification |
| --- | ---: | --- | --- |
| [Photoshop](photoshop/) | 51 | COM / ExtendScript | Live Photoshop 28.0.0 |
| [After Effects](aftereffects/) | 20 | CEP panel and local bridge | MCP protocol and automated adapter tests |
| [Premiere Pro](premiere/) | 18 | UXP panel and local bridge | MCP protocol and automated adapter tests |

Photoshop also has an experimental [opt-in UXP integration](photoshop/UXP-SETUP.md) using loopback port 8766. The tool count above is for the default registration.

## Get started with Photoshop

Install [Python 3.11 or later](https://www.python.org/downloads/windows/), [uv](https://docs.astral.sh/uv/getting-started/installation/), and desktop Photoshop. Run these commands in PowerShell from the checkout root.

```powershell
git clone https://github.com/MTrong2004/adobe-mcp.git
Set-Location adobe-mcp
python scripts/adobe.py doctor --json
uv run --script scripts/mcp_smoke.py --app photoshop --live
```

The live check may launch Photoshop. It verifies that the MCP client can list tools and read the running application's version. The first run can download the pinned Python dependencies.

Register the server from your Claude Code working directory. Resolve the server path from the checkout first if your working directory is elsewhere.

```powershell
$photoshopServer = (Resolve-Path 'photoshop/server.py').Path
claude mcp add --scope local adobe-photoshop -- (Get-Command uv).Source run --script $photoshopServer
claude mcp list
```

For a client that accepts `mcpServers` JSON, run `python scripts/adobe.py config --app photoshop` and copy the generated absolute paths into its configuration. Follow the [demo walkthrough](docs/PHOTOSHOP-DEMO.md) for a first edit and JPEG export.

## Set up After Effects or Premiere Pro

Follow the [Windows deployment guide](docs/DEPLOYMENT.md) to install the matching panel, start its bridge, and run a live check. Premiere's bundled plugin requires version 26.0 or later and is loaded with Adobe UXP Developer Tool. After Effects requires a host with CEP 12 support. The panels use separate loopback ports (8767 for After Effects and 8768 for Premiere Pro) and local tokens.

If a write reports `outcome_unknown`, inspect the document or file before retrying. Try edits in a scratch project first. See [Photoshop security settings](photoshop/SECURITY.md) to disable raw ExtendScript execution for a client.

## Testing and contributing

Run `python scripts/adobe.py test` with Node.js on PATH for Python tests, panel tests, and the real MCP stdio checks. The [testing guide](docs/TESTING.md) describes the separate end-to-end and live-host checks. See [CONTRIBUTING.md](CONTRIBUTING.md) to report a setup issue, share a reproducible workflow, or submit a change.

## License

[MIT](LICENSE). See [references and attribution](docs/REFERENCES.md) for the original Photoshop server and API documentation.
