# Releasing Adobe MCP

Run the [test suite](TESTING.md) and record the results for the commit being released. The source release contains all three integrations. The MCP bundle currently covers Photoshop on Windows, which can connect directly without a CEP or UXP panel. Raw ExtendScript is disabled in the bundle.

1. Set the same release version in both files under `packaging/photoshop/`.
2. Run `python scripts/package_photoshop.py` from the checkout root. It writes the bundle and Registry metadata to `.runtime/release/`.
3. Test the actual bundle on Windows with a compatible MCPB client and desktop Photoshop. Open a scratch document and verify that the client can inspect it.
4. Publish the corresponding GitHub Release and attach the generated `.mcpb` file. Keep its filename unchanged so that the link and SHA-256 in `server.json` match the asset.
5. Verify the public asset is downloadable. From the output directory, authenticate as the repository owner and run `mcp-publisher publish` using the generated `server.json`.

See the [MCPB manifest specification](https://github.com/modelcontextprotocol/mcpb/blob/main/MANIFEST.md) and [MCP Registry publishing guide](https://modelcontextprotocol.io/registry/quickstart).
