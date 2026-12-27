# EyeScope

Search and rough-cut your EyeScope library from Claude, Cursor, and Codex. Ask for a moment by what is said or what is on screen, keep the results you like, and build a rough cut from them.

The plugin starts a small MCP server on your computer. It talks only to the EyeScope app on the same machine.

## Requirements

- The [EyeScope](https://eyescope.io) desktop app for macOS or Windows, opened at least once.
- An EyeScope account, signed in on that app.
- An AI client that runs on the same computer. Cloud agents cannot reach the server.

You can connect your client before you open EyeScope. The tool list loads either way. The first tool call opens the app when it can; otherwise it asks you to open it, and you can try again without reconnecting. If you are signed out, the call returns a sign-in link.

## Privacy Policy

The server runs on your computer and only accepts connections from it. Video files are never sent. The AI client you connect receives what its tool calls return: clip and project names, times, descriptions, tags, and, when it asks for them, transcript lines and file paths. That client's own privacy policy covers what it does with them. Signing in uses your EyeScope account.

No plugin file contains a token. The server reads a credential that the app keeps in your user folder, and sends it only to the app on this computer.

How EyeScope collects, uses, stores, shares, and keeps data, and how to contact us: https://eyescope.io/privacy-policy

## What is in this repository

The repository root is the plugin. The server is `eyescope_mcp.py`, plain Python with no dependencies. `eyescope-mcp` (macOS) and `eyescope-mcp.cmd` (Windows) find the Python that EyeScope already installed and run it. `catalog.json` is the tool list the server answers with while EyeScope is closed.

| Client | Files |
| --- | --- |
| Claude | `.claude-plugin/plugin.json`, `.mcp.json` |
| Cursor | `.cursor-plugin/plugin.json`, `.cursor-plugin/mcp.json` |
| Codex | `plugin.json`, `mcp.json`; older versions read `.codex-plugin/plugin.json`, `.codex-mcp.json` |

The bundle for the MCP registry is a release asset, not a file in this tree: [eyescope.mcpb](https://github.com/llamalox/eyescope-mcp/releases/download/v0.1.4/eyescope.mcpb).

## Release notes

**0.1.4**

- Connecting and listing tools work while EyeScope is closed. Before, listing tools failed.
- You can open or restart EyeScope without reconnecting the client.
- Every tool says whether it only reads or also changes your library.
- Signed-out calls return a sign-in link.

**0.1.3**

- Tools require a signed-in EyeScope account.
- Listing tools works after connecting to a running app.

## License

[MIT](LICENSE)
