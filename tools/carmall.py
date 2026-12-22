"""Shared CarMall (Cyberbiz) storefront access for the finders in this repo.

Every finder here takes its fitment data from the product pages themselves: Jerry keeps
a vehicle table in each product's description, so the product page is the source of
truth and the table layout is the interface contract between him and this code.

Two public, keyless JSON endpoints are enough:
    /categories/brandlist/<brand>.json?page=N  -> product summaries, 25 per page
    /products/<handle>.json                   -> full product incl. body_html and variants

Neither sends a CORS header, so data is baked in at build time, not fetched by the browser.
"""
from __future__ import annotations

import http.client
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request

SITE = "https://www.carmall.com.tw"
# Test only: send requests to a local fake server instead. Every URL written into data.json
# still uses SITE, so a test run can't leak a localhost address into published data.
FETCH_BASE = os.environ.get("CARMALL_FETCH_BASE", "").rstrip("/")
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124 Safari/537.36")
PACE = 0.3          # seconds between requests; ~60 products per brand at most
MAX_PAGES = 40      # hard stop in case the category endpoint ever ignores ?page
_last = [0.0]

# When CarMall can't be reached
# -----------------------------
# From 2026-12-17 every refresh that landed on a GitHub runner in AWS us-west-2 (this repo,
# carmall-ngk-finder and carmall-wiper-finder alike) had each TLS handshake to
# carmall.com.tw reset after ~30s, for the whole run, while runs on Azure runners at the
# same hour were fine. So a connection-level failure (reset, timeout, 5xx, 429) is retried
# with exponential backoff, but within ONE budget shared by every request of the run —
# including across the three build processes: the workflow exports CARMALL_RETRY_DEADLINE
# (epoch seconds) once, before the first build. Outlasting it raises Unreachable, which
# the builds answer by keeping the previous data.json (see finder_build.keep_previous).
# Same scheme as carmall-ngk-finder's tools/fetch_products.py.
RETRY_BUDGET = float(os.environ.get("CARMALL_RETRY_BUDGET", "300"))      # seconds
REQUEST_TIMEOUT = float(os.environ.get("CARMALL_REQUEST_TIMEOUT", "30"))
BACKOFF_FIRST, BACKOFF_CAP = 5.0, 60.0
MIN_ATTEMPT = 3.0   # don't start a retry with less time than this left in the budget
_deadline: list[float | None] = [None]


class FetchError(Exception):
    pass


class NotFound(FetchError):
    """A 404. Still a FetchError, so callers that don't care (the air-filter and brake-pad
    builds) refuse to publish exactly as before; the tyre build reads it as "this product
    left the store" (a 下架 set that the category listing still shows)."""


class Unreachable(FetchError):
    """The server could not be reached (as opposed to answering with something wrong).
    A FetchError subclass, so a caller that doesn't distinguish still refuses to publish."""


def transient(e: BaseException) -> bool:
    if isinstance(e, urllib.error.HTTPError):       # subclass of URLError: check first
        return e.code == 429 or e.code >= 500
    # URLError, ConnectionResetError, TimeoutError and ssl.SSLError are all OSError.
    return isinstance(e, (OSError, http.client.HTTPException))


def shared_deadline() -> float:
    """time.time() after which no retry starts. Read once per process from
    CARMALL_RETRY_DEADLINE; without it the budget starts at this process's first request."""
    if _deadline[0] is None:
        env = os.environ.get("CARMALL_RETRY_DEADLINE")
        try:
            _deadline[0] = float(env) if env else time.time() + RETRY_BUDGET
        except ValueError:
            _deadline[0] = time.time() + RETRY_BUDGET
    return _deadline[0]


def get(url: str, budget: float | None = None) -> str:
    """GET with pacing and exponential backoff on connection-level failures. Every URL gets
    one attempt; retries only happen while the shared budget lasts (or `budget` seconds of
    its own, for hosts other than CarMall), and Unreachable is raised once it is spent.
    A 404 is final (NotFound) — retrying it only makes a renamed product handle take
    minutes to report (seen on the wiper finder). Any other HTTP error is a FetchError."""
    deadline = time.time() + budget if budget is not None else shared_deadline()
    target = FETCH_BASE + url[len(SITE):] if FETCH_BASE and url.startswith(SITE) else url
    wait, attempt, timeout = BACKOFF_FIRST, 0, REQUEST_TIMEOUT
    while True:
        attempt += 1
        pause = PACE - (time.time() - _last[0])
        if pause > 0:
            time.sleep(pause)
        _last[0] = time.time()
        try:
            req = urllib.request.Request(target, headers={"User-Agent": UA, "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read().decode("utf-8", "replace")
        except Exception as e:
            if isinstance(e, urllib.error.HTTPError):
                e.close()
            if isinstance(e, urllib.error.HTTPError) and e.code == 404:
                raise NotFound(f"404 {url}") from e
            if not transient(e):
                raise FetchError(f"{url}: {e}") from e
            if deadline - time.time() - wait < MIN_ATTEMPT:
                raise Unreachable(f"{url}: {e} (attempt {attempt}, retry budget spent)") from e
            print(f"  retry {attempt} for {url} in {wait:.0f}s: {e}", flush=True)
            time.sleep(wait)
            left = deadline - time.time()
            if left < MIN_ATTEMPT:
                raise Unreachable(f"{url}: {e} (attempt {attempt}, retry budget spent)") from e
            timeout = min(REQUEST_TIMEOUT, left)
            wait = min(wait * 2, BACKOFF_CAP)


def category_products(brand_handle: str, fetch=get) -> list[dict]:
    """All product summaries in a brand category, following ?page until an empty page."""
    seen: dict[int, dict] = {}
    for page in range(1, MAX_PAGES + 1):
        url = f"{SITE}/categories/brandlist/{urllib.parse.quote(brand_handle)}.json?page={page}"
        items = json.loads(fetch(url))
        new = [x for x in items if x["id"] not in seen]
        if not new:
            break
        for x in new:
            seen[x["id"]] = x
    else:
        raise FetchError(f"category {brand_handle}: still returning new items after {MAX_PAGES} pages")
    return list(seen.values())


def product_detail(summary: dict, fetch=get) -> dict:
    path = summary.get("url") or ("/products/" + summary["full_handle"])
    return json.loads(fetch(SITE + urllib.parse.quote(path, safe="/-_%.") + ".json"))


def offer(detail: dict, variant: dict | None = None) -> dict:
    """Price/stock/link fields shown on a buy card. One variant per product for most
    brands; tyres pass the variant for the size being sold."""
    v = variant or (detail.get("variants") or [{}])[0]
    url = SITE + (detail.get("url") or ("/products/" + detail.get("handle", "")))
    if variant and variant.get("id"):
        url += "?variant=" + str(variant["id"])
    return {
        "product_id": detail.get("id"),
        "title": clean_title(detail.get("title") or ""),
        "url": url,
        "sku": (v.get("sku") or "").strip(),
        "price": v.get("price") if v.get("price") is not None else detail.get("price"),
        "qty": v.get("inventory_quantity"),
        "available": bool(v.get("available", detail.get("available"))),
    }


def clean_title(title: str) -> str:
    return re.sub(r"\s+", " ", title).strip()
