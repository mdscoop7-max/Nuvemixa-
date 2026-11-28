import pytest
import nv_public_products


@pytest.fixture(autouse=True)
def isolate_public_feed(monkeypatch):
    """Catalogue tests must not make live Render calls or depend on production data."""
    import nv_storefront_promotions
    monkeypatch.setattr(nv_storefront_promotions,'fetch',lambda: {'offers': [], 'sponsors': []})
    monkeypatch.setattr(nv_public_products, 'fetch_extra_products', lambda: [])
