# Contributing to Adobe MCP

First-hand Windows setup reports are welcome, especially for After Effects CEP and Premiere Pro UXP. Use [GitHub Issues](https://github.com/MTrong2004/adobe-mcp/issues) for a reproducible problem or a workflow you want the project to support.

## Report a problem

- Include the Adobe app and version, Windows version, MCP client, and connection type (COM, CEP, or UXP).
- List the steps, expected result, actual result, and whether the [live smoke check](docs/TESTING.md) passed.
- Share the tool name, sanitized arguments, and the error code. Remove local paths and project contents. Keep tokens and `.runtime/` files private.

## Submit a change

1. Fork and clone the repository. Run the checks from the checkout root.
2. Make one focused change and preserve existing tool names and argument contracts unless the change explicitly updates them.
3. Run `python scripts/adobe.py test` before opening a pull request. If you change an Adobe operation, run the applicable live check with a scratch document if you have the host.
4. In the pull request, include the commands and results, host version, and any checks you could not run. Document new setup steps if the change needs them.

When adding third-party material, include its source, applicable license and copyright notice, and which parts you used.
