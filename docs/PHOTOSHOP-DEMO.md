# Photoshop demo with Claude Code

Use a new Photoshop document and a new output path to walk through an edit without touching existing work. Start with the [Photoshop setup](../README.md#get-started-with-photoshop) and open Claude Code with `adobe-photoshop` connected.

In PowerShell, create a fresh demo directory and copy the printed JPEG path.

```powershell
$demoDir = Join-Path $env:TEMP ('adobe-mcp-demo-' + [guid]::NewGuid())
New-Item -ItemType Directory -Path $demoDir | Out-Null
Join-Path $demoDir 'adobe-mcp-demo.jpg'
```

Give Claude this prompt, replacing `<JPEG path>` with the path above.

> Use only the Adobe Photoshop MCP tools. Create a new 960 × 540 px RGB document named Adobe MCP Demo. Add an editable text layer reading “Made with Adobe MCP” in a contrasting color. Read back the new document's dimensions and layer list, then export it as JPEG to <JPEG path>. Leave the demo document open for inspection. Do not edit any other document or overwrite any file.

For a short recording, show Claude's tool calls and the new document in Photoshop, then open the exported JPEG and show its dimensions. Record only the demo session and hide usernames, unrelated documents, and local paths before sharing.
