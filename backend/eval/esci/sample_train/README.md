# ESCI training sample (for fine-tuning the re-ranker)

2,000 English queries from the **train** split of Amazon's Shopping Queries Dataset (ESCI),
https://github.com/amazon-science/esci-data (Apache-2.0), with the 39,077 products judged for them.
None of these queries is in `../sample/` (the benchmark), which comes from ESCI's test split.

Built with `python eval/esci/prepare.py <examples.parquet> <products.parquet> 2000`.
Used only by `eval/esci/finetune_reranker.py`.
