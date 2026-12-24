"""Optional local BGE retrieval. The model never receives network access or downloads."""
from __future__ import annotations

import hashlib
import os
import threading
from functools import lru_cache
from pathlib import Path
from typing import Any, TYPE_CHECKING

if TYPE_CHECKING:
    import numpy as np
    from numpy.typing import NDArray

from memory.paths import data_dir

_lock = threading.Lock()
_ready = threading.Event()


def model_dir() -> Path:
    return Path(os.environ.get("KUREK_EMBED_DIR") or data_dir() / "models/bge-small-en-v1.5")


def enabled() -> bool:
    return os.environ.get("KUREK_SEMANTIC", "1") != "0" and (model_dir() / "model.onnx").is_file()


@lru_cache(maxsize=1)
def _load(directory: Path) -> tuple[Any, Any]:
    import onnxruntime as ort
    from tokenizers import Tokenizer

    tokenizer = Tokenizer.from_file(str(directory / "tokenizer.json"))
    tokenizer.enable_truncation(max_length=256)
    tokenizer.enable_padding()
    opts = ort.SessionOptions()
    opts.intra_op_num_threads = 1
    opts.inter_op_num_threads = 1
    opts.enable_cpu_mem_arena = False
    opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_DISABLE_ALL
    session = ort.InferenceSession(str(directory / "model.onnx"), sess_options=opts,
                                  providers=["CPUExecutionProvider"])
    return tokenizer, session


def encode(texts: list[str]) -> NDArray[np.float32]:
    import numpy as np
    with _lock:
        tokenizer, session = _load(model_dir())
        tokens = tokenizer.encode_batch(texts)
        arrays = {key: np.asarray([getattr(t, attr) for t in tokens], dtype=np.int64)
                  for key, attr in (("input_ids", "ids"), ("attention_mask", "attention_mask"),
                                    ("token_type_ids", "type_ids"))}
        vectors = session.run(None, arrays)[0][:, 0, :]
        return np.asarray(vectors / np.maximum(np.linalg.norm(vectors, axis=1, keepdims=True), 1e-8), dtype=np.float32)


def refresh() -> None:
    """Rebuild only missing vectors, outside the SQLite write transaction."""
    from memory import recall_index
    from memory.forgetting import RetiredFacts
    retired = RetiredFacts()
    conn = recall_index._connect(None)
    try:
        with recall_index._lock:
            conn.execute("BEGIN IMMEDIATE")
            recall_index._refresh(conn)
            conn.execute("COMMIT")
        conn.execute("CREATE TABLE IF NOT EXISTS daily_vectors (digest TEXT PRIMARY KEY, vec BLOB NOT NULL)")
        turns = {hashlib.sha256(text.encode()).hexdigest(): text
                 for (text,) in conn.execute("SELECT text FROM daily_fts") if not retired.matches(text)}
        indexed = {r[0] for r in conn.execute("SELECT digest FROM daily_vectors")}
        conn.executemany("DELETE FROM daily_vectors WHERE digest=?", [(h,) for h in indexed - turns.keys()])
        missing = sorted(turns.keys() - indexed)
        for pos in range(0, len(missing), 4):
            batch = missing[pos:pos + 4]
            vectors = encode([turns[h] for h in batch])
            conn.executemany("INSERT OR REPLACE INTO daily_vectors VALUES (?,?)",
                             [(h, vec.tobytes()) for h, vec in zip(batch, vectors)])
            _ready.set()
        _ready.set()
    finally:
        conn.close()


def supplement(words: set[str], days: list[str] | None, lexical: list[tuple[str, str]], limit: int) -> list[tuple[str, str]]:
    """Preserve exact matches and add high-confidence semantic matches within the date window."""
    if not enabled() or not _ready.is_set() or limit < 1 or len(words) < 2:
        return lexical
    import numpy as np
    from memory import recall_index
    from memory.forgetting import RetiredFacts
    retired = RetiredFacts()
    conn = recall_index._connect(None)
    try:
        conn.create_function("digest", 1, lambda t: hashlib.sha256(t.encode()).hexdigest())
        where, args = recall_index._day_filter(days)
        rows = conn.execute("SELECT day,text,vec FROM daily_fts JOIN daily_vectors v "
                            "ON v.digest=digest(text) WHERE 1" + where, args).fetchall()
    finally:
        conn.close()
    if not rows:
        return lexical
    query = encode([" ".join(sorted(words))])[0]
    hits = []
    for day, text, vec in rows:
        if (day, text) in lexical or retired.matches(text):
            continue
        vector = np.frombuffer(vec, dtype=np.float32)
        if vector.shape == query.shape:
            score = float(vector @ query)
            if score >= 0.66:
                hits.append((score, day, text))
    best = max((score for score, _, _ in hits), default=0)
    related = [(d, t) for score, d, t in sorted(hits, reverse=True)[:3] if score >= best - 0.06]
    # Keep exact results first, but reserve one place for a strong paraphrase.
    if len(lexical) >= limit and limit > 1 and best >= 0.73:
        lexical = lexical[:limit - 1]
    return (lexical + related)[:limit]


def run_indexer() -> None:
    """Use a single low-concurrency worker. Exact search stays available on model failure."""
    import time
    while enabled():
        try:
            was_ready = _ready.is_set()
            refresh()
            if not was_ready:
                print("[Kurek Recall] Local semantic index ready.", flush=True)
        except Exception as exc:  # noqa: BLE001 — isolate the optional native model worker
            print(f"[Kurek Recall] Index paused: {type(exc).__name__}", flush=True)
        time.sleep(120)
