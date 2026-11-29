import os
import sys

# Unit tests never download the embedding model; semantic search has its own
# benchmark (eval/esci) and is switched on explicitly where tested.
os.environ.setdefault("SEMANTIC_SEARCH", "0")
os.environ.setdefault("RERANK", "0")
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
