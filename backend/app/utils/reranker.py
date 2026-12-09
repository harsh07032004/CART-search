"""
Stage 3 of search: re-rank the top candidates with a cross-encoder.

Stages 1-2 (rules -> keyword + meaning search, fused with RRF) are fast but
look at the query and each product separately. A cross-encoder reads the
query and one product title *together* and scores how well they match, which
is much more accurate, but too slow to run over the whole catalog. So it only
reorders the top RERANK_DEPTH candidates.

Model: cross-encoder/ms-marco-MiniLM-L-6-v2 (trained on Bing search queries),
8-bit ONNX export (23 MB), run with ONNX Runtime on CPU. Set RERANK=0 to skip.
"""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path

import numpy as np

from app.metrics import timed_slot
from app.utils.embeddings import MODEL_SLOTS

ENABLED = os.environ.get("RERANK", "1") != "0"
REPO = os.environ.get("RERANK_MODEL", "Xenova/ms-marco-MiniLM-L-6-v2")
FILE = os.environ.get("RERANK_FILE", "onnx/model_quantized.onnx")
MAX_TOKENS = 96
BATCH = 32


# Fine-tuned on Amazon ESCI training pairs (eval/esci/finetune_reranker.py).
# Used when present; otherwise the original web-search model is downloaded.
LOCAL = Path(__file__).resolve().parent.parent / "data" / "reranker-esci"
USE_LOCAL = os.environ.get("RERANK_FINETUNED", "1") != "0"


def _files() -> tuple[str, str]:
    if USE_LOCAL and (LOCAL / "model_quantized.onnx").exists():
        return str(LOCAL / "tokenizer.json"), str(LOCAL / "model_quantized.onnx")
    from huggingface_hub import hf_hub_download

    return hf_hub_download(REPO, "tokenizer.json"), hf_hub_download(REPO, FILE)


@lru_cache(maxsize=1)
def _model():
    import onnxruntime as ort
    from tokenizers import Tokenizer

    tok_file, model_file = _files()
    tok = Tokenizer.from_file(tok_file)
    tok.enable_truncation(max_length=MAX_TOKENS)
    tok.enable_padding()
    opts = ort.SessionOptions()
    opts.intra_op_num_threads = int(os.environ.get("EMBED_THREADS", "2"))
    opts.enable_cpu_mem_arena = False
    sess = ort.InferenceSession(model_file, opts, providers=["CPUExecutionProvider"])
    return tok, sess


def product_text(doc: dict) -> str:
    """What the re-ranker reads for a product: brand, title and colour."""
    brand, name, color = doc.get("brand") or "", doc.get("name") or "", doc.get("color") or ""
    text = name if brand and brand.lower() in name.lower() else f"{brand} {name}".strip()
    return f"{text} {color}".strip() if color and color.lower() not in text.lower() else text


def scores(query: str, docs: list[dict]) -> np.ndarray:
    """Relevance score per product (higher = better match)."""
    if not docs:
        return np.zeros(0, dtype=np.float32)
    tok, sess = _model()
    names = {i.name for i in sess.get_inputs()}
    out = []
    pairs = [(query, product_text(d)) for d in docs]
    for i in range(0, len(pairs), BATCH):
        enc = tok.encode_batch(pairs[i:i + BATCH])
        feed = {
            "input_ids": np.array([e.ids for e in enc], dtype=np.int64),
            "attention_mask": np.array([e.attention_mask for e in enc], dtype=np.int64),
            "token_type_ids": np.array([e.type_ids for e in enc], dtype=np.int64),
        }
        with timed_slot(MODEL_SLOTS):
            out.append(sess.run(None, {k: v for k, v in feed.items() if k in names})[0][:, 0])
    return np.concatenate(out).astype(np.float32)


def rerank(query: str, docs: list[dict], depth: int) -> list[dict]:
    """Reorder the first ``depth`` products by cross-encoder score; the rest
    keep their order after them."""
    head, tail = docs[:depth], docs[depth:]
    if len(head) < 2:
        return docs
    s = scores(query, head)
    order = np.argsort(-s, kind="stable")
    return [head[i] for i in order] + tail
