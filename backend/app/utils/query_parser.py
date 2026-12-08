import spacy
import re
import json
from functools import lru_cache
from rapidfuzz import process, fuzz

# Only the tagger + lemmatizer are needed for query parsing. Disabling the
# dependency parser and NER cuts per-query spaCy time substantially.
nlp = spacy.load("en_core_web_sm", disable=["parser", "ner"])

# ---------------------------------------------------------------------------
# Synonym Map — loaded from MongoDB on startup, seeded with sensible defaults
# ---------------------------------------------------------------------------
SYNONYM_MAP = {
    "categories": {
        "shoes": ["footwear", "sneakers", "kicks", "trainers", "runners", "sports shoes",
                  "running shoes", "shoe", "joggers", "loafers"],
        "shirts": ["shirt", "tshirt", "t-shirt", "top", "tee", "polo",
                   "formal shirt", "casual shirt", "blouse", "jersey"],
        "phone": ["mobile", "smartphone", "cellphone", "handset", "iphone", "android",
                  "phones", "mobiles", "smartphones"],
        "earphone": ["earphones", "earbuds", "headphones", "headset", "airpods",
                     "tws", "wireless earbuds", "earpiece", "in-ear"],
        "laptop": ["laptops", "notebook", "computer", "macbook", "chromebook",
                   "ultrabook", "notebooks"],
        "watches": ["watch", "smartwatch", "wristwatch", "timepiece", "fitness band",
                    "fitness tracker", "smart band"],
        "bags": ["bag", "backpack", "purse", "handbag", "tote", "satchel", "clutch"],
        "jeans": ["denim", "denims", "jeans pants"],
        "jackets": ["jacket", "hoodie", "sweatshirt", "coat", "blazer"],
        "sandals": ["sandal", "flip flops", "slippers", "chappal", "chappals"],
    },
    "brands": {
        "nike": ["nikes", "nke"],
        "adidas": ["addidas", "adiddas", "adidass"],
        "samsung": ["samung", "samsng", "samusng"],
        "apple": ["iphone", "macbook", "airpods"],
        "oneplus": ["one plus", "1+", "1 plus"],
        "xiaomi": ["mi", "redmi", "poco"],
        "boat": ["b0at", "b-oat"],
        "hp": ["hewlett packard", "hewlett-packard"],
        "lenovo": ["lenvo", "lenovoo"],
        "sony": ["snoy", "soony"],
    }
}

# Multi-word synonym normalisation (applied before tokenisation)
MULTIWORD_SYNONYM_PATTERNS = [
    (r"smart\s*phones?", "phone"),
    (r"running\s*shoes?", "shoes"),
    (r"sports?\s*shoes?", "shoes"),
    (r"t-?shirts?", "shirts"),
    (r"ear\s*phones?", "earphone"),
    (r"ear\s*buds?", "earphone"),
    (r"head\s*phones?", "earphone"),
    (r"wrist\s*watch", "watches"),
    (r"smart\s*watch", "watches"),
    (r"lap\s*top", "laptop"),
    (r"back\s*pack", "bags"),
    (r"hand\s*bag", "bags"),
    (r"flip\s*flops?", "sandals"),
]

# ---------------------------------------------------------------------------
# Sort Intent Patterns — matched before tokenisation
# ---------------------------------------------------------------------------
SORT_INTENT_PATTERNS = {
    "price_asc": [
        r"\b(cheap(?:est)?|lowest\s+price|most\s+affordable|least\s+expensive|"
        r"budget(?:\s+friendly)?|economical|inexpensive)\b"
    ],
    "price_desc": [
        r"\b(most\s+expensive|high(?:est)?\s+price|premium|luxury|"
        r"high[- ]?end|costl(?:y|ier))\b"
    ],
    "rating_desc": [
        r"\b(best\s+rated|top[- ]rated|highest[- ]rated|most\s+popular|"
        r"top\s+pick|best\s+seller|highly\s+rated|most\s+reviewed)\b"
    ],
    "discount_desc": [
        r"\b(most\s+discounted|best\s+deal|best\s+offer|highest\s+discount|"
        r"biggest\s+deal|max(?:imum)?\s+discount)\b"
    ],
    "newest": [
        # explicit cues only: "new anti-aging cream" is about the cream, not a sort order
        r"\b(newest|latest|just\s+arrived|new\s+arrival(?:s)?)\b"
    ],
}

# Sale / offer intent
SALE_PATTERN = (
    r"\b(sale|discounted|on\s+sale|on\s+offer|clearance|deal(?:s)?|"
    r"offer(?:s)?|\d+\s*%\s*off|flash\s*sale)\b"
)

# In-stock intent
STOCK_PATTERN = r"\b(in\s+stock|available|ready\s+to\s+ship|available\s+now)\b"

# Words that should NEVER be treated as entity tokens
STOP_WORDS = {
    "suggest", "show", "tell", "find", "give", "want", "need", "looking",
    "for", "me", "i", "a", "an", "the", "some", "this", "thsi", "search",
    "please", "can", "you", "best", "good", "nice", "great", "suggested",
    "suggestion", "buy", "get", "order", "purchase", "under", "below",
    "above", "over", "between", "and", "or", "with", "at", "in", "on",
    "rs", "inr", "rupee", "rupees", "upto", "price", "cost", "worth",
    "around", "approximately", "cheap", "affordable", "budget", "premium",
    # Sale / intent words — don't leak into ES must clause
    "sale", "offer", "offers", "deal", "deals", "discount", "discounted",
    "clearance", "off", "percent", "flash",
    # Stock intent words
    "stock", "available", "availability", "now", "ready",
    # Misc noise
    "any", "all", "more", "less", "most", "least", "very", "much",
}

# Colours (extended)
COLORS = [
    "red", "blue", "black", "white", "green", "yellow", "pink", "brown",
    "grey", "gray", "orange", "purple", "silver", "gold", "navy", "maroon",
    "beige", "cream", "olive", "violet", "magenta", "cyan", "turquoise",
    "coral", "lavender", "teal", "indigo", "khaki", "charcoal",
]

# Gender tokens — checked BEFORE fuzzy brand matching to avoid mis-matches
GENDERS = ["men", "women", "boys", "girls", "unisex", "male", "female",
           "mens", "womens", "kids", "children", "child", "man", "woman"]

# Canonical brand list
BRANDS = [
    "nike", "adidas", "puma", "reebok", "campus", "sparx", "bata", "woodland",
    "apple", "samsung", "oneplus", "xiaomi", "realme", "vivo", "oppo", "motorola",
    "sony", "boat", "jbl", "noise", "boult",
    "allen solly", "peter england", "van heusen", "louis philippe", "arrow", "ucb",
    "titan", "fastrack", "casio", "fossil", "sonata", "timex",
    "hp", "dell", "lenovo", "asus", "acer", "msi",
    "skechers", "new balance", "asics", "fila", "converse", "vans",
    "red tape", "h&m", "zara", "crocs", "levis", "levi's",
]

# Canonical category list
RAW_CATEGORIES = [
    "shoes", "phone", "earphone", "shirts", "watches", "laptop",
    "sandals", "boots", "heels", "flats", "slippers", "sneakers",
    "pants", "jeans", "jackets", "dresses",
    "mobile", "smartphone", "tablet", "camera",
    "bags", "wallets", "belts",
]

# Price patterns — support ₹, Rs, INR prefixes and word-based operators
PRICE_PATTERNS = [
    (r"between\s*[₹$rs]*\s*(\d+)\s*(?:and|to|-)\s*[₹$rs]*\s*(\d+)", "between"),
    (r"(?:under|below|less\s*than)\s*[₹$rs]*\s*(\d+)", "<"),
    (r"(?:above|over|greater\s*than|more\s*than)\s*[₹$rs]*\s*(\d+)", ">"),
    (r"(?:upto|up\s*to|atmost|at\s*most)\s*[₹$rs]*\s*(\d+)", "<="),
    (r"(?:atleast|at\s*least|minimum|min)\s*[₹$rs]*\s*(\d+)", ">="),
    # Bare ₹/Rs prefix: "₹5000", "Rs 2000"
    (r"[₹]\s*(\d+)", "<="),
    (r"\brs\.?\s*(\d+)", "<="),
]

# Discount-specific price patterns: "50% off", "20 percent discount"
DISCOUNT_PATTERN = r"\b(\d{1,2})\s*(?:%|percent(?:age)?)\s*(?:off|discount)\b"

# ---------------------------------------------------------------------------
# Entity knowledge base helpers
# ---------------------------------------------------------------------------

@lru_cache(maxsize=8192)
def _lemma(word: str) -> str:
    """Memoised single-word lemma (avoids re-running spaCy for the same word)."""
    if not word:
        return word
    doc = nlp(word)
    return doc[0].lemma_ if len(doc) else word


def _lemmatize_list(word_list):
    return list(set(token.lemma_ for token in nlp(" ".join(word_list))))


CATEGORIES = _lemmatize_list(RAW_CATEGORIES)


def update_entities(new_brands=None, new_categories=None):
    global BRANDS, RAW_CATEGORIES, CATEGORIES
    if new_brands:
        normalized = [b.lower().strip() for b in new_brands if b]
        BRANDS = list(set(BRANDS + normalized))
    if new_categories:
        normalized = [c.lower().strip() for c in new_categories if c]
        RAW_CATEGORIES = list(set(RAW_CATEGORIES + normalized))
        CATEGORIES = _lemmatize_list(RAW_CATEGORIES)


def add_synonyms(field: str, key: str, new_synonyms: list):
    from app.db import synonym_collection

    if field not in SYNONYM_MAP:
        SYNONYM_MAP[field] = {}

    key = key.lower()
    # Never let a synonym swallow another canonical entity: auto-discovered
    # synonyms for "shoes" include "boots", which is its own category.
    canonical = (set(RAW_CATEGORIES) | set(BRANDS)) - {key}
    new_synonyms = [s for s in new_synonyms if s.lower() not in canonical]
    current = SYNONYM_MAP[field].get(key, [])
    updated = list(set(current + [s.lower() for s in new_synonyms]))

    if len(updated) > len(current):
        # replace the dict rather than grow it: other threads may be iterating it
        SYNONYM_MAP[field] = {**SYNONYM_MAP[field], key: updated}
        try:
            synonym_collection.update_one(
                {"_id": field},
                {"$addToSet": {f"data.{key}": {"$each": [s.lower() for s in new_synonyms]}}},
                upsert=True,
            )
        except Exception as e:
            print(f"Failed to persist synonyms: {e}")


def load_synonyms_from_db():
    from app.db import synonym_collection
    try:
        for doc in synonym_collection.find({}):
            _id = doc["_id"]
            data = doc.get("data", {})
            # Merge (don't overwrite hardcoded defaults)
            for k, v in data.items():
                existing = SYNONYM_MAP.get(_id, {}).get(k, [])
                SYNONYM_MAP[_id] = {**SYNONYM_MAP.get(_id, {}), k: list(set(existing + v))}
        print(f"Synonyms loaded from DB for: {list(SYNONYM_MAP.keys())}")
    except Exception as e:
        print(f"Error loading synonyms from DB: {e}")


# ---------------------------------------------------------------------------
# Low-level helpers
# ---------------------------------------------------------------------------

# Every word that appears in the catalog's product names. A query word the
# catalog itself uses ("aquarium", "skirt", "books") is a real word, not a typo,
# so it is never fuzzy-"corrected" into a brand or category ("aquarius",
# "shirts", "boots"). Filled at startup by set_catalog_vocab().
CATALOG_VOCAB: set[str] = set()
_WORD = re.compile(r"[a-z0-9]+(?:['&][a-z0-9]+)*")


def set_catalog_vocab(names) -> int:
    """Learn the catalog's vocabulary from product names (and their lemmas)."""
    words = set()
    for name in names:
        words.update(_WORD.findall((name or "").lower()))
    CATALOG_VOCAB.update(words)
    return len(CATALOG_VOCAB)


@lru_cache(maxsize=1)
def _english_words() -> frozenset:
    """Common English words: the whole-word entries (4+ letters) of the
    embedding model's tokenizer vocabulary (~20k words). Real words such as
    "wear" or "steps" are in it; typos such as "sheos" or "samusng" are not.
    Empty when semantic search is off (then only the catalog vocabulary counts)."""
    try:
        from app.utils import embeddings

        if not embeddings.ENABLED:
            return frozenset()
        from huggingface_hub import hf_hub_download
        from tokenizers import Tokenizer

        vocab = Tokenizer.from_file(hf_hub_download(embeddings.REPO, "tokenizer.json")).get_vocab()
        return frozenset(w for w in vocab if w.isalpha() and len(w) >= 4)
    except Exception as e:
        print(f"English word list unavailable: {e}")
        return frozenset()


def is_real_word(token: str) -> bool:
    """A word the catalog uses or a common English word: never a typo."""
    if token in CATALOG_VOCAB or token in _english_words():
        return True
    lemma = _lemma(token)
    return lemma in CATALOG_VOCAB or lemma in _english_words()


def _may_be_typo(token: str) -> bool:
    """Only unknown words of 4+ letters are typo candidates."""
    return len(token) >= 4 and not is_real_word(token)


def _fuzzy_match(token: str, choices: list, threshold: int = 72) -> str | None:
    if not choices or not token or not _may_be_typo(token):
        return None
    result = process.extractOne(token, choices, scorer=fuzz.ratio)
    if result and result[1] >= threshold:
        return result[0]
    return None


def _resolve_synonym(token: str) -> str:
    """Replace token with canonical key if it appears in any synonym list."""
    for field in ("categories", "brands"):
        if field not in SYNONYM_MAP:
            continue
        for key, synonyms in SYNONYM_MAP[field].items():
            if token in synonyms:
                return key
    return token


def _apply_multiword_synonyms(query: str) -> str:
    for pattern, replacement in MULTIWORD_SYNONYM_PATTERNS:
        query = re.sub(pattern, replacement, query, flags=re.IGNORECASE)
    return query


def _extract_sort_intent(query: str) -> tuple[str | None, str]:
    """Detect sort intent and strip those words from the query.
    Returns (sort_by, cleaned_query)."""
    for sort_key, patterns in SORT_INTENT_PATTERNS.items():
        for pattern in patterns:
            m = re.search(pattern, query, re.IGNORECASE)
            if m:
                cleaned = query[: m.start()].rstrip() + " " + query[m.end():].lstrip()
                return sort_key, cleaned.strip()
    return None, query


def get_spelling_suggestion(token: str) -> str | None:
    """Return a spelling suggestion for a misspelled brand or category token."""
    # Pick the closest brand OR category (not "brands first"), so "sheos"
    # suggests "shoes" rather than the weaker brand match "skechers".
    best = None
    for choices in (BRANDS, RAW_CATEGORIES):
        result = process.extractOne(token, choices, scorer=fuzz.ratio)
        if result and result[1] >= 60 and (best is None or result[1] > best[1]):
            best = result
    if best and best[0] != token:
        return best[0]
    return None


def build_did_you_mean(original_query: str, parsed: dict) -> str | None:
    """If the parsed result found entities via fuzzy matching, build a
    'Did you mean …?' suggestion string to show the user."""
    corrections = []
    for token in re.findall(r"[a-z0-9&']+", original_query.lower()):
        if len(token) < 3 or token.isdigit() or _is_known_word(token):
            continue
        suggestion = get_spelling_suggestion(token)
        if suggestion and suggestion.lower() != token:
            corrections.append((token, suggestion))

    if not corrections:
        return None

    result = original_query
    for original, corrected in corrections:
        result = re.sub(rf"\b{re.escape(original)}\b", corrected, result, flags=re.IGNORECASE)
    return result if result.lower() != original_query.lower() else None


def _is_known_word(token: str) -> bool:
    """True if a token is already a valid entity, synonym, intent or filler word,
    so it must never be 'corrected' (e.g. 'boat' -> 'boots', 'stock' -> 'fastrack')."""
    if is_real_word(token):  # catalog word or common English word: not a typo
        return True
    known = set(BRANDS) | set(RAW_CATEGORIES) | set(COLORS) | set(GENDERS) | STOP_WORDS
    lemma = _lemma(token).lower()
    for candidate in (token, lemma):
        if candidate in known:
            return True
        canonical = _resolve_synonym(candidate)
        # A synonym like "kicks" -> "shoes" is a valid word; a stored misspelling
        # like "samusng" -> "samsung" should still get a "Did you mean".
        if canonical in known and fuzz.ratio(candidate, canonical) < 75:
            return True
    intent_patterns = [p for ps in SORT_INTENT_PATTERNS.values() for p in ps]
    intent_patterns += [SALE_PATTERN, STOCK_PATTERN]
    return any(re.search(p, token, re.IGNORECASE) for p in intent_patterns)


# ---------------------------------------------------------------------------
# Main parser
# ---------------------------------------------------------------------------

def parse_query(query: str) -> dict:
    raw_query = query.lower().strip()
    query = _apply_multiword_synonyms(raw_query)

    result = {
        "keywords": [],
        "category": None,
        "brand": None,
        "color": None,
        "gender": None,
        "price_min": None,
        "price_max": None,
        # NEW fields
        "sort_by": None,
        "is_sale": False,
        "in_stock": False,
        "min_discount": None,
        "did_you_mean": None,
        "fuzzy": [],   # fields found by typo-correction (less certain than exact matches)
        "text": "",    # the query minus sort / price / discount phrases, for text relevance
    }

    # ---- 0. Sort intent (before price, so "cheapest" doesn't get swallowed) ----
    sort_intent, query = _extract_sort_intent(query)
    result["sort_by"] = sort_intent

    # Map price_asc sort to also imply "show cheapest" — don't set price_max
    # (just influence ES sort order later)

    # ---- 0.5 Sale / discount intent ----
    if re.search(SALE_PATTERN, query, re.IGNORECASE):
        result["is_sale"] = True

    # ---- 0.6 In-stock intent ----
    if re.search(STOCK_PATTERN, query, re.IGNORECASE):
        result["in_stock"] = True

    # ---- 0.7 Percentage discount pattern: "50% off" ----
    disc_match = re.search(DISCOUNT_PATTERN, query, re.IGNORECASE)
    if disc_match:
        result["min_discount"] = int(disc_match.group(1))
        query = query[: disc_match.start()] + query[disc_match.end():]

    # ---- 1. Extract price ranges first (regex, before spaCy tokenisation) ----
    for pattern, op in PRICE_PATTERNS:
        m = re.search(pattern, query)
        if m:
            if op == "between":
                result["price_min"] = int(m.group(1))
                result["price_max"] = int(m.group(2))
            else:
                val = int(m.group(1))
                if op in ("<", "<="):
                    result["price_max"] = val
                elif op in (">", ">="):
                    result["price_min"] = val
            # Remove matched price text so it doesn't pollute keywords
            query = query[: m.start()] + query[m.end():]
            break

    # Text relevance uses the user's own words (no synonym rewriting: titles
    # say "earbuds", not "earphone"), minus the sort / discount / price phrases.
    text = raw_query
    for patterns in SORT_INTENT_PATTERNS.values():
        for pat in patterns:
            text = re.sub(pat, " ", text, flags=re.IGNORECASE)
    text = re.sub(DISCOUNT_PATTERN, " ", text, flags=re.IGNORECASE)
    for pattern, _ in PRICE_PATTERNS:
        text = re.sub(pattern, " ", text)
    result["text"] = re.sub(r"\s+", " ", text).strip()
    doc = nlp(query)
    used_tokens = set()  # track which token indices have been consumed
    cat_word = None      # the query word the current category came from

    for i, token in enumerate(doc):
        if i in used_tokens:
            continue

        raw = token.text.lower()
        lemma = token.lemma_.lower()

        # Skip punctuation, numbers, stop words
        if token.is_punct or token.like_num or raw in STOP_WORDS or token.is_space:
            continue

        norm = _resolve_synonym(raw)
        norm_lemma = _resolve_synonym(lemma)

        # ---- 2. Color (exact) ----
        if result["color"] is None:
            if norm in COLORS or norm_lemma in COLORS:
                result["color"] = norm if norm in COLORS else norm_lemma
                used_tokens.add(i)
                continue
            col = _fuzzy_match(norm, COLORS, threshold=85)  # tight — avoid 'god'→'gold'
            if col:
                result["color"] = col
                result["fuzzy"].append("color")
                used_tokens.add(i) 
                continue

        # ---- 3. Gender (exact, STRICTLY before brand fuzzy) ----
        if result["gender"] is None:
            if norm in GENDERS or norm_lemma in GENDERS:
                gender_map = {
                    "man": "men", "male": "men",
                    "woman": "women", "female": "women",
                    "child": "kids", "children": "kids",
                    "boys": "men", "girls": "women",
                }
                g = norm if norm in GENDERS else norm_lemma
                result["gender"] = gender_map.get(g, g)
                used_tokens.add(i)
                continue

        # ---- 4. Category (exact / synonym / lemma) ----
        # In English the main noun comes last: "dress shirts" are shirts,
        # "jean jacket" is a jacket. So a later category word replaces an
        # earlier one, and the earlier word goes back into the keywords.
        exact_cat = None
        if norm in RAW_CATEGORIES:
            exact_cat = norm
        elif norm_lemma in RAW_CATEGORIES:
            exact_cat = norm_lemma
        else:
            cat_lemma = _lemma(norm)
            exact_cat = next((rc for rc in RAW_CATEGORIES if _lemma(rc) == cat_lemma), None)
        if exact_cat is not None:
            if result["category"] is not None and cat_word is not None:
                result["keywords"].append(cat_word)
            result["category"] = exact_cat
            # Reached only through a synonym ("top" -> shirts, "notebook" ->
            # laptop)? Then it's a guess: rank it higher, don't filter on it.
            if "category" in result["fuzzy"]:
                result["fuzzy"].remove("category")
            if _lemma(raw) != _lemma(exact_cat) and raw != exact_cat:
                result["fuzzy"].append("category")
            cat_word = lemma or raw
            used_tokens.add(i)
            continue

        # ---- 5. Brand — EXACT match comes before fuzzy category ----
        # This ensures known brand tokens (e.g. "boat") are never mis-classified
        # as a fuzzy category match (e.g. "boots").
        if result["brand"] is None:
            if norm in BRANDS:
                result["brand"] = norm
                used_tokens.add(i)
                continue

        # ---- 4b. Fuzzy category (only if not an exact brand) ----
        if result["category"] is None and result["brand"] is None:
            cat_lemma = _lemma(norm)
            # Raise threshold to 80 to avoid false positives like boat→boots
            fuzzy_cat_lemma = _fuzzy_match(cat_lemma, CATEGORIES, threshold=80)
            if not fuzzy_cat_lemma:
                # Typos can break lemmatisation ("sheos" -> "sheo"), so also
                # compare the surface form against the raw category names.
                raw_hit = _fuzzy_match(norm, RAW_CATEGORIES, threshold=80)
                fuzzy_cat_lemma = _lemma(raw_hit) if raw_hit else None
            if fuzzy_cat_lemma:
                for raw_cat in RAW_CATEGORIES:
                    if _lemma(raw_cat) == fuzzy_cat_lemma:
                        result["category"] = raw_cat
                        result["fuzzy"].append("category")
                        cat_word = lemma or raw
                        used_tokens.add(i)
                        break
                if result["category"]:
                    continue

        # ---- 5b. Fuzzy brand (for typos like "nikey", "addidas") ----
        if result["brand"] is None:
            br = _fuzzy_match(norm, BRANDS, threshold=72)
            if br:
                result["brand"] = br
                result["fuzzy"].append("brand")
                used_tokens.add(i)
                continue

        # ---- 6. Residual keyword ----
        if raw not in STOP_WORDS and len(raw) > 1 and not token.is_stop:
            result["keywords"].append(lemma if lemma else raw)

    # Deduplicate keywords and remove any that match resolved entities
    resolved_entities = {
        result["category"], result["brand"], result["color"], result["gender"]
    } - {None}

    seen = set()
    clean_kw = []
    for kw in result["keywords"]:
        if kw not in seen and kw not in resolved_entities and kw not in STOP_WORDS:
            seen.add(kw)
            clean_kw.append(kw)
    result["keywords"] = clean_kw

    # ---- 7. Did-you-mean (spelling hint for frontend) ----
    result["did_you_mean"] = build_did_you_mean(raw_query, result)

    return result


# ---------------------------------------------------------------------------
# Autocomplete helper — returns prefix suggestions from entity lists
# ---------------------------------------------------------------------------

def get_autocomplete_suggestions(prefix: str, limit: int = 5) -> list[dict]:
    """Return structured autocomplete suggestions based on a partial query prefix.
    Each suggestion has a `text` and `type` (brand | category | query)."""
    prefix = prefix.lower().strip()
    if len(prefix) < 1:
        return []

    suggestions = []
    seen = set()

    # 1. Category matches
    for cat in RAW_CATEGORIES:
        if cat.startswith(prefix) and cat not in seen:
            suggestions.append({"text": cat, "type": "category"})
            seen.add(cat)

    # 2. Brand matches
    for brand in BRANDS:
        if brand.startswith(prefix) and brand not in seen:
            suggestions.append({"text": brand, "type": "brand"})
            seen.add(brand)

    # 3. Fuzzy fallbacks if not enough results
    if len(suggestions) < limit:
        fuzzy_cats = process.extract(prefix, RAW_CATEGORIES, scorer=fuzz.partial_ratio, limit=limit)
        for cat, score, _ in fuzzy_cats:
            if score >= 60 and cat not in seen:
                suggestions.append({"text": cat, "type": "category"})
                seen.add(cat)

        fuzzy_brands = process.extract(prefix, BRANDS, scorer=fuzz.partial_ratio, limit=limit)
        for brand, score, _ in fuzzy_brands:
            if score >= 60 and brand not in seen:
                suggestions.append({"text": brand, "type": "brand"})
                seen.add(brand)

    return suggestions[:limit]


# ---------------------------------------------------------------------------
# Standalone test
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    test_queries = [
        "red nike shoes for men under 3000",
        "sheos for men",                      # typo
        "earbuds below ₹500",                 # rupee symbol
        "smartphone under Rs 15000",           # Rs prefix
        "blue laptop for women between 40000 and 80000",
        "suggest me some good watches",
        "cheapest adidas shoes",               # sort intent
        "best rated samsung phones",           # sort intent
        "50% off jackets",                     # discount intent
        "latest earphones on sale",            # sale + newest
        "samusng phone",                       # typo → did_you_mean
        "boat earphones in stock",             # in_stock
    ]
    for q in test_queries:
        print(f"\nQuery : {q}")
        print(f"Parsed: {json.dumps(parse_query(q), default=str)}")

