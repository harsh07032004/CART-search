"""
Fine-tune CART's stage-3 re-ranker on shopping data (ESCI *train* split).

    python eval/esci/finetune_reranker.py      # needs torch + transformers (training only)

The off-the-shelf cross-encoder (ms-marco-MiniLM-L6-v2) learned relevance from
web search. Here it keeps learning on ~40k query-product pairs that people
labelled for Amazon search: the same 2,000 *training* queries used for the
learned ranking (none of them is a benchmark query). Targets follow the ESCI
gains: Exact 1.0, Substitute 0.1, Complement / Irrelevant 0.

The result is exported to ONNX and quantised to 8 bits, the same format the
server already runs with ONNX Runtime (no torch in production):
app/data/reranker-esci/{model_quantized.onnx, tokenizer.json}.
"""

from __future__ import annotations

import gzip
import json
import math
import random
import sys
import time
from pathlib import Path

import numpy as np
import torch
from transformers import AutoModelForSequenceClassification, AutoTokenizer

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE.parents[1]))
from app.utils.reranker import MAX_TOKENS, product_text  # noqa: E402

BASE = "cross-encoder/ms-marco-MiniLM-L6-v2"
OUT = HERE.parents[1] / "app" / "data" / "reranker-esci"
TARGET = {"E": 1.0, "S": 0.1, "C": 0.0, "I": 0.0}
EPOCHS, BATCH, LR, SEED = 2, 32, 3e-5, 42


def load_pairs():
    sample = HERE / "sample_train"
    products = {p["id"]: p for p in map(json.loads, gzip.open(sample / "products.jsonl.gz", "rt", encoding="utf-8"))}
    queries = [json.loads(l) for l in open(sample / "queries.jsonl", encoding="utf-8")]
    random.Random(SEED).shuffle(queries)
    cut = int(len(queries) * 0.9)
    def pairs(qs):
        return [(q["query"], product_text(products[p]), TARGET[l], q["query_id"], l)
                for q in qs for p, l in q["labels"].items() if p in products]
    return pairs(queries[:cut]), pairs(queries[cut:])


def ndcg_by_query(model, tok, pairs) -> float:
    """NDCG over each held-out query's judged list (ESCI gains)."""
    gain = {"E": 1.0, "S": 0.1, "C": 0.01, "I": 0.0}
    scores = predict(model, tok, [(q, t) for q, t, *_ in pairs])
    by_q: dict = {}
    for (q, t, y, qid, lab), s in zip(pairs, scores):
        by_q.setdefault(qid, []).append((s, gain[lab]))
    out = []
    for items in by_q.values():
        ranked = [g for _, g in sorted(items, key=lambda x: -x[0])]
        ideal = sorted(ranked, reverse=True)
        idcg = sum(g / math.log2(i + 2) for i, g in enumerate(ideal))
        if idcg:
            out.append(sum(g / math.log2(i + 2) for i, g in enumerate(ranked)) / idcg)
    return float(np.mean(out))


@torch.no_grad()
def predict(model, tok, pairs, bs=128):
    model.eval()
    out = []
    for i in range(0, len(pairs), bs):
        q, t = zip(*pairs[i:i + bs])
        enc = tok(list(q), list(t), truncation=True, max_length=MAX_TOKENS, padding=True, return_tensors="pt")
        out.append(model(**enc).logits[:, 0].float().numpy())
    return np.concatenate(out)


def export(model, tok) -> None:
    from onnxruntime.quantization import QuantType, quantize_dynamic

    OUT.mkdir(parents=True, exist_ok=True)
    model.eval()
    enc = tok(["red shoes"], ["Nike running shoes red"], return_tensors="pt")
    fp32 = OUT / "model.onnx"
    torch.onnx.export(
        model, (enc["input_ids"], enc["attention_mask"], enc["token_type_ids"]), str(fp32),
        input_names=["input_ids", "attention_mask", "token_type_ids"], output_names=["logits"],
        dynamic_axes={k: {0: "batch", 1: "seq"} for k in ["input_ids", "attention_mask", "token_type_ids"]}
        | {"logits": {0: "batch"}},
        opset_version=17, dynamo=False)
    quantize_dynamic(str(fp32), str(OUT / "model_quantized.onnx"), weight_type=QuantType.QInt8)
    fp32.unlink()
    tok.save_pretrained(str(OUT))  # writes tokenizer.json
    for extra in ("tokenizer_config.json", "special_tokens_map.json", "vocab.txt"):
        (OUT / extra).unlink(missing_ok=True)
    print(f"exported {OUT / 'model_quantized.onnx'} "
          f"({(OUT / 'model_quantized.onnx').stat().st_size / 1e6:.1f} MB)")


def main() -> None:
    torch.manual_seed(SEED)
    torch.set_num_threads(6)
    train, val = load_pairs()
    print(f"{len(train)} training pairs, {len(val)} held-out pairs")
    tok = AutoTokenizer.from_pretrained(BASE)
    model = AutoModelForSequenceClassification.from_pretrained(BASE)
    print(f"before fine-tuning: held-out NDCG {ndcg_by_query(model, tok, val):.4f}")

    opt = torch.optim.AdamW(model.parameters(), lr=LR, weight_decay=0.01)
    steps = EPOCHS * math.ceil(len(train) / BATCH)
    sched = torch.optim.lr_scheduler.LambdaLR(opt, lambda s: min(1.0, s / (0.1 * steps)) * max(0.0, (steps - s) / (0.9 * steps)))
    loss_fn = torch.nn.BCEWithLogitsLoss()
    step, t0 = 0, time.time()
    for epoch in range(EPOCHS):
        random.Random(SEED + epoch).shuffle(train)
        model.train()
        for i in range(0, len(train), BATCH):
            batch = train[i:i + BATCH]
            enc = tok([b[0] for b in batch], [b[1] for b in batch], truncation=True,
                      max_length=MAX_TOKENS, padding=True, return_tensors="pt")
            y = torch.tensor([b[2] for b in batch], dtype=torch.float32)
            loss = loss_fn(model(**enc).logits[:, 0], y)
            loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
            opt.step(); sched.step(); opt.zero_grad()
            step += 1
            if step % 200 == 0:
                print(f"  epoch {epoch + 1} step {step}/{steps} loss {loss.item():.4f} ({time.time() - t0:.0f} s)")
        print(f"after epoch {epoch + 1}: held-out NDCG {ndcg_by_query(model, tok, val):.4f}")
    export(model, tok)


if __name__ == "__main__":
    main()
