# ESCI benchmark sample

Derived from the **Shopping Queries Dataset (ESCI)** by Amazon
(https://github.com/amazon-science/esci-data), licensed under Apache-2.0.
Reddy et al., *Shopping Queries Dataset: A Large-Scale ESCI Benchmark for Improving Product Search*, 2022.

Built by `../prepare.py` (fixed seed 42) from the English "small version" test split:

* `queries.jsonl`: 1,000 queries (250 `dev` for tuning, 750 `test` for the final score), each with its human labels per product (E/S/C/I).
* `products.jsonl.gz`: the 20,137 products judged for those queries: title, brand, colour, a 600-character description, and a category derived from the title with CART's own vocabulary (ESCI has none).

Changes from the original: subset only, HTML stripped from descriptions, text truncated, derived category added.
