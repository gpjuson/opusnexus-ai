"""OpusNexus AI - Lightweight SQLite RAG Engine (FTS5 Hybrid Search + Incremental Scanner).

Stores indexed knowledge-base collections, document hashes, structure-aware chunks,
and an FTS5 full-text index (+ optional vector embeddings) in `instance/rag_index.db`.
"""

import os
import re
import json
import math
import time
import shutil
import hashlib
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime


SUPPORTED_RAG_EXTENSIONS = {
    ".docx", ".xlsx", ".xls", ".pdf", ".csv", ".md", ".txt",
    ".json", ".xml", ".yaml", ".yml", ".sql", ".html", ".htm",
    ".java", ".py", ".b", ".bp", ".h", ".sh", ".ksh",
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg",
}

EXCLUDED_DIR_NAMES = {
    "workflow_workspace", "exports", "bulk_test_out",
    "__pycache__", ".git", "node_modules", ".venv", "venv", "_archive",
}

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg"}


def get_default_rag_db_path():
    inst_dir = os.path.abspath("instance")
    os.makedirs(inst_dir, exist_ok=True)
    return os.path.join(inst_dir, "rag_index.db")


def _connect(db_path=None):
    path = db_path or get_default_rag_db_path()
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_rag_db(db_path=None):
    """Initialize SQLite tables and FTS5 virtual table if they do not exist."""
    with _connect(db_path) as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS collections (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                slug TEXT UNIQUE NOT NULL,
                name TEXT NOT NULL,
                scope TEXT NOT NULL DEFAULT 'user',
                owner TEXT NOT NULL DEFAULT '',
                folder_path TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '',
                last_indexed_at TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS documents (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                collection_id INTEGER NOT NULL REFERENCES collections(id) ON DELETE CASCADE,
                rel_path TEXT NOT NULL,
                abs_path TEXT NOT NULL,
                filename TEXT NOT NULL,
                ext TEXT NOT NULL,
                sha256 TEXT NOT NULL,
                mtime REAL NOT NULL DEFAULT 0,
                size_bytes INTEGER NOT NULL DEFAULT 0,
                chunk_count INTEGER NOT NULL DEFAULT 0,
                has_image INTEGER NOT NULL DEFAULT 0,
                indexed_at TEXT NOT NULL,
                UNIQUE(collection_id, rel_path)
            );

            CREATE TABLE IF NOT EXISTS chunks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                document_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
                collection_id INTEGER NOT NULL REFERENCES collections(id) ON DELETE CASCADE,
                chunk_index INTEGER NOT NULL,
                section_title TEXT NOT NULL DEFAULT '',
                content TEXT NOT NULL,
                char_count INTEGER NOT NULL DEFAULT 0,
                embedding_json TEXT NOT NULL DEFAULT ''
            );

            CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
                chunk_id UNINDEXED,
                collection_id UNINDEXED,
                filename,
                section_title,
                content,
                tokenize='porter unicode61'
            );

            CREATE TABLE IF NOT EXISTS rag_settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS common_kb_versions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                collection_id INTEGER NOT NULL REFERENCES collections(id) ON DELETE CASCADE,
                rel_path TEXT NOT NULL,
                filename TEXT NOT NULL,
                sha256 TEXT NOT NULL,
                version INTEGER NOT NULL DEFAULT 1,
                uploaded_by TEXT NOT NULL DEFAULT '',
                uploaded_at TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'active',
                archive_path TEXT NOT NULL DEFAULT '',
                notes TEXT NOT NULL DEFAULT ''
            );
        """)


def _compute_sha256(file_path):
    h = hashlib.sha256()
    with open(file_path, "rb") as f:
        for block in iter(lambda: f.read(65536), b""):
            h.update(block)
    return h.hexdigest()


def make_collection_slug(scope, owner, name):
    clean = re.sub(r"[^a-zA-Z0-9_-]+", "_", (name or "default").strip().lower()).strip("_") or "default"
    if scope in ("global", "common"):
        return f"{scope}:{clean}"
    clean_owner = re.sub(r"[^a-zA-Z0-9_-]+", "_", (owner or "user").strip().lower()).strip("_") or "user"
    return f"user:{clean_owner}:{clean}"


def ensure_collection(name, scope, owner, folder_path, description="", slug=None, db_path=None):
    """Create or update a Knowledge Base collection record."""
    init_rag_db(db_path)
    now = datetime.utcnow().isoformat()
    col_slug = slug or make_collection_slug(scope, owner, name)
    abs_folder = os.path.abspath(folder_path)
    os.makedirs(abs_folder, exist_ok=True)

    with _connect(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM collections WHERE slug = ? OR folder_path = ?",
            (col_slug, abs_folder)
        ).fetchone()
        if row:
            conn.execute(
                "UPDATE collections SET name = ?, folder_path = ?, description = COALESCE(NULLIF(?, ''), description) WHERE id = ?",
                (name, abs_folder, description, row["id"])
            )
            return dict(conn.execute("SELECT * FROM collections WHERE id = ?", (row["id"],)).fetchone())
        cur = conn.execute(
            """INSERT INTO collections (slug, name, scope, owner, folder_path, description, last_indexed_at, created_at)
               VALUES (?, ?, ?, ?, ?, ?, '', ?)""",
            (col_slug, name, scope, owner if scope == "user" else "*", abs_folder, description or "", now)
        )
        return dict(conn.execute("SELECT * FROM collections WHERE id = ?", (cur.lastrowid,)).fetchone())


def list_collections(username=None, include_global=True, db_path=None):
    """List collections visible to a user (or all global + user collections) with doc/chunk counts."""
    init_rag_db(db_path)
    with _connect(db_path) as conn:
        if username is None:
            rows = conn.execute("SELECT * FROM collections ORDER BY scope ASC, name ASC").fetchall()
        elif include_global:
            rows = conn.execute(
                "SELECT * FROM collections WHERE scope IN ('global', 'common') OR (scope = 'user' AND owner = ?) ORDER BY scope ASC, name ASC",
                (username,)
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM collections WHERE scope = 'user' AND owner = ? ORDER BY name ASC",
                (username,)
            ).fetchall()

        results = []
        for r in rows:
            stats = conn.execute(
                "SELECT COUNT(*) AS doc_count, COALESCE(SUM(chunk_count), 0) AS chunk_count, COALESCE(SUM(size_bytes), 0) AS total_bytes FROM documents WHERE collection_id = ?",
                (r["id"],)
            ).fetchone()
            item = dict(r)
            item["doc_count"] = int(stats["doc_count"] or 0)
            item["chunk_count"] = int(stats["chunk_count"] or 0)
            item["total_bytes"] = int(stats["total_bytes"] or 0)
            results.append(item)
        return results


def get_collection_by_slug(slug, db_path=None):
    init_rag_db(db_path)
    with _connect(db_path) as conn:
        row = conn.execute("SELECT * FROM collections WHERE slug = ?", (slug,)).fetchone()
        return dict(row) if row else None


def list_collection_documents(slug, db_path=None):
    init_rag_db(db_path)
    with _connect(db_path) as conn:
        col = conn.execute("SELECT id FROM collections WHERE slug = ?", (slug,)).fetchone()
        if not col:
            return []
        rows = conn.execute(
            "SELECT id, rel_path, filename, ext, size_bytes, chunk_count, has_image, indexed_at FROM documents WHERE collection_id = ? ORDER BY rel_path ASC",
            (col["id"],)
        ).fetchall()
        return [dict(r) for r in rows]


def delete_collection(slug, db_path=None):
    init_rag_db(db_path)
    with _connect(db_path) as conn:
        col = conn.execute("SELECT id FROM collections WHERE slug = ?", (slug,)).fetchone()
        if not col:
            return False
        conn.execute("DELETE FROM chunks_fts WHERE collection_id = ?", (col["id"],))
        conn.execute("DELETE FROM collections WHERE id = ?", (col["id"],))
        return True


def delete_document_from_index(slug, rel_path, db_path=None):
    init_rag_db(db_path)
    with _connect(db_path) as conn:
        col = conn.execute("SELECT id FROM collections WHERE slug = ?", (slug,)).fetchone()
        if not col:
            return False
        doc = conn.execute(
            "SELECT id FROM documents WHERE collection_id = ? AND rel_path = ?",
            (col["id"], rel_path)
        ).fetchone()
        if not doc:
            return False
        chunk_ids = [r["id"] for r in conn.execute("SELECT id FROM chunks WHERE document_id = ?", (doc["id"],)).fetchall()]
        for cid in chunk_ids:
            conn.execute("DELETE FROM chunks_fts WHERE chunk_id = ?", (cid,))
        conn.execute("DELETE FROM documents WHERE id = ?", (doc["id"],))
        return True


def chunk_text(text, max_chars=1400, overlap=200):
    """Split extracted document/code text into structure-aware overlapping chunks."""
    if not text or not text.strip():
        return []

    lines = text.splitlines()
    sections = []
    current_title = ""
    current_buf = []

    heading_re = re.compile(
        r"^(#{1,4}\s+.+|---\s*(?:Page|Sheet|Embedded|Document|Source|File)[^-\n]+---|[A-Z0-9][A-Z0-9\s_.-]{3,60}:)$"
    )

    for line in lines:
        stripped = line.strip()
        if heading_re.match(stripped) and current_buf:
            sections.append((current_title, "\n".join(current_buf).strip()))
            current_title = stripped.strip("#- ").strip()[:120]
            current_buf = [line]
        else:
            if not current_title and heading_re.match(stripped):
                current_title = stripped.strip("#- ").strip()[:120]
            current_buf.append(line)

    if current_buf:
        sections.append((current_title, "\n".join(current_buf).strip()))

    chunks = []
    for sec_title, sec_body in sections:
        if not sec_body:
            continue
        if len(sec_body) <= max_chars:
            chunks.append((sec_title, sec_body))
            continue

        # Split oversized sections on paragraph/line boundaries with overlap
        start = 0
        body_len = len(sec_body)
        while start < body_len:
            end = min(start + max_chars, body_len)
            if end < body_len:
                nl = sec_body.rfind("\n", start + int(max_chars * 0.5), end)
                if nl > start:
                    end = nl
            piece = sec_body[start:end].strip()
            if piece:
                chunks.append((sec_title, piece))
            if end >= body_len:
                break
            start = max(end - overlap, start + 1)

    return chunks


def _default_file_reader(abs_path):
    ext = os.path.splitext(abs_path)[1].lower()
    if ext in IMAGE_EXTS:
        fname = os.path.basename(abs_path)
        return f"Image / Architecture Diagram: {fname} (path: {abs_path})", [abs_path]
    with open(abs_path, "r", encoding="utf-8", errors="ignore") as f:
        return f.read(), []


def sync_collection(slug, file_reader_fn=None, embed_fn=None, db_path=None):
    """Incrementally scan a collection's folder_path and update changed/new/deleted files.

    Returns a summary dict: {indexed, skipped, deleted, chunks, errors}.
    """
    init_rag_db(db_path)
    col = get_collection_by_slug(slug, db_path=db_path)
    if not col:
        raise ValueError(f"Knowledge Base collection '{slug}' not found.")

    folder_path = col["folder_path"]
    if not os.path.isdir(folder_path):
        os.makedirs(folder_path, exist_ok=True)

    reader = file_reader_fn or _default_file_reader
    now = datetime.utcnow().isoformat()
    summary = {"slug": slug, "indexed": 0, "skipped": 0, "deleted": 0, "chunks": 0, "errors": []}

    # Discover eligible files on disk
    disk_files = {}
    for root, dirs, files in os.walk(folder_path):
        dirs[:] = [d for d in dirs if d not in EXCLUDED_DIR_NAMES and not d.startswith(".")]
        for fname in sorted(files):
            if fname.startswith(".") or fname.startswith("~$"):
                continue
            ext = os.path.splitext(fname)[1].lower()
            if ext not in SUPPORTED_RAG_EXTENSIONS:
                continue
            abs_p = os.path.join(root, fname)
            rel_p = os.path.relpath(abs_p, folder_path).replace("\\", "/")
            disk_files[rel_p] = abs_p

    with _connect(db_path) as conn:
        existing_rows = conn.execute(
            "SELECT id, rel_path, sha256, chunk_count FROM documents WHERE collection_id = ?",
            (col["id"],)
        ).fetchall()
        existing_map = {r["rel_path"]: dict(r) for r in existing_rows}

        # Prune deleted files
        for rel_p, doc_info in existing_map.items():
            if rel_p not in disk_files:
                cids = [r["id"] for r in conn.execute("SELECT id FROM chunks WHERE document_id = ?", (doc_info["id"],)).fetchall()]
                for cid in cids:
                    conn.execute("DELETE FROM chunks_fts WHERE chunk_id = ?", (cid,))
                conn.execute("DELETE FROM documents WHERE id = ?", (doc_info["id"],))
                summary["deleted"] += 1

        # Index new or modified files
        for rel_p, abs_p in disk_files.items():
            try:
                stat = os.stat(abs_p)
                sha = _compute_sha256(abs_p)
                prev = existing_map.get(rel_p)
                if prev and prev["sha256"] == sha:
                    summary["skipped"] += 1
                    summary["chunks"] += int(prev["chunk_count"] or 0)
                    continue

                ext = os.path.splitext(abs_p)[1].lower()
                fname = os.path.basename(abs_p)
                extracted_text, extracted_imgs = reader(abs_p)
                has_img = 1 if (ext in IMAGE_EXTS or bool(extracted_imgs)) else 0

                if ext in IMAGE_EXTS:
                    searchable_img_meta = (
                        f"Diagram / Image Artefact: {fname}\n"
                        f"Relative Path: {rel_p}\n"
                        f"Keywords: {re.sub(r'[^a-zA-Z0-9]+', ' ', os.path.splitext(fname)[0])}\n"
                    )
                    extracted_text = f"{searchable_img_meta}\n{extracted_text or ''}".strip()

                text_chunks = chunk_text(extracted_text or "")
                if not text_chunks and extracted_text:
                    text_chunks = [(fname, extracted_text[:1400])]

                # Remove old document + chunks if updating
                if prev:
                    old_cids = [r["id"] for r in conn.execute("SELECT id FROM chunks WHERE document_id = ?", (prev["id"],)).fetchall()]
                    for cid in old_cids:
                        conn.execute("DELETE FROM chunks_fts WHERE chunk_id = ?", (cid,))
                    conn.execute("DELETE FROM documents WHERE id = ?", (prev["id"],))

                cur_doc = conn.execute(
                    """INSERT INTO documents
                       (collection_id, rel_path, abs_path, filename, ext, sha256, mtime, size_bytes, chunk_count, has_image, indexed_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (col["id"], rel_p, abs_p, fname, ext, sha, stat.st_mtime, stat.st_size, len(text_chunks), has_img, now)
                )
                doc_id = cur_doc.lastrowid

                for idx, (sec_title, body) in enumerate(text_chunks):
                    emb_json = ""
                    if embed_fn:
                        try:
                            vec = embed_fn(body[:2000])
                            if vec:
                                emb_json = json.dumps(vec)
                        except Exception:
                            emb_json = ""

                    cur_chunk = conn.execute(
                        """INSERT INTO chunks
                           (document_id, collection_id, chunk_index, section_title, content, char_count, embedding_json)
                           VALUES (?, ?, ?, ?, ?, ?, ?)""",
                        (doc_id, col["id"], idx, sec_title or "", body, len(body), emb_json)
                    )
                    cid = cur_chunk.lastrowid
                    conn.execute(
                        "INSERT INTO chunks_fts (chunk_id, collection_id, filename, section_title, content) VALUES (?, ?, ?, ?, ?)",
                        (cid, col["id"], fname, sec_title or "", body)
                    )

                summary["indexed"] += 1
                summary["chunks"] += len(text_chunks)
            except Exception as e:
                summary["errors"].append(f"{rel_p}: {e}")

        conn.execute("UPDATE collections SET last_indexed_at = ? WHERE id = ?", (now, col["id"]))

    return summary


def _build_fts_query(query_text, max_terms=18):
    stopwords = {
        "the", "and", "for", "with", "that", "this", "from", "into", "your", "are",
        "was", "were", "have", "has", "will", "would", "should", "could", "about",
        "create", "generate", "produce", "convert", "using", "based", "out", "all",
        "please", "file", "files", "document", "documents", "code", "program",
    }
    tokens = re.findall(r"[A-Za-z0-9_]{2,}", query_text or "")
    seen = set()
    kept = []
    for tok in tokens:
        low = tok.lower()
        if low in stopwords or low in seen:
            continue
        seen.add(low)
        kept.append(f'"{tok}"')
        if len(kept) >= max_terms:
            break
    return " OR ".join(kept)


def _cosine_sim(a, b):
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0 or nb == 0:
        return 0.0
    return dot / (na * nb)


def search_collections(collection_slugs, query_text, top_k=8, max_chars=18000, embed_fn=None, db_path=None, username=None, is_admin=False):
    """Search one or more RAG collections using FTS5 BM25 (+ optional vector cosine RRF).

    When username is provided and is_admin is False, restricts results to shared ('global', 'common')
    collections or collections owned by that username.
    """
    init_rag_db(db_path)
    if not collection_slugs:
        return []

    with _connect(db_path) as conn:
        placeholders = ",".join("?" for _ in collection_slugs)
        if username and not is_admin:
            cols = conn.execute(
                f"SELECT id, slug, name FROM collections WHERE slug IN ({placeholders}) AND (scope IN ('global', 'common') OR owner = ?)",
                tuple(collection_slugs) + (username,)
            ).fetchall()
        else:
            cols = conn.execute(
                f"SELECT id, slug, name FROM collections WHERE slug IN ({placeholders})",
                tuple(collection_slugs)
            ).fetchall()
        if not cols:
            return []

        col_ids = [c["id"] for c in cols]
        col_map = {c["id"]: dict(c) for c in cols}
        id_ph = ",".join("?" for _ in col_ids)

        fts_q = _build_fts_query(query_text)
        candidates = []

        if fts_q:
            try:
                rows = conn.execute(
                    f"""SELECT c.id AS chunk_id, c.collection_id, c.section_title, c.content, c.embedding_json,
                               d.filename, d.rel_path, d.abs_path, d.has_image,
                               bm25(chunks_fts) AS bm25_score
                        FROM chunks_fts
                        JOIN chunks c ON c.id = chunks_fts.chunk_id
                        JOIN documents d ON d.id = c.document_id
                        WHERE chunks_fts MATCH ? AND c.collection_id IN ({id_ph})
                        ORDER BY bm25_score ASC
                        LIMIT ?""",
                    (fts_q, *col_ids, max(top_k * 4, 24))
                ).fetchall()
                candidates = [dict(r) for r in rows]
            except Exception:
                candidates = []

        # Fallback if FTS5 returned nothing (e.g., short or symbol-only query)
        if not candidates:
            rows = conn.execute(
                f"""SELECT c.id AS chunk_id, c.collection_id, c.section_title, c.content, c.embedding_json,
                           d.filename, d.rel_path, d.abs_path, d.has_image, 0.0 AS bm25_score
                    FROM chunks c
                    JOIN documents d ON d.id = c.document_id
                    WHERE c.collection_id IN ({id_ph})
                    ORDER BY c.id ASC
                    LIMIT ?""",
                (*col_ids, top_k)
            ).fetchall()
            candidates = [dict(r) for r in rows]

        # Optional hybrid re-ranking if embeddings exist
        query_vec = None
        if embed_fn and any(c.get("embedding_json") for c in candidates):
            try:
                query_vec = embed_fn((query_text or "")[:2000])
            except Exception:
                query_vec = None

        scored = []
        for rank_idx, item in enumerate(candidates):
            rrf_score = 1.0 / (60.0 + rank_idx + 1.0)
            if query_vec and item.get("embedding_json"):
                try:
                    vec = json.loads(item["embedding_json"])
                    cos = _cosine_sim(query_vec, vec)
                    rrf_score += max(0.0, cos) * 0.5
                except Exception:
                    pass
            cmeta = col_map.get(item["collection_id"], {})
            scored.append({
                "chunk_id": item["chunk_id"],
                "collection_slug": cmeta.get("slug", ""),
                "collection_name": cmeta.get("name", ""),
                "filename": item["filename"],
                "rel_path": item["rel_path"],
                "abs_path": item["abs_path"],
                "section_title": item["section_title"],
                "content": item["content"],
                "has_image": bool(item["has_image"]),
                "score": round(rrf_score, 4),
            })

        scored.sort(key=lambda x: x["score"], reverse=True)

        selected = []
        total_chars = 0
        for hit in scored:
            if len(selected) >= top_k:
                break
            c_len = len(hit["content"])
            if selected and total_chars + c_len > max_chars:
                break
            selected.append(hit)
            total_chars += c_len

        return selected


# ---------------------------------------------------------------------------
# Settings, Background Index Manager, Diagnostics/Repair & Backups
# ---------------------------------------------------------------------------

def get_rag_setting(key, default=None, db_path=None):
    init_rag_db(db_path)
    with _connect(db_path) as conn:
        row = conn.execute("SELECT value FROM rag_settings WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default


def set_rag_setting(key, value, db_path=None):
    init_rag_db(db_path)
    with _connect(db_path) as conn:
        conn.execute(
            "INSERT INTO rag_settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, str(value)),
        )


def _load_thread_count(db_path=None):
    try:
        val = int(get_rag_setting("thread_count", "4", db_path=db_path) or 4)
        return max(1, min(16, val))
    except Exception:
        return 4


class _IndexManager:
    """Thread-safe background RAG indexing coordinator with pause/resume/stop and multi-threaded extraction."""

    def __init__(self):
        self._lock = threading.Lock()
        self._db_write_lock = threading.Lock()
        self._pause_event = threading.Event()
        self._pause_event.set()
        self._stop_event = threading.Event()
        self._thread = None
        self._state = {
            "status": "idle",
            "thread_count": 4,
            "total_collections": 0,
            "completed_collections": 0,
            "current_collection": "",
            "total_files": 0,
            "processed_files": 0,
            "indexed_files": 0,
            "skipped_files": 0,
            "deleted_files": 0,
            "chunks_count": 0,
            "current_file": "",
            "started_at": None,
            "finished_at": None,
            "last_error": "",
            "errors": [],
            "logs": [],
        }
        self._start_ts = None

    def _log(self, msg):
        ts = datetime.utcnow().strftime("%H:%M:%S")
        with self._lock:
            self._state["logs"].append(f"[{ts}] {msg}")
            if len(self._state["logs"]) > 100:
                self._state["logs"] = self._state["logs"][-100:]

    def get_thread_count(self, db_path=None):
        with self._lock:
            tc = _load_thread_count(db_path)
            self._state["thread_count"] = tc
            return tc

    def set_thread_count(self, count, db_path=None):
        tc = max(1, min(16, int(count)))
        set_rag_setting("thread_count", tc, db_path=db_path)
        with self._lock:
            self._state["thread_count"] = tc
        self._log(f"Worker thread count set to {tc}")
        return tc

    def is_active(self):
        with self._lock:
            return self._state["status"] in ("running", "paused", "stopping")

    def get_status(self, db_path=None):
        with self._lock:
            snap = dict(self._state)
            snap["errors"] = list(self._state["errors"])
            snap["logs"] = list(self._state["logs"])
            snap["thread_count"] = _load_thread_count(db_path) if self._state["status"] == "idle" else self._state["thread_count"]
            if self._start_ts and self._state["status"] in ("running", "paused", "stopping"):
                snap["elapsed_seconds"] = round(time.time() - self._start_ts, 1)
            elif self._start_ts and self._state["finished_at"]:
                snap["elapsed_seconds"] = round(self._end_ts - self._start_ts, 1) if hasattr(self, "_end_ts") else 0.0
            else:
                snap["elapsed_seconds"] = 0.0
            tot = snap["total_files"] or 0
            snap["progress_pct"] = round((snap["processed_files"] / tot) * 100, 1) if tot > 0 else 0.0
            return snap

    def start(self, slugs=None, file_reader_fn=None, embed_fn=None, force_reindex=False, db_path=None):
        with self._lock:
            if self._state["status"] in ("running", "paused", "stopping"):
                return False, "Indexing is already in progress."
            tc = _load_thread_count(db_path)
            self._pause_event.set()
            self._stop_event.clear()
            self._start_ts = time.time()
            self._end_ts = None
            self._state.update({
                "status": "running",
                "thread_count": tc,
                "total_collections": 0,
                "completed_collections": 0,
                "current_collection": "",
                "total_files": 0,
                "processed_files": 0,
                "indexed_files": 0,
                "skipped_files": 0,
                "deleted_files": 0,
                "chunks_count": 0,
                "current_file": "",
                "started_at": datetime.utcnow().isoformat(),
                "finished_at": None,
                "last_error": "",
                "errors": [],
                "logs": [],
            })

        self._log(f"Started background indexing with {tc} worker thread(s)")
        t = threading.Thread(
            target=self._run,
            args=(slugs, file_reader_fn, embed_fn, force_reindex, db_path),
            daemon=True,
        )
        self._thread = t
        t.start()
        return True, "Indexing started."

    def pause(self):
        with self._lock:
            if self._state["status"] != "running":
                return False, "Indexing is not currently running."
            self._pause_event.clear()
            self._state["status"] = "paused"
        self._log("Indexing paused by admin")
        return True, "Indexing paused."

    def resume(self):
        with self._lock:
            if self._state["status"] != "paused":
                return False, "Indexing is not currently paused."
            self._pause_event.set()
            self._state["status"] = "running"
        self._log("Indexing resumed by admin")
        return True, "Indexing resumed."

    def stop(self):
        with self._lock:
            if self._state["status"] not in ("running", "paused"):
                return False, "Indexing is not active."
            self._stop_event.set()
            self._pause_event.set()
            self._state["status"] = "stopping"
        self._log("Stop requested — finishing in-flight tasks...")
        return True, "Stopping indexing."

    def _run(self, slugs, file_reader_fn, embed_fn, force_reindex, db_path):
        reader = file_reader_fn or _default_file_reader
        try:
            init_rag_db(db_path)
            reconciled = reconcile_collection_paths(db_path=db_path)
            if reconciled:
                self._log(f"Remapped {len(reconciled)} collection path(s) to current server root")
            all_cols = list_collections(include_global=True, db_path=db_path)
            if slugs:
                slug_set = set(slugs)
                cols = [c for c in all_cols if c["slug"] in slug_set]
            else:
                cols = all_cols

            # Pre-discover files per collection for accurate progress bar
            col_plans = []
            total_files = 0
            for col in cols:
                folder_path = col["folder_path"]
                disk_files = {}
                if os.path.isdir(folder_path):
                    for root, dirs, files in os.walk(folder_path):
                        dirs[:] = [d for d in dirs if d not in EXCLUDED_DIR_NAMES and not d.startswith(".")]
                        for fname in sorted(files):
                            if fname.startswith(".") or fname.startswith("~$"):
                                continue
                            ext = os.path.splitext(fname)[1].lower()
                            if ext not in SUPPORTED_RAG_EXTENSIONS:
                                continue
                            abs_p = os.path.join(root, fname)
                            rel_p = os.path.relpath(abs_p, folder_path).replace("\\", "/")
                            disk_files[rel_p] = abs_p
                col_plans.append((col, disk_files))
                total_files += len(disk_files)

            with self._lock:
                self._state["total_collections"] = len(col_plans)
                self._state["total_files"] = total_files

            for col, disk_files in col_plans:
                if self._stop_event.is_set():
                    break
                self._pause_event.wait()
                if self._stop_event.is_set():
                    break

                with self._lock:
                    self._state["current_collection"] = col["name"]
                self._log(f"Scanning collection '{col['name']}' ({len(disk_files)} files)")

                with self._db_write_lock:
                    with _connect(db_path) as conn:
                        existing_rows = conn.execute(
                            "SELECT id, rel_path, sha256, chunk_count FROM documents WHERE collection_id = ?",
                            (col["id"],),
                        ).fetchall()
                        existing_map = {r["rel_path"]: dict(r) for r in existing_rows}

                        for rel_p, doc_info in existing_map.items():
                            if rel_p not in disk_files:
                                cids = [r["id"] for r in conn.execute("SELECT id FROM chunks WHERE document_id = ?", (doc_info["id"],)).fetchall()]
                                for cid in cids:
                                    conn.execute("DELETE FROM chunks_fts WHERE chunk_id = ?", (cid,))
                                conn.execute("DELETE FROM documents WHERE id = ?", (doc_info["id"],))
                                with self._lock:
                                    self._state["deleted_files"] += 1

                # Filter files that need extraction vs unchanged
                to_process = []
                for rel_p, abs_p in disk_files.items():
                    if self._stop_event.is_set():
                        break
                    self._pause_event.wait()
                    if self._stop_event.is_set():
                        break
                    try:
                        sha = _compute_sha256(abs_p)
                        prev = existing_map.get(rel_p)
                        if not force_reindex and prev and prev["sha256"] == sha:
                            with self._lock:
                                self._state["skipped_files"] += 1
                                self._state["processed_files"] += 1
                                self._state["chunks_count"] += int(prev["chunk_count"] or 0)
                            continue
                        to_process.append((rel_p, abs_p, sha, prev))
                    except Exception as e:
                        with self._lock:
                            self._state["processed_files"] += 1
                            self._state["errors"].append(f"{rel_p}: {e}")
                            self._state["errors"] = self._state["errors"][-50:]

                def _extract_one(item):
                    rel_p, abs_p, sha, prev = item
                    self._pause_event.wait()
                    if self._stop_event.is_set():
                        return None
                    stat = os.stat(abs_p)
                    ext = os.path.splitext(abs_p)[1].lower()
                    fname = os.path.basename(abs_p)
                    extracted_text, extracted_imgs = reader(abs_p)
                    has_img = 1 if (ext in IMAGE_EXTS or bool(extracted_imgs)) else 0
                    if ext in IMAGE_EXTS:
                        searchable_img_meta = (
                            f"Diagram / Image Artefact: {fname}\n"
                            f"Relative Path: {rel_p}\n"
                            f"Keywords: {re.sub(r'[^a-zA-Z0-9]+', ' ', os.path.splitext(fname)[0])}\n"
                        )
                        extracted_text = f"{searchable_img_meta}\n{extracted_text or ''}".strip()
                    text_chunks = chunk_text(extracted_text or "")
                    if not text_chunks and extracted_text:
                        text_chunks = [(fname, extracted_text[:1400])]

                    chunk_rows = []
                    for idx, (sec_title, body) in enumerate(text_chunks):
                        emb_json = ""
                        if embed_fn:
                            try:
                                vec = embed_fn(body[:2000])
                                if vec:
                                    emb_json = json.dumps(vec)
                            except Exception:
                                emb_json = ""
                        chunk_rows.append((idx, sec_title or "", body, len(body), emb_json))
                    return (rel_p, abs_p, fname, ext, sha, stat.st_mtime, stat.st_size, has_img, prev, chunk_rows)

                with self._lock:
                    max_workers = self._state["thread_count"]

                if to_process and not self._stop_event.is_set():
                    with ThreadPoolExecutor(max_workers=max_workers) as pool:
                        futures = {pool.submit(_extract_one, item): item[0] for item in to_process}
                        for fut in as_completed(futures):
                            rel_p = futures[fut]
                            if self._stop_event.is_set():
                                continue
                            with self._lock:
                                self._state["current_file"] = rel_p
                            try:
                                res = fut.result()
                                if res is None:
                                    continue
                                r_rel, abs_p, fname, ext, sha, mtime, size_b, has_img, prev, chunk_rows = res
                                now_iso = datetime.utcnow().isoformat()
                                with self._db_write_lock:
                                    with _connect(db_path) as conn:
                                        if prev:
                                            old_cids = [r["id"] for r in conn.execute("SELECT id FROM chunks WHERE document_id = ?", (prev["id"],)).fetchall()]
                                            for cid in old_cids:
                                                conn.execute("DELETE FROM chunks_fts WHERE chunk_id = ?", (cid,))
                                            conn.execute("DELETE FROM documents WHERE id = ?", (prev["id"],))
                                        cur_doc = conn.execute(
                                            """INSERT INTO documents
                                               (collection_id, rel_path, abs_path, filename, ext, sha256, mtime, size_bytes, chunk_count, has_image, indexed_at)
                                               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                                            (col["id"], r_rel, abs_p, fname, ext, sha, mtime, size_b, len(chunk_rows), has_img, now_iso),
                                        )
                                        doc_id = cur_doc.lastrowid
                                        for idx, sec_title, body, char_len, emb_json in chunk_rows:
                                            cur_chunk = conn.execute(
                                                """INSERT INTO chunks
                                                   (document_id, collection_id, chunk_index, section_title, content, char_count, embedding_json)
                                                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                                                (doc_id, col["id"], idx, sec_title, body, char_len, emb_json),
                                            )
                                            cid = cur_chunk.lastrowid
                                            conn.execute(
                                                "INSERT INTO chunks_fts (chunk_id, collection_id, filename, section_title, content) VALUES (?, ?, ?, ?, ?)",
                                                (cid, col["id"], fname, sec_title, body),
                                            )
                                with self._lock:
                                    self._state["indexed_files"] += 1
                                    self._state["processed_files"] += 1
                                    self._state["chunks_count"] += len(chunk_rows)
                            except Exception as e:
                                with self._lock:
                                    self._state["processed_files"] += 1
                                    self._state["errors"].append(f"{rel_p}: {e}")
                                    self._state["errors"] = self._state["errors"][-50:]

                with self._db_write_lock:
                    with _connect(db_path) as conn:
                        conn.execute("UPDATE collections SET last_indexed_at = ? WHERE id = ?", (datetime.utcnow().isoformat(), col["id"]))
                with self._lock:
                    self._state["completed_collections"] += 1

            self._end_ts = time.time()
            final_status = "stopped" if self._stop_event.is_set() else "completed"
            with self._lock:
                self._state["status"] = final_status
                self._state["current_file"] = ""
                self._state["finished_at"] = datetime.utcnow().isoformat()
            self._log(f"Indexing {final_status}: {self._state['indexed_files']} indexed, {self._state['skipped_files']} skipped, {self._state['deleted_files']} deleted, {len(self._state['errors'])} errors")
        except Exception as exc:
            self._end_ts = time.time()
            with self._lock:
                self._state["status"] = "error"
                self._state["last_error"] = str(exc)
                self._state["finished_at"] = datetime.utcnow().isoformat()
            self._log(f"Indexing failed: {exc}")


index_manager = _IndexManager()


def get_index_stats(db_path=None):
    init_rag_db(db_path)
    path = db_path or get_default_rag_db_path()
    wal_path = path + "-wal"
    shm_path = path + "-shm"
    db_size = os.path.getsize(path) if os.path.exists(path) else 0
    wal_size = os.path.getsize(wal_path) if os.path.exists(wal_path) else 0
    shm_size = os.path.getsize(shm_path) if os.path.exists(shm_path) else 0

    with _connect(path) as conn:
        col_count = conn.execute("SELECT COUNT(*) FROM collections").fetchone()[0]
        doc_count = conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
        chunk_count = conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
        total_chars = conn.execute("SELECT COALESCE(SUM(char_count), 0) FROM chunks").fetchone()[0]
        emb_count = conn.execute("SELECT COUNT(*) FROM chunks WHERE embedding_json != ''").fetchone()[0]
        page_count = conn.execute("PRAGMA page_count").fetchone()[0]
        page_size = conn.execute("PRAGMA page_size").fetchone()[0]
        freelist_count = conn.execute("PRAGMA freelist_count").fetchone()[0]

    return {
        "db_path": path,
        "db_size_bytes": db_size,
        "wal_size_bytes": wal_size,
        "shm_size_bytes": shm_size,
        "total_size_bytes": db_size + wal_size + shm_size,
        "collections_count": col_count,
        "documents_count": doc_count,
        "chunks_count": chunk_count,
        "total_chars": total_chars,
        "embedded_chunks_count": emb_count,
        "page_count": page_count,
        "page_size": page_size,
        "freelist_count": freelist_count,
        "reclaimable_bytes": freelist_count * page_size,
        "collections": list_collections(include_global=True, db_path=path),
    }


def diagnose_index(db_path=None):
    init_rag_db(db_path)
    path = db_path or get_default_rag_db_path()
    checks = []
    healthy = True

    with _connect(path) as conn:
        integrity_rows = [r[0] for r in conn.execute("PRAGMA integrity_check").fetchall()]
        integrity_ok = (len(integrity_rows) == 1 and integrity_rows[0] == "ok")
        if not integrity_ok:
            healthy = False
        checks.append({
            "name": "SQLite Integrity Check",
            "ok": integrity_ok,
            "detail": "ok" if integrity_ok else "; ".join(integrity_rows[:5]),
        })

        chunk_cnt = conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
        fts_cnt = conn.execute("SELECT COUNT(*) FROM chunks_fts").fetchone()[0]
        fts_ok = (chunk_cnt == fts_cnt)
        if not fts_ok:
            healthy = False
        checks.append({
            "name": "FTS5 Sync Consistency",
            "ok": fts_ok,
            "detail": f"chunks={chunk_cnt}, chunks_fts={fts_cnt}" + ("" if fts_ok else " (mismatch — rebuild FTS recommended)"),
        })

        orphan_chunks = conn.execute("SELECT COUNT(*) FROM chunks WHERE document_id NOT IN (SELECT id FROM documents)").fetchone()[0]
        orphan_docs = conn.execute("SELECT COUNT(*) FROM documents WHERE collection_id NOT IN (SELECT id FROM collections)").fetchone()[0]
        orphans_ok = (orphan_chunks == 0 and orphan_docs == 0)
        if not orphans_ok:
            healthy = False
        checks.append({
            "name": "Orphaned Records",
            "ok": orphans_ok,
            "detail": f"orphan_chunks={orphan_chunks}, orphan_documents={orphan_docs}",
        })

        docs = conn.execute("SELECT id, abs_path FROM documents").fetchall()
        missing_files = sum(1 for d in docs if not os.path.isfile(d["abs_path"]))
        cols = conn.execute("SELECT id, name, folder_path FROM collections").fetchall()
        missing_dirs = [c["name"] for c in cols if not os.path.isdir(c["folder_path"])]
        disk_ok = (missing_files == 0 and len(missing_dirs) == 0)
        if not disk_ok:
            healthy = False
        checks.append({
            "name": "Disk File Presence",
            "ok": disk_ok,
            "detail": f"missing_files={missing_files}, missing_collection_dirs={len(missing_dirs)}" + (f" ({', '.join(missing_dirs[:3])})" if missing_dirs else ""),
        })

        freelist = conn.execute("PRAGMA freelist_count").fetchone()[0]
        page_size = conn.execute("PRAGMA page_size").fetchone()[0]
        reclaim_mb = round((freelist * page_size) / (1024 * 1024), 2)
        checks.append({
            "name": "Storage Fragmentation",
            "ok": reclaim_mb < 5.0,
            "detail": f"{freelist} free pages ({reclaim_mb} MB reclaimable via Vacuum)",
        })

    return {"healthy": healthy, "checks": checks}


def _extract_relative_app_suffix(raw_path):
    """Extract a known workspace-relative suffix (e.g. global_knowledge_base/..., server_documents/..., static/templates/...) from a stored path."""
    norm = (raw_path or "").replace("\\", "/")
    for marker in ("global_knowledge_base", "common_knowledge_base", "server_documents", "static/templates"):
        idx = norm.find("/" + marker)
        if idx != -1:
            return norm[idx + 1:].strip("/")
        if norm.startswith(marker):
            return norm.strip("/")
    return ""


def reconcile_collection_paths(app_root=None, db_path=None):
    """Remap stale collection folder_path and document abs_path values (e.g. copied from another machine) to the current server root."""
    init_rag_db(db_path)
    root = os.path.abspath(app_root or ".")
    updated = []
    with _connect(db_path) as conn:
        cols = conn.execute("SELECT id, slug, name, folder_path FROM collections").fetchall()
        for col in cols:
            fp = col["folder_path"] or ""
            abs_fp = os.path.abspath(fp) if fp else ""
            # Remap if the stored path doesn't exist on this machine OR points outside the current app root
            needs_remap = (not fp) or (not os.path.isdir(abs_fp)) or (not (abs_fp == root or abs_fp.startswith(root + os.sep)))
            if not needs_remap:
                continue
            suffix = _extract_relative_app_suffix(fp)
            if not suffix:
                continue
            candidate = os.path.abspath(os.path.join(root, suffix))
            if os.path.isdir(candidate) and candidate != fp:
                conn.execute("UPDATE collections SET folder_path = ? WHERE id = ?", (candidate, col["id"]))
                docs = conn.execute("SELECT id, rel_path FROM documents WHERE collection_id = ?", (col["id"],)).fetchall()
                for d in docs:
                    new_abs = os.path.abspath(os.path.join(candidate, d["rel_path"]))
                    conn.execute("UPDATE documents SET abs_path = ? WHERE id = ?", (new_abs, d["id"]))
                updated.append({"slug": col["slug"], "old_path": fp, "new_path": candidate})
    return updated


def repair_index(action, db_path=None):
    init_rag_db(db_path)
    path = db_path or get_default_rag_db_path()
    actions_done = []

    if action in ("reconcile_paths", "full_repair"):
        remapped = reconcile_collection_paths(db_path=path)
        actions_done.append(f"Remapped {len(remapped)} stale collection path(s) to current server root")

    if action in ("prune_orphans", "full_repair"):
        stale_cols_removed = 0
        with _connect(path) as conn:
            cols = conn.execute("SELECT id, folder_path FROM collections").fetchall()
            for c in cols:
                fp = c["folder_path"] or ""
                if not fp or not os.path.isdir(fp):
                    cids = [r["id"] for r in conn.execute("SELECT id FROM chunks WHERE collection_id = ?", (c["id"],)).fetchall()]
                    for cid in cids:
                        conn.execute("DELETE FROM chunks_fts WHERE chunk_id = ?", (cid,))
                    conn.execute("DELETE FROM collections WHERE id = ?", (c["id"],))
                    stale_cols_removed += 1

            docs = conn.execute("SELECT id, abs_path FROM documents").fetchall()
            missing_ids = [d["id"] for d in docs if not os.path.isfile(d["abs_path"])]
            for did in missing_ids:
                cids = [r["id"] for r in conn.execute("SELECT id FROM chunks WHERE document_id = ?", (did,)).fetchall()]
                for cid in cids:
                    conn.execute("DELETE FROM chunks_fts WHERE chunk_id = ?", (cid,))
                conn.execute("DELETE FROM documents WHERE id = ?", (did,))
            conn.execute("DELETE FROM chunks WHERE document_id NOT IN (SELECT id FROM documents)")
            conn.execute("DELETE FROM documents WHERE collection_id NOT IN (SELECT id FROM collections)")
            conn.execute("DELETE FROM chunks_fts WHERE chunk_id NOT IN (SELECT id FROM chunks)")
        actions_done.append(f"Removed {stale_cols_removed} stale collection(s), {len(missing_ids)} missing-file document(s), and orphaned records")

    if action in ("rebuild_fts", "full_repair"):
        with _connect(path) as conn:
            conn.execute("DELETE FROM chunks_fts")
            conn.execute(
                """INSERT INTO chunks_fts (chunk_id, collection_id, filename, section_title, content)
                   SELECT c.id, c.collection_id, COALESCE(d.filename, ''), c.section_title, c.content
                   FROM chunks c
                   LEFT JOIN documents d ON d.id = c.document_id"""
            )
            rebuilt = conn.execute("SELECT COUNT(*) FROM chunks_fts").fetchone()[0]
        actions_done.append(f"Rebuilt FTS5 index ({rebuilt} chunks)")

    if action in ("vacuum", "full_repair"):
        conn = _connect(path)
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            conn.execute("INSERT INTO chunks_fts(chunks_fts) VALUES('optimize')")
            conn.execute("ANALYZE")
            conn.commit()
            conn.execute("VACUUM")
        finally:
            conn.close()
        actions_done.append("Checkpointed WAL, optimized FTS5, and vacuumed database")

    if not actions_done:
        raise ValueError(f"Unknown repair action: {action}")

    return {"status": "success", "actions": actions_done, "diagnostics": diagnose_index(path)}


def get_backup_dir(db_path=None):
    base = os.path.dirname(os.path.abspath(db_path or get_default_rag_db_path()))
    bdir = os.path.join(base, "rag_backups")
    os.makedirs(bdir, exist_ok=True)
    return bdir


def _safe_backup_path(filename, db_path=None):
    bdir = os.path.realpath(get_backup_dir(db_path))
    clean = os.path.basename((filename or "").strip())
    if not clean or clean in (".", "..") or not clean.endswith(".db"):
        raise ValueError("Invalid backup filename.")
    full = os.path.realpath(os.path.join(bdir, clean))
    if not full.startswith(bdir + os.sep):
        raise ValueError("Invalid backup path.")
    return full


def list_backups(db_path=None):
    bdir = get_backup_dir(db_path)
    items = []
    for fname in sorted(os.listdir(bdir), reverse=True):
        if not fname.endswith(".db"):
            continue
        full = os.path.join(bdir, fname)
        if not os.path.isfile(full):
            continue
        st = os.stat(full)
        items.append({
            "filename": fname,
            "size_bytes": st.st_size,
            "created_at": datetime.utcfromtimestamp(st.st_mtime).isoformat() + "Z",
        })
    return items


def create_backup(label="", db_path=None):
    init_rag_db(db_path)
    src_path = db_path or get_default_rag_db_path()
    bdir = get_backup_dir(src_path)
    ts = datetime.utcnow().strftime("%Y%m%d_%H%M%S")
    clean_label = re.sub(r"[^a-zA-Z0-9_-]+", "_", (label or "").strip()).strip("_")
    fname = f"rag_backup_{ts}{'_' + clean_label if clean_label else ''}.db"
    dst_path = os.path.join(bdir, fname)

    src_conn = sqlite3.connect(src_path, timeout=30)
    dst_conn = sqlite3.connect(dst_path, timeout=30)
    try:
        src_conn.backup(dst_conn)
    finally:
        dst_conn.close()
        src_conn.close()

    return {
        "filename": fname,
        "size_bytes": os.path.getsize(dst_path),
        "created_at": datetime.utcnow().isoformat() + "Z",
    }


def restore_backup(filename, db_path=None):
    if index_manager.is_active():
        raise RuntimeError("Cannot restore backup while indexing is active. Stop indexing first.")
    src_path = _safe_backup_path(filename, db_path)
    if not os.path.isfile(src_path):
        raise FileNotFoundError(f"Backup '{filename}' not found.")
    dst_path = db_path or get_default_rag_db_path()

    # Safety snapshot before restoring
    try:
        create_backup(label="pre_restore", db_path=dst_path)
    except Exception:
        pass

    src_conn = sqlite3.connect(src_path, timeout=30)
    dst_conn = sqlite3.connect(dst_path, timeout=30)
    try:
        src_conn.backup(dst_conn)
    finally:
        dst_conn.close()
        src_conn.close()
    init_rag_db(dst_path)
    return {"status": "success", "restored_from": os.path.basename(src_path)}


def delete_backup(filename, db_path=None):
    full = _safe_backup_path(filename, db_path)
    if not os.path.isfile(full):
        raise FileNotFoundError(f"Backup '{filename}' not found.")
    os.remove(full)
    return {"status": "success", "deleted": os.path.basename(full)}


# ---------------------------------------------------------------------------
# Self-Service Common Knowledge Base (Dedup, Overlap Check, Versioning)
# ---------------------------------------------------------------------------

COMMON_KB_SLUG = "common:common_knowledge_base"


def get_common_kb_dir():
    cdir = os.path.abspath("common_knowledge_base")
    os.makedirs(cdir, exist_ok=True)
    return cdir


def ensure_common_kb_collection(db_path=None):
    cdir = get_common_kb_dir()
    return ensure_collection(
        name="Common Knowledge Base",
        scope="common",
        owner="*",
        folder_path=cdir,
        description="Self-service shared Common Knowledge Base with duplicate & version protection",
        slug=COMMON_KB_SLUG,
        db_path=db_path,
    )


def list_common_kb_versions(db_path=None):
    init_rag_db(db_path)
    col = ensure_common_kb_collection(db_path=db_path)
    with _connect(db_path) as conn:
        rows = conn.execute(
            """SELECT id, rel_path, filename, sha256, version, uploaded_by, uploaded_at, status, archive_path, notes
               FROM common_kb_versions
               WHERE collection_id = ?
               ORDER BY uploaded_at DESC, id DESC""",
            (col["id"],),
        ).fetchall()
        return [dict(r) for r in rows]


def _check_near_duplicates(col, filename, extracted_text, db_path=None):
    """Find potential near-duplicates by filename stem or FTS5 content overlap."""
    matches = []
    stem = re.sub(r"[^a-z0-9]+", " ", os.path.splitext(filename)[0].lower()).strip()
    stem_tokens = {t for t in stem.split() if len(t) > 2}

    with _connect(db_path) as conn:
        existing_docs = conn.execute(
            "SELECT filename, rel_path FROM documents WHERE collection_id = ?",
            (col["id"],),
        ).fetchall()
        for d in existing_docs:
            if d["filename"] == filename:
                continue
            d_stem = re.sub(r"[^a-z0-9]+", " ", os.path.splitext(d["filename"])[0].lower()).strip()
            d_tokens = {t for t in d_stem.split() if len(t) > 2}
            if stem_tokens and d_tokens:
                overlap = len(stem_tokens & d_tokens) / max(1, min(len(stem_tokens), len(d_tokens)))
                if overlap >= 0.6:
                    matches.append({"filename": d["filename"], "reason": f"Similar filename ({int(overlap * 100)}% token match)"})

    if extracted_text and len(extracted_text.strip()) >= 80:
        sample = extracted_text.strip()[:1200]
        hits = search_collections([col["slug"]], sample, top_k=3, max_chars=4000, db_path=db_path)
        seen_names = {m["filename"] for m in matches}
        for h in hits:
            if h["filename"] != filename and h["filename"] not in seen_names:
                matches.append({"filename": h["filename"], "reason": f"High content overlap (score {h['score']})"})
                seen_names.add(h["filename"])
    return matches[:5]


def upload_to_common_kb(
    filename,
    file_bytes,
    uploaded_by,
    file_reader_fn=None,
    force_new_version=False,
    confirm_overlap=False,
    notes="",
    db_path=None,
):
    """Validate, deduplicate, version-archive, save, and index a file into the Common Knowledge Base.

    Returns (status_code, result_dict).
    """
    init_rag_db(db_path)
    col = ensure_common_kb_collection(db_path=db_path)
    clean_name = os.path.basename((filename or "").replace("\\", "/")).strip()
    if not clean_name or clean_name in (".", "..") or "\x00" in clean_name:
        return 400, {"error": "Invalid filename."}
    ext = os.path.splitext(clean_name)[1].lower()
    if ext not in SUPPORTED_RAG_EXTENSIONS:
        return 400, {"error": f"Unsupported file type '{ext}' for Common Knowledge Base."}

    sha = hashlib.sha256(file_bytes).hexdigest()
    cdir = col["folder_path"]
    os.makedirs(cdir, exist_ok=True)
    dest_path = os.path.join(cdir, clean_name)

    # 1. Exact SHA-256 duplicate check against active documents
    with _connect(db_path) as conn:
        dup_row = conn.execute(
            "SELECT filename, rel_path FROM documents WHERE collection_id = ? AND sha256 = ?",
            (col["id"], sha),
        ).fetchone()
        if dup_row:
            return 409, {
                "error": f"Exact duplicate: identical content already exists as '{dup_row['filename']}'.",
                "conflict": "exact_duplicate",
                "existing_filename": dup_row["filename"],
            }

    # 2. Write to temp file and validate content extraction (catch corrupt/empty files before publishing)
    import tempfile
    reader = file_reader_fn or _default_file_reader
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix=ext) as tf:
            tf.write(file_bytes)
            tmp_path = tf.name
        extracted_text, extracted_imgs = reader(tmp_path)
        has_content = bool((extracted_text or "").strip()) or (ext in IMAGE_EXTS) or bool(extracted_imgs)
        if not has_content:
            return 400, {"error": "File appears corrupt or contains no extractable text/content."}
    except Exception as e:
        return 400, {"error": f"Could not read/validate file (possibly corrupt): {e}"}
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except Exception:
                pass

    # 3. Filename collision check -> require explicit force_new_version
    current_version = 0
    with _connect(db_path) as conn:
        ver_row = conn.execute(
            "SELECT COALESCE(MAX(version), 0) AS max_ver FROM common_kb_versions WHERE collection_id = ? AND filename = ?",
            (col["id"], clean_name),
        ).fetchone()
        current_version = int(ver_row["max_ver"] or 0)

    if os.path.exists(dest_path) and not force_new_version:
        return 409, {
            "error": f"A file named '{clean_name}' already exists (v{max(1, current_version)}). Confirm to upload as a new version (the previous version will be archived).",
            "conflict": "filename_exists",
            "existing_filename": clean_name,
            "current_version": max(1, current_version),
        }

    # 4. Near-duplicate / overlap check (if not already confirmed and not updating same filename)
    if not confirm_overlap and not os.path.exists(dest_path):
        matches = _check_near_duplicates(col, clean_name, extracted_text, db_path=db_path)
        if matches:
            return 409, {
                "error": f"Potential overlap detected with existing document(s): {', '.join(m['filename'] for m in matches)}.",
                "conflict": "near_duplicate",
                "matches": matches,
            }

    # 5. Archive existing version if replacing
    now_iso = datetime.utcnow().isoformat()
    if os.path.exists(dest_path):
        archive_dir = os.path.join(cdir, "_archive")
        os.makedirs(archive_dir, exist_ok=True)
        stem, fext = os.path.splitext(clean_name)
        ts_tag = datetime.utcnow().strftime("%Y%m%d_%H%M%S")
        prev_v = max(1, current_version)
        arch_name = f"{stem}_v{prev_v}_{ts_tag}{fext}"
        arch_abs = os.path.join(archive_dir, arch_name)
        shutil.move(dest_path, arch_abs)
        with _connect(db_path) as conn:
            conn.execute(
                """UPDATE common_kb_versions
                   SET status = 'archived', archive_path = ?
                   WHERE collection_id = ? AND filename = ? AND status = 'active'""",
                (os.path.join("_archive", arch_name).replace("\\", "/"), col["id"], clean_name),
            )
            # If the pre-existing file wasn't tracked yet in common_kb_versions, record v1 as archived
            cnt_prev = conn.execute(
                "SELECT COUNT(*) FROM common_kb_versions WHERE collection_id = ? AND filename = ?",
                (col["id"], clean_name),
            ).fetchone()[0]
            if cnt_prev == 0:
                prev_sha = _compute_sha256(arch_abs)
                conn.execute(
                    """INSERT INTO common_kb_versions
                       (collection_id, rel_path, filename, sha256, version, uploaded_by, uploaded_at, status, archive_path, notes)
                       VALUES (?, ?, ?, ?, 1, ?, ?, 'archived', ?, 'Initial version archived on update')""",
                    (col["id"], clean_name, clean_name, prev_sha, uploaded_by, now_iso, os.path.join("_archive", arch_name).replace("\\", "/")),
                )
                current_version = 1

    # 6. Write new active file, record version, and sync collection
    with open(dest_path, "wb") as f:
        f.write(file_bytes)

    new_version = current_version + 1
    with _connect(db_path) as conn:
        conn.execute(
            """INSERT INTO common_kb_versions
               (collection_id, rel_path, filename, sha256, version, uploaded_by, uploaded_at, status, archive_path, notes)
               VALUES (?, ?, ?, ?, ?, ?, ?, 'active', '', ?)""",
            (col["id"], clean_name, clean_name, sha, new_version, uploaded_by, now_iso, notes or ""),
        )

    sync_summary = sync_collection(col["slug"], file_reader_fn=reader, db_path=db_path)
    return 200, {
        "status": "success",
        "filename": clean_name,
        "version": new_version,
        "collection": col,
        "sync": sync_summary,
    }


def rollback_common_kb_version(version_id, actor_username, file_reader_fn=None, db_path=None):
    """Restore an archived Common KB version as the active version (archiving the current active one)."""
    init_rag_db(db_path)
    col = ensure_common_kb_collection(db_path=db_path)
    cdir = col["folder_path"]

    with _connect(db_path) as conn:
        target = conn.execute(
            "SELECT * FROM common_kb_versions WHERE id = ? AND collection_id = ?",
            (int(version_id), col["id"]),
        ).fetchone()
        if not target:
            raise FileNotFoundError("Version record not found.")
        target = dict(target)

    if target["status"] == "active":
        return {"status": "success", "message": "Selected version is already active."}

    arch_rel = target["archive_path"]
    arch_abs = os.path.join(cdir, arch_rel) if arch_rel else ""
    if not arch_abs or not os.path.isfile(arch_abs):
        raise FileNotFoundError("Archived file is missing on disk.")

    with open(arch_abs, "rb") as f:
        restored_bytes = f.read()

    code, res = upload_to_common_kb(
        filename=target["filename"],
        file_bytes=restored_bytes,
        uploaded_by=actor_username,
        file_reader_fn=file_reader_fn,
        force_new_version=True,
        confirm_overlap=True,
        notes=f"Rolled back to v{target['version']}",
        db_path=db_path,
    )
    if code != 200:
        raise RuntimeError(res.get("error", "Rollback failed"))
    return res
