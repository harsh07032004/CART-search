"""
Build a fixed, small benchmark from Amazon's Shopping Queries Dataset (ESCI).

    python eval/esci/prepare.py <examples.parquet> <products.parquet>

Source: https://github.com/amazon-science/esci-data (Apache-2.0). Every
(query, product) pair there was judged by people as Exact, Substitute,
Complement or Irrelevant.

Sample (fixed seed, so anyone gets the same files):
  * English (us), the "small version" task, test split;
  * queries with at least one Exact product;
  * 250 dev queries (for tuning) + 750 test queries (only for the final number);
  * every product judged for those queries. All of them go into one index, so
    each query has to find its products among ~20k others.

ESCI products have no category or price. CART's catalog needs a category, so
it is derived from the title with CART's own category vocabulary (the same
words the query parser knows); products with no match get none.
"""

from __future__ import annotations

import gzip
import json
import random
import re
import sys
from pathlib import Path

import pandas as pd

OUT = Path(__file__).parent / "sample"
SEED, N_DEV, N_TEST = 42, 250, 750
DESC_CHARS = 600


def category_vocab() -> dict[str, str]:
    """word -> canonical category, from CART's parser vocabulary."""
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from app.utils.query_parser import RAW_CATEGORIES, SYNONYM_MAP

    vocab = {c: c for c in RAW_CATEGORIES}
    for canon, syns in SYNONYM_MAP["categories"].items():
        vocab[canon] = canon
        for s in syns:
            vocab.setdefault(s, canon)
    return vocab


def _s(x) -> str:
    """Text field or "" (missing values come through as NaN)."""
    return x if isinstance(x, str) else ""


def derive_category(title: str, vocab: dict[str, str]) -> str | None:
    t = " " + re.sub(r"[^a-z0-9 ]+", " ", title.lower()) + " "
    # longest phrase first, so "running shoes" wins over "shoes"
    for phrase in sorted(vocab, key=len, reverse=True):
        if f" {phrase} " in t:
            return vocab[phrase]
    return None


def main(examples_path: str, products_path: str, n_train: int = 0) -> None:
    """Default: the benchmark sample (dev + test, from ESCI's test split).
    With n_train: a training sample from ESCI's *train* split (different
    queries), written to sample_train/ for the learning-to-rank model."""
    global OUT
    source = "train" if n_train else "test"
    if n_train:
        OUT = OUT.parent / "sample_train"
    ex = pd.read_parquet(examples_path, columns=["query_id", "query", "product_id", "esci_label",
                                                 "product_locale", "small_version", "split"])
    ex = ex[(ex.product_locale == "us") & (ex.small_version == 1) & (ex.split == source)]
    has_exact = ex.groupby("query_id").esci_label.apply(lambda s: (s == "E").any())
    qids = sorted(has_exact[has_exact].index.tolist())
    random.Random(SEED).shuffle(qids)
    if n_train:
        dev, test = qids[:n_train], []
    else:
        dev, test = qids[:N_DEV], qids[N_DEV:N_DEV + N_TEST]
    ex = ex[ex.query_id.isin(set(dev) | set(test))]

    wanted = set(ex.product_id)
    prod = pd.read_parquet(products_path, columns=["product_id", "product_locale", "product_title",
                                                   "product_brand", "product_color",
                                                   "product_bullet_point", "product_description"])
    prod = prod[(prod.product_locale == "us") & prod.product_id.isin(wanted)].drop_duplicates("product_id")

    vocab = category_vocab()
    OUT.mkdir(parents=True, exist_ok=True)
    n_cat = 0
    with gzip.open(OUT / "products.jsonl.gz", "wt", encoding="utf-8") as f:
        for r in prod.itertuples(index=False):
            desc = " ".join(_s(x) for x in [r.product_bullet_point, r.product_description] if _s(x))
            desc = re.sub(r"<[^>]+>", " ", desc)
            cat = derive_category(_s(r.product_title), vocab)
            n_cat += cat is not None
            f.write(json.dumps({
                "id": r.product_id,
                "name": _s(r.product_title),
                "brand": _s(r.product_brand).strip().lower(),
                "color": _s(r.product_color).strip().lower(),
                "category": cat,
                "description": re.sub(r"\s+", " ", desc).strip()[:DESC_CHARS],
            }) + "\n")

    with open(OUT / "queries.jsonl", "w", encoding="utf-8") as f:
        for split, ids in ((("train" if n_train else "dev"), dev), ("test", test)):
            for qid in ids:
                rows = ex[ex.query_id == qid]
                f.write(json.dumps({
                    "query_id": int(qid), "split": split, "query": rows["query"].iloc[0],
                    "labels": dict(zip(rows.product_id, rows.esci_label)),
                }) + "\n")

    print(f"{len(dev)} dev + {len(test)} test queries, {len(prod)} products "
          f"({n_cat} with a derived category) -> {OUT}")


if __name__ == "__main__":
    # python prepare.py examples.parquet products.parquet [n_train_queries]
    main(sys.argv[1], sys.argv[2], int(sys.argv[3]) if len(sys.argv) > 3 else 0)
