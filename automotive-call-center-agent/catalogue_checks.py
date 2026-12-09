"""Offline checks for catalogues - no network, no model.

    .venv/bin/python catalogue_checks.py

A WooCommerce store is faked at the HTTP layer, so this runs anywhere in a
second. It covers what decides what an agent may say about products: no
price ever survives, a store is read page by page, a stale store is refreshed
in the background (never inside a customer's turn), two processes never read
the same store at once, and each agent states its own local time.
PASS/FAIL per check; exit code 0 = all passed.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time

os.environ["CATALOGUES_DIR"] = tempfile.mkdtemp()
os.environ["CATALOGUE_ALLOW_PRIVATE_HOSTS"] = "1"  # the fake store needs no DNS
os.environ["CATALOGUE_STORE_PAGE_PAUSE"] = "0"
os.environ.setdefault("ANTHROPIC_API_KEY", "test-not-used")

import catalogue  # noqa: E402
from agent import local_now, local_time_label  # noqa: E402

failures: list[str] = []


def check(label: str, ok) -> None:
    print(("PASS " if ok else "FAIL ") + label)
    if not ok:
        failures.append(label)


PRODUCTS = [
    {"id": 1, "name": "KTM 450 SX-F", "sku": "F0101V1", "type": "simple",
     "permalink": "https://shop.example/product/ktm-450-sx-f/",
     "short_description": "<p>Motocross race bike. Only AED 39,900 this month!</p>",
     "brands": [{"name": "KTM"}], "categories": [{"name": "Motocross"}, {"name": "Bikes &amp; Frames"}],
     "attributes": [{"name": "Brand", "terms": [{"name": "KTM"}]}],
     "is_in_stock": True, "stock_availability": {"text": "Only 2 left in stock"},
     "prices": {"price": "39900"}, "price_html": "<span>39,900 AED</span>"},
    {"id": 2, "name": "FIST Stocker Kids Glove", "sku": "", "type": "variable",
     "permalink": "https://shop.example/product/fist-stocker/", "short_description": "",
     "description": "<div>Kids glove.</div>", "brands": [],
     "categories": [{"name": "Gloves"}],
     "attributes": [{"name": "Size", "terms": [{"name": "S"}, {"name": "M"}, {"name": "L"}]},
                    {"name": "Brand", "terms": [{"name": "FIST"}]},
                    {"name": "Price band", "terms": [{"name": "Budget"}]}],
     "is_in_stock": False, "stock_availability": {"text": ""}},
    {"id": 3, "name": "", "sku": "X"},  # nothing to recommend by
]


class FakeResponse:
    def __init__(self, body: bytes, headers: dict, status: int = 200, url: str = ""):
        self._body, self.headers, self.status_code, self.url = body, headers, status, url
        self.ok = status < 400
        self.is_redirect = False

    def iter_content(self, chunk_size=65536):
        yield self._body

    def close(self):
        pass


requests_made: list[dict] = []


def fake_get(url, params=None, **kwargs):
    requests_made.append({"url": url, **(params or {})})
    page = int((params or {}).get("page") or 1)
    products = PRODUCTS[:2] if page == 1 else PRODUCTS[2:]
    return FakeResponse(json.dumps(products).encode(), {"X-WP-TotalPages": "2", "X-WP-Total": "3"}, url=url)


catalogue.requests.get = fake_get

# -- mapping a store product: never a price ------------------------------------------
item = catalogue._woo_item(PRODUCTS[0])
check("store product: title, brand, category, availability and link",
      item["title"] == "KTM 450 SX-F" and item["brand"] == "KTM" and item["id"] == "F0101V1"
      and item["attributes"]["category"] == "Motocross, Bikes & Frames"
      and item["attributes"]["availability"] == "Only 2 left in stock"
      and item["url"] == "https://shop.example/product/ktm-450-sx-f/")
check("store product: money in its text is masked, no price field kept",
      "39,900" not in json.dumps(item) and "[price on request]" in item["description"]
      and "prices" not in item and "price_html" not in item)
glove = catalogue._woo_item(PRODUCTS[1])
check("variable product: sizes kept, brand from its attribute, a price-like attribute dropped",
      glove["attributes"]["size"] == "S, M, L" and glove["brand"] == "FIST"
      and "price band" not in glove["attributes"] and glove["attributes"]["availability"] == "Out of stock"
      and glove["id"] == "2" and glove["description"] == "Kids glove.")
check("a product with no name is skipped", catalogue._woo_item(PRODUCTS[2]) is None)
bike = catalogue._woo_item({"name": "2027 KTM 690 Enduro R", "attributes": [{"name": "Model Year", "terms": [{"name": "2027"}]}]})
check("a motorcycle's model year is its year, for the year filter", bike["year"] == "2027")

# -- reading a store page by page -----------------------------------------------------
requests_made.clear()
parsed = catalogue.fetch_woocommerce("https://shop.example/")
check("store read through its public Store API, every page, 100 at a time",
      [r["page"] for r in requests_made] == [1, 2]
      and requests_made[0]["url"] == "https://shop.example/wp-json/wc/store/v1/products"
      and requests_made[0]["per_page"] == 100 and len(parsed["items"]) == 2)
check("the products are asked for without their prices",
      "price" not in requests_made[0]["_fields"])
try:
    catalogue.fetch_woocommerce("http://shop.example")
    refused = False
except catalogue.CatalogueError:
    refused = True
check("a store address that is not https is refused", refused)

# -- refreshing in the background ----------------------------------------------------
store = {"id": "w1", "name": "Shop", "source_type": "woocommerce", "store_url": "https://shop.example",
         "refresh_minutes": 1440}
requests_made.clear()
check("first search of a store: nothing yet, read started in the background (not in the turn)",
      catalogue.items_for(store) == [])
for _ in range(50):
    if catalogue.read_snapshot("w1") and not catalogue.syncing("w1"):
        break
    time.sleep(0.05)
snapshot = catalogue.read_snapshot("w1")
check("the background read stores the store's snapshot and releases its lock",
      snapshot and snapshot["item_count"] == 2 and not catalogue.syncing("w1")
      and catalogue.stats("w1")["syncing"] is False)
check("next search: the products, from the snapshot", len(catalogue.items_for(store)) == 2)
check("search finds a product by its name",
      catalogue.search([store], query="450 sx-f")["results"][0]["title"] == "KTM 450 SX-F")

catalogue._lock_path("w2").parent.mkdir(parents=True, exist_ok=True)
catalogue._lock_path("w2").write_text("")
check("a store another process is reading is not read twice",
      catalogue.sync_in_background({**store, "id": "w2"}) is False and catalogue.syncing("w2"))
stale = catalogue._lock_path("w3")
stale.write_text("")
os.utime(stale, (time.time() - catalogue.STORE_LOCK_STALE_SECONDS - 5,) * 2)
check("a lock left by a process that died does not block the next read",
      catalogue.syncing("w3") is False)

other = {**store, "store_url": "https://another.example"}
check("a snapshot of another store is never served", catalogue.items_for(other) == [])

# -- prices, only for an agent allowed to share them -------------------------------------
priced = {"id": 9, "name": "KTM 450 SX-F", "short_description": "Only AED 39,900 this month!", "on_sale": True,
          "prices": {"price": "37900", "regular_price": "39900", "sale_price": "37900", "currency_code": "AED",
                     "currency_minor_unit": 0, "price_range": None}}
check("a store item keeps no price unless allowed", "price" not in catalogue._woo_item(priced))
shown = catalogue._woo_item(priced, include_prices=True)
check("allowed: the current price with its currency, on sale shown",
      shown["price"] == "AED 37,900 (on sale, was AED 39,900)")
check("allowed: money written in the description stays masked (it may be stale)",
      "39,900 this month" not in shown["description"])
check("a product with options shows its price range",
      catalogue._woo_item({"name": "Boots", "prices": {"price": "120", "currency_code": "AED", "currency_minor_unit": 0,
                                                        "price_range": {"min_amount": "120", "max_amount": "150"}}},
                          include_prices=True)["price"] == "AED 120 to AED 150")
check("cents and 'price on request' (0)",
      catalogue._woo_item({"name": "Oil", "prices": {"price": "1250", "currency_code": "USD", "currency_minor_unit": 2}},
                          include_prices=True)["price"] == "USD 12.50"
      and "price" not in catalogue._woo_item({"name": "Bike", "prices": {"price": "0", "currency_code": "AED"}},
                                             include_prices=True))

requests_made.clear()
catalogue.fetch_woocommerce("https://shop.example", include_prices=True)
check("allowed: the store is asked for its prices too", "prices" in requests_made[0]["_fields"])

feed = (b"<rss><channel><item><title>Ranger</title><price>45000 USD</price><sale_price>43000 USD</sale_price>"
        b"<cost_price>39000 USD</cost_price><margin>12%</margin><monthly_payment>800</monthly_payment></item></channel></rss>")
plain = catalogue.parse_feed(feed)["items"][0]
kept = catalogue.parse_feed(feed, include_prices=True)
check("a feed keeps no price unless allowed", "price" not in plain and "sale_price" not in plain)
check("allowed: only the feed's price and sale price - never cost, margin or financing",
      kept["items"][0]["price"] == "45000 USD" and kept["items"][0]["sale_price"] == "43000 USD"
      and "cost_price" not in json.dumps(kept["items"]) and "margin" not in json.dumps(kept["items"])
      and "800" not in json.dumps(kept["items"]))

priced_store = {**store, "id": "p1", "include_prices": True}
catalogue._write_snapshot("p1", {"id": "p1", "feed_url": "https://shop.example", "items": [shown],
                                 "item_count": 1, "synced_epoch": time.time(), "include_prices": True})
check("allowed: search results carry the price",
      catalogue.search([priced_store], query="450")["results"][0]["price"].startswith("AED 37,900"))
switched_off = {**priced_store, "include_prices": False}
check("switched off: a copy read with prices never shows them, and is read again",
      "price" not in catalogue.search([switched_off], query="450")["results"][0]
      and catalogue.syncing("p1"))

# -- the agent's own clock ----------------------------------------------------------------
check("an agent's metadata names its own time zone",
      local_time_label({"timezone": "Asia/Dubai", "timezone_label": "UAE"}) == "UAE time"
      and local_time_label(None) == "Lebanon time"
      and local_time_label({"timezone": "Asia/Beirut"}) == "Lebanon time")
check("an unknown time zone falls back instead of failing", bool(local_now({"timezone": "Not/AZone"})))

print(f"\n{len(failures)} failure(s)")
sys.exit(1 if failures else 0)
