# OpusNexus AI — RAG MCP Server Setup

`mcp_server.py` exposes the OpusNexus SQLite FTS5 RAG index (`instance/rag_index.db`) over the **Model Context Protocol (MCP)** using stdio JSON-RPC 2.0 with zero external MCP package dependencies.

## Exposed Tools
- `rag_search` — Search across all or specified RAG collections (`query`, `collections`, `top_k`, `max_chars`).
- `rag_list_collections` — List all indexed RAG collections and counts.
- `rag_list_documents` — List indexed documents in a collection.
- `rag_get_document` — Retrieve all indexed chunks for a document.
- `rag_index_stats` — View overall RAG index statistics.

## Connect from Claude Code
```bash
claude mcp add opusnexus-rag -- /Users/gpjuson/projects/opusnexus-ai/venv/bin/python /Users/gpjuson/projects/opusnexus-ai/mcp_server.py
```

Or add to `.mcp.json` in your project:
```json
{
  "mcpServers": {
    "opusnexus-rag": {
      "command": "/Users/gpjuson/projects/opusnexus-ai/venv/bin/python",
      "args": ["/Users/gpjuson/projects/opusnexus-ai/mcp_server.py"]
    }
  }
}
```

## Connect from VS Code
Add to `.vscode/mcp.json` (or your VS Code User `mcp.json`):
```json
{
  "servers": {
    "opusnexus-rag": {
      "type": "stdio",
      "command": "/Users/gpjuson/projects/opusnexus-ai/venv/bin/python",
      "args": ["/Users/gpjuson/projects/opusnexus-ai/mcp_server.py"]
    }
  }
}
```
