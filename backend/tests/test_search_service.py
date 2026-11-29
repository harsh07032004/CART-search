"""Search-service tests with a fake Elasticsearch client (no ES needed)."""

import pytest

from app.cache import cache
from app.services import product_service
from app.services.product_service import ProductService


class FakeES:
    """Returns hits only when the query's filter set satisfies `accept`."""

    def __init__(self, accept):
        self.accept = accept
        self.bodies = []

    def search(self, index, body):
        self.bodies.append(body)
        filters = body["query"]["bool"]["filter"]
        hits = [{"_id": "1", "_source": {"name": "x", "rating": 4.0}}] if self.accept(filters) else []
        return {"hits": {"hits": hits}}


def _keys(filters):
    out = set()
    for f in filters:
        kind = next(iter(f))
        out.add(next(iter(f[kind])))
    return out


@pytest.fixture(autouse=True)
def _clear_cache():
    cache.clear()
    yield
    cache.clear()


def test_fallback_drops_brand_first_and_keeps_category(monkeypatch):
    monkeypatch.setattr(product_service.settings, "BRAND_MODE", "filter")
    fake = FakeES(lambda f: "brand" not in _keys(f))
    monkeypatch.setattr(product_service, "es_client", fake)

    results = ProductService.search_products("nike jackets under 2000")

    assert results, "fallback should find results once brand is relaxed"
    assert len(fake.bodies) == 2  # original query + one relaxation step
    relaxed = _keys(fake.bodies[-1]["query"]["bool"]["filter"])
    assert "category" in relaxed and "price" in relaxed and "brand" not in relaxed


def test_fallback_never_drops_category(monkeypatch):
    fake = FakeES(lambda f: "category" not in _keys(f))  # only "anything" matches
    monkeypatch.setattr(product_service, "es_client", fake)

    assert ProductService.search_products("nike jackets under 2000") == []
    for body in fake.bodies:
        assert "category" in _keys(body["query"]["bool"]["filter"])


def test_sort_intent_routes_to_price_sort(monkeypatch):
    fake = FakeES(lambda f: True)
    monkeypatch.setattr(product_service, "es_client", fake)

    ProductService.search_products("cheapest adidas shoes")
    assert fake.bodies[0]["sort"][0] == {"price": {"order": "asc"}}


def test_color_and_gender_boost_but_do_not_filter(monkeypatch):
    fake = FakeES(lambda f: True)
    monkeypatch.setattr(product_service, "es_client", fake)

    ProductService.search_products("red shirts for men")
    q = fake.bodies[0]["query"]["bool"]
    assert {"color", "gender"}.isdisjoint(_keys(q["filter"]))
    should_fields = {next(iter(s["term"])) for s in q["should"] if "term" in s}
    assert {"color", "gender"} <= should_fields


def test_meta_search_parses_once(monkeypatch):
    fake = FakeES(lambda f: True)
    monkeypatch.setattr(product_service, "es_client", fake)
    calls = []
    real = product_service.parse_query
    monkeypatch.setattr(product_service, "parse_query", lambda q: calls.append(q) or real(q))

    out = ProductService.search_products_with_meta("nike shoes")
    assert out["total"] == 1
    assert len(calls) == 1


def test_writes_invalidate_cached_searches():
    cache.set("search:abc", [1], ttl=120)
    cache.set("all_products", [1], ttl=120)
    product_service._invalidate_caches()
    assert cache.get("search:abc") is None
    assert cache.get("all_products") is None


# ── Rules measured on Amazon ESCI (eval/esci) ─────────────────────────────────

def _bool(fake):
    return fake.bodies[0]["query"]["bool"]


def test_typed_brand_filters_but_typo_brand_only_boosts(monkeypatch):
    fake = FakeES(lambda f: True)
    monkeypatch.setattr(product_service, "es_client", fake)
    ProductService.search_products("nike shoes")
    assert "brand" in _keys(_bool(fake)["filter"])  # "nike" typed exactly: a rule

    fake.bodies.clear()
    from app.cache import cache
    cache.clear()
    ProductService.search_products("nikey shoes")    # typo-corrected guess: a preference
    q = _bool(fake)
    assert "brand" not in _keys(q["filter"])
    assert any(s.get("term", {}).get("brand", {}).get("value") == "nike" for s in q["should"])


def test_whole_query_text_always_counts(monkeypatch):
    fake = FakeES(lambda f: True)
    monkeypatch.setattr(product_service, "es_client", fake)
    ProductService.search_products("best earbuds")  # parsed to a category only
    texts = [s["multi_match"]["query"] for s in _bool(fake)["should"] if "multi_match" in s]
    assert texts == ["best earbuds"]  # the user's words, not the synonym "earphone"


def test_synonym_only_category_is_a_preference_not_a_filter(monkeypatch):
    fake = FakeES(lambda f: True)
    monkeypatch.setattr(product_service, "es_client", fake)
    ProductService.search_products("high top cleats")  # "top" is a synonym of shirts
    q = _bool(fake)
    assert "category" not in _keys(q["filter"])
    assert any(s.get("term", {}).get("category") for s in q["should"])


def test_words_the_catalog_uses_are_never_typo_corrected():
    from app.utils import query_parser as qp

    qp.set_catalog_vocab(["Aquarium Light for Fish Tank", "Mini Skirt"])
    assert qp.parse_query("aquarium light")["brand"] is None      # not "aquarius"
    assert qp.parse_query("mini skirt")["category"] != "shirts"   # not "shirts"
    assert qp.parse_query("sheos for men")["category"] == "shoes"  # real typo still fixed


def test_last_category_word_is_the_main_noun():
    from app.utils.query_parser import parse_query

    assert parse_query("men's dress shirts")["category"] == "shirts"
    assert parse_query("jean jacket")["category"] == "jackets"


def test_rrf_merge_rewards_products_ranked_well_by_both():
    a, b, c = ({"id": i} for i in "abc")
    merged = product_service._rrf_merge([[a, b, c], [b, c, a]], size=3)
    assert [d["id"] for d in merged][0] == "b"


# ── Stage 3: re-ranking the top candidates ────────────────────────────────────

def test_reranker_reorders_only_the_top_candidates(monkeypatch):
    import numpy as np
    from app.utils import reranker

    docs = [{"id": i, "name": f"p{i}"} for i in range(5)]
    monkeypatch.setattr(reranker, "scores", lambda q, d: np.array([0.1, 0.9, 0.5][: len(d)]))
    out = reranker.rerank("q", docs, depth=3)
    assert [d["id"] for d in out] == [1, 2, 0, 3, 4]  # top 3 reordered, rest untouched


def test_search_keeps_stage2_order_if_reranker_fails(monkeypatch):
    from app.utils import reranker

    fake = FakeES(lambda f: True)
    monkeypatch.setattr(product_service, "es_client", fake)
    monkeypatch.setattr(product_service.settings, "RERANK", True)
    monkeypatch.setattr(reranker, "ENABLED", True)
    monkeypatch.setattr(reranker, "rerank", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no model")))
    assert ProductService.search_products("nike shoes")  # still returns results


def test_reranker_reads_brand_title_and_colour_once():
    from app.utils.reranker import product_text

    assert product_text({"brand": "nike", "name": "Nike Air Shoes", "color": "red"}) == "Nike Air Shoes red"
    assert product_text({"brand": "puma", "name": "Running Shoes", "color": ""}) == "puma Running Shoes"
