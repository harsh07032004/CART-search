"""
Sentence embeddings for meaning-based ("semantic") product search.

BAAI/bge-small-en-v1.5, 8-bit ONNX export (32 MB), run with ONNX Runtime on
CPU: no torch, no GPU, no API key. Vectors are 384 numbers, L2-normalised, so
cosine similarity is a dot product. Elasticsearch stores one per product in a
`dense_vector` field and scores it with `cosineSimilarity` (ES >= 7.3).

Set SEMANTIC_SEARCH=0 to turn the whole thing off (keyword search only).
"""

from __future__ import annotations

import os
import threading
from functools import lru_cache

import numpy as np

ENABLED = os.environ.get("SEMANTIC_SEARCH", "1") != "0"
REPO = os.environ.get("EMBED_MODEL", "Xenova/bge-small-en-v1.5")
FILE = os.environ.get("EMBED_FILE", "onnx/model_quantized.onnx")
DIMS = 384
MAX_TOKENS = 64          # product titles and queries are short
BATCH = 32
QUERY_PREFIX = "Represent this sentence for searching relevant passages: "

# Requests run in parallel; model runs are capped so they cannot exhaust a small host's memory.
from app.metrics import timed_slot

MODEL_SLOTS = threading.Semaphore(int(os.environ.get("MODEL_PARALLEL", "2")))


@lru_cache(maxsize=1)
def _model():
    import onnxruntime as ort
    from huggingface_hub import hf_hub_download
    from tokenizers import Tokenizer

    tok = Tokenizer.from_file(hf_hub_download(REPO, "tokenizer.json"))
    tok.enable_truncation(max_length=MAX_TOKENS)
    tok.enable_padding()
    opts = ort.SessionOptions()
    opts.intra_op_num_threads = int(os.environ.get("EMBED_THREADS", "2"))
    opts.enable_cpu_mem_arena = False  # give memory back after each batch (512 MB hosts)
    sess = ort.InferenceSession(hf_hub_download(REPO, FILE), opts, providers=["CPUExecutionProvider"])
    return tok, sess


def _embed(texts: list[str]) -> np.ndarray:
    tok, sess = _model()
    names = {i.name for i in sess.get_inputs()}
    out = []
    for i in range(0, len(texts), BATCH):
        enc = tok.encode_batch(texts[i:i + BATCH])
        feed = {
            "input_ids": np.array([e.ids for e in enc], dtype=np.int64),
            "attention_mask": np.array([e.attention_mask for e in enc], dtype=np.int64),
            "token_type_ids": np.array([e.type_ids for e in enc], dtype=np.int64),
        }
        with timed_slot(MODEL_SLOTS):
            out.append(sess.run(None, {k: v for k, v in feed.items() if k in names})[0][:, 0])
    vecs = np.concatenate(out).astype(np.float32)
    return vecs / np.linalg.norm(vecs, axis=1, keepdims=True)


def product_text(doc: dict) -> str:
    """What a product's vector describes: its name plus brand, colour, category."""
    parts = [doc.get("name") or "", doc.get("brand") or "", doc.get("color") or "", doc.get("category") or ""]
    return " ".join(p for p in parts if p)


def embed_products(docs: list[dict]) -> list[list[float]]:
    return _embed([product_text(d) for d in docs]).tolist()


@lru_cache(maxsize=2048)
def embed_query(text: str) -> tuple[float, ...]:
    return tuple(_embed([QUERY_PREFIX + text])[0].tolist())
