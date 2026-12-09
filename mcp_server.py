#!/usr/bin/env python3
"""OpusNexus AI - Python MCP Server (stdio JSON-RPC 2.0) for the RAG Index.

Allows MCP-compatible clients such as VS Code (Copilot / MCP) and Claude Code
to query the OpusNexus SQLite FTS5 RAG index directly over stdio without
external MCP package dependencies.
"""

import argparse
import json
import os
import sys

REPO_DIR = os.path.dirname(os.path.abspath(__file__))
if REPO_DIR not in sys.path:
    sys.path.insert(0, REPO_DIR)

import rag_engine  # noqa: E402


SERVER_INFO = {
    "name": "opusnexus-rag",
    "version": "1.0.0",
}

SUPPORTED_PROTOCOL_VERSION = "2024-11-05"


def _default_db_path():
    return os.path.join(REPO_DIR, "instance", "rag_index.db")


def _tool_definitions():
    return [
        {
            "name": "rag_search",
            "description": (
                "Search the OpusNexus AI RAG knowledge base using FTS5 BM25 (+ optional vector) "
                "across all or selected collections. Returns ranked document excerpts with file paths and sections."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Natural language question or keyword search query."
                    },
                    "collections": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional list of collection slugs to restrict search. Omit to search all accessible collections."
                    },
                    "top_k": {
                        "type": "integer",
                        "description": "Maximum number of chunks to return (default 8, max 30).",
                        "default": 8
                    },
                    "max_chars": {
                        "type": "integer",
                        "description": "Maximum total characters across returned chunks (default 18000).",
                        "default": 18000
                    }
                },
                "required": ["query"]
            }
        },
        {
            "name": "rag_list_collections",
            "description": "List all indexed RAG collections with their slug, name, scope, document count, and chunk count.",
            "inputSchema": {
                "type": "object",
                "properties": {}
            }
        },
        {
            "name": "rag_list_documents",
            "description": "List all indexed documents in a specific RAG collection.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "collection_slug": {
                        "type": "string",
                        "description": "The slug of the RAG collection (from rag_list_collections)."
                    }
                },
                "required": ["collection_slug"]
            }
        },
        {
            "name": "rag_get_document",
            "description": "Retrieve all indexed text chunks for a specific document in a RAG collection.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "collection_slug": {
                        "type": "string",
                        "description": "The slug of the RAG collection."
                    },
                    "rel_path": {
                        "type": "string",
                        "description": "The relative path of the document within the collection (from rag_list_documents or rag_search)."
                    }
                },
                "required": ["collection_slug", "rel_path"]
            }
        },
        {
            "name": "rag_index_stats",
            "description": "Get overall statistics for the OpusNexus RAG index (collections, documents, chunks, database size).",
            "inputSchema": {
                "type": "object",
                "properties": {}
            }
        }
    ]


def _execute_tool(name, arguments, db_path, username=None, is_admin=True):
    args = arguments or {}

    if name == "rag_list_collections":
        cols = rag_engine.list_collections(
            username=username,
            include_global=True,
            db_path=db_path
        )
        return json.dumps(cols, indent=2, default=str)

    if name == "rag_list_documents":
        slug = (args.get("collection_slug") or "").strip()
        if not slug:
            raise ValueError("collection_slug is required")
        docs = rag_engine.list_collection_documents(slug, db_path=db_path)
        return json.dumps(docs, indent=2, default=str)

    if name == "rag_get_document":
        slug = (args.get("collection_slug") or "").strip()
        rel_path = (args.get("rel_path") or "").strip()
        if not slug or not rel_path:
            raise ValueError("collection_slug and rel_path are required")
        rag_engine.init_rag_db(db_path)
        with rag_engine._connect(db_path) as conn:
            rows = conn.execute(
                """SELECT c.chunk_index, c.section_title, c.content, d.filename, d.rel_path, col.slug AS collection_slug
                   FROM chunks c
                   JOIN documents d ON d.id = c.document_id
                   JOIN collections col ON col.id = c.collection_id
                   WHERE col.slug = ? AND d.rel_path = ?
                   ORDER BY c.chunk_index ASC""",
                (slug, rel_path)
            ).fetchall()
        if not rows:
            return f"Document '{rel_path}' not found in collection '{slug}'."
        parts = [f"# {rows[0]['filename']} ({slug} / {rel_path})\n"]
        for r in rows:
            sec = f"## {r['section_title']}\n" if r["section_title"] else ""
            parts.append(f"{sec}{r['content']}")
        return "\n\n".join(parts)

    if name == "rag_index_stats":
        stats = rag_engine.get_index_stats(db_path=db_path)
        return json.dumps(stats, indent=2, default=str)

    if name == "rag_search":
        query = (args.get("query") or "").strip()
        if not query:
            raise ValueError("query is required")
        top_k = max(1, min(30, int(args.get("top_k") or 8)))
        max_chars = max(1000, min(100000, int(args.get("max_chars") or 18000)))
        requested_cols = args.get("collections") or []
        if not requested_cols:
            cols = rag_engine.list_collections(
                username=username,
                include_global=True,
                db_path=db_path
            )
            requested_cols = [c["slug"] for c in cols]
        hits = rag_engine.search_collections(
            requested_cols,
            query,
            top_k=top_k,
            max_chars=max_chars,
            db_path=db_path,
            username=username,
            is_admin=is_admin
        )
        if not hits:
            return f"No matching results found in RAG index for query: {query}"
        formatted = []
        for idx, h in enumerate(hits, 1):
            sec = f" | Section: {h['section_title']}" if h.get("section_title") else ""
            formatted.append(
                f"[{idx}] {h['filename']} (collection: {h['collection_slug']}, path: {h['rel_path']}{sec}, score: {h['score']})\n"
                f"{h['content']}"
            )
        return "\n\n---\n\n".join(formatted)

    raise ValueError(f"Unknown tool: {name}")


def _make_response(req_id, result=None, error=None):
    resp = {"jsonrpc": "2.0", "id": req_id}
    if error is not None:
        resp["error"] = error
    else:
        resp["result"] = result
    return resp


def handle_request(req, db_path, username=None, is_admin=True):
    method = req.get("method")
    req_id = req.get("id")
    params = req.get("params") or {}

    # Notifications have no id and expect no response
    if req_id is None:
        return None

    if method == "initialize":
        client_ver = params.get("protocolVersion") or SUPPORTED_PROTOCOL_VERSION
        return _make_response(req_id, {
            "protocolVersion": client_ver,
            "capabilities": {
                "tools": {"listChanged": False},
                "resources": {"subscribe": False, "listChanged": False},
            },
            "serverInfo": SERVER_INFO,
        })

    if method == "ping":
        return _make_response(req_id, {})

    if method == "tools/list":
        return _make_response(req_id, {"tools": _tool_definitions()})

    if method == "tools/call":
        tool_name = params.get("name", "")
        arguments = params.get("arguments") or {}
        try:
            text_out = _execute_tool(tool_name, arguments, db_path, username=username, is_admin=is_admin)
            return _make_response(req_id, {
                "content": [{"type": "text", "text": text_out}],
                "isError": False,
            })
        except Exception as exc:
            return _make_response(req_id, {
                "content": [{"type": "text", "text": f"Error: {exc}"}],
                "isError": True,
            })

    if method == "resources/list":
        cols = rag_engine.list_collections(username=username, include_global=True, db_path=db_path)
        resources = [
            {
                "uri": f"rag://collection/{c['slug']}",
                "name": c["name"],
                "description": c.get("description") or f"RAG collection ({c.get('doc_count', 0)} docs)",
                "mimeType": "application/json",
            }
            for c in cols
        ]
        return _make_response(req_id, {"resources": resources})

    if method == "resources/read":
        uri = params.get("uri", "")
        prefix = "rag://collection/"
        if not uri.startswith(prefix):
            return _make_response(req_id, error={"code": -32602, "message": f"Unsupported resource URI: {uri}"})
        slug = uri[len(prefix):]
        docs = rag_engine.list_collection_documents(slug, db_path=db_path)
        return _make_response(req_id, {
            "contents": [{
                "uri": uri,
                "mimeType": "application/json",
                "text": json.dumps(docs, indent=2, default=str),
            }]
        })

    return _make_response(req_id, error={"code": -32601, "message": f"Method not found: {method}"})


def main():
    parser = argparse.ArgumentParser(description="OpusNexus AI RAG MCP Server (stdio)")
    parser.add_argument("--db-path", default=_default_db_path(), help="Path to rag_index.db")
    parser.add_argument("--username", default=None, help="Optional username to scope private collections")
    parser.add_argument("--non-admin", action="store_true", help="Restrict to global/common + owned collections")
    args = parser.parse_args()

    db_path = os.path.abspath(args.db_path)
    rag_engine.init_rag_db(db_path)
    is_admin = not args.non_admin

    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError as exc:
            err_resp = _make_response(None, error={"code": -32700, "message": f"Parse error: {exc}"})
            sys.stdout.write(json.dumps(err_resp) + "\n")
            sys.stdout.flush()
            continue

        resp = handle_request(req, db_path, username=args.username, is_admin=is_admin)
        if resp is not None:
            sys.stdout.write(json.dumps(resp) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
