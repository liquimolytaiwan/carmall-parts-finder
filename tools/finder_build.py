"""The build engine every finder in this repo shares.

A finder supplies a `Spec`: which CarMall brand category to read, and how to turn one
product's description into vehicle rows. This module does the rest the same way for all
of them — fetching, the publish/refuse rules, carrying a broken product's previous rows,
assembling data.json — so the rules a finder publishes under can't drift between finders.

Exit codes (the scheduled workflow reads these):
    0  published, nothing to look at
    1  refused to publish: a fetch failed, or the result shrank too much to trust.
       The previous data.json is left untouched.
    4  CarMall could not be reached (connection reset/timeout/5xx after the shared retry
       budget, see carmall.get): the previous data.json is kept byte-for-byte and a
       ::warning:: is printed. Not a failure by itself — the workflow's last step goes red
       only once the kept data is older than freshness.STALE_MAX_HOURS. With no previous
       data.json to keep, this is a 1 instead.
    3  published, but some products/rows had problems (listed in the log). A product whose
       table can't be read keeps its vehicles from the previous build ("CARRIED"); only a
       brand-new product with no previous data is left out. The workflow commits the data
       (everyone's price/stock still updates) and then goes red so the email reaches a human.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import sys
from dataclasses import dataclass, field
from typing import Callable

import brand_names
import carmall
import freshness

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Refuse to publish when this many products lose their table at once: that is the shape
# of a template change, not of one product being mid-edit.
MAX_SKIPPED_PRODUCTS = 3
# ...or when the number of vehicle rows drops below this share of the last good build.
MIN_ROWS_KEPT = 0.8

# Offer fields that are always re-read from the live product; everything else a parser
# adds (position, oe, …) is carried over from the previous build when the table breaks.
FRESH_FIELDS = {"product_id", "title", "url", "sku", "price", "qty", "available"}


@dataclass
class Parsed:
    # (brand, model, years, notes): notes are short strings shown with that fit.
    rows: list[tuple[str, str, str, tuple[str, ...]]] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)   # data was dropped
    notices: list[str] = field(default_factory=list)    # worth a human look, nothing dropped
    fields: dict = field(default_factory=dict)          # extra product fields (position, oe…)


@dataclass
class Spec:
    brand_handle: str
    out: str                         # path relative to the repo root
    source: str
    parse: Callable[[dict, str], Parsed]
    position_order: list[str] = field(default_factory=list)


def year_sort_key(years: str) -> tuple:
    m = re.match(r"(\d{4})?-?(\d{4})?", years or "")
    a = int(m.group(1)) if m and m.group(1) else 0
    b = int(m.group(2)) if m and m.group(2) else 9999
    return (a, b, years or "")


def refuse_if_problems(report: list[str], e: carmall.Unreachable) -> None:
    """Called when CarMall drops mid-build. If a product page already answered wrongly
    (a PROBLEM line), that needs a human: refuse (exit 1, report kept) instead of letting
    the dropped connection turn it into a quiet "kept the old data". Else re-raise."""
    if any(line.startswith("PROBLEM") for line in report):
        report.append(f"REFUSE  連線中斷前已有商品頁出錯（見上面 PROBLEM）；保留上一版資料：{e}")
        raise BuildRefused(report) from e
    raise e


class BuildRefused(Exception):
    def __init__(self, report: list[str]):
        super().__init__("refused")
        self.report = report


def build(spec: Spec, fetch=carmall.get, previous: dict | None = None):
    """-> (data or None, exit code, report lines). Raises carmall.FetchError on fetch failure."""
    report: list[str] = []
    summaries = carmall.category_products(spec.brand_handle, fetch=fetch)
    products, skipped, carried = [], [], []
    fits: dict[tuple[str, str], dict[str, dict[str, list]]] = {}
    rows_total = 0
    # A product whose table can't be read keeps its vehicles from the last good build, so
    # a half-finished edit on one product page doesn't make its bikes vanish while every
    # other product's price/stock still updates. Keyed by product id: the SKU itself may
    # be what broke.
    prev = previous or {}
    prev_products = {p.get("product_id"): p for p in prev.get("products", [])}
    prev_rows: dict[str, list[tuple[str, str, str, tuple[str, ...]]]] = {}
    for b in prev.get("brands", []):
        for m in b["models"]:
            for f in m["fits"]:
                for y in f["years"]:
                    prev_rows.setdefault(f["sku"], []).append(
                        (b["name"], m["name"], y, tuple(f.get("notes", []))))

    for s in sorted(summaries, key=lambda x: x["id"]):
        try:
            detail = carmall.product_detail(s, fetch=fetch)
        except carmall.Unreachable as e:
            refuse_if_problems(report, e)
        title = carmall.clean_title(detail.get("title") or "")
        parsed = spec.parse(detail, title)
        problems, notices, rows = list(parsed.problems), list(parsed.notices), list(parsed.rows)
        if re.search(r"copy", title, re.I):
            notices.append("商品標題含「copy」，可能是複製商品時沒改到")
        offer = carmall.offer(detail)
        if not offer["sku"]:
            problems.append("商品沒有料號（SKU）")
            rows = []
        for n in notices:
            report.append(f"NOTICE  {title}: {n}")
        for p in problems:
            report.append(f"PROBLEM {title}: {p}")
        old = prev_products.get(detail.get("id"))
        # Any row-level problem means this table is mid-edit or broken: keep the whole
        # previous table rather than publishing the rows that happened to parse.
        if problems and old and prev_rows.get(old["sku"]):
            rows = prev_rows[old["sku"]]
            offer["sku"] = offer["sku"] or old["sku"]
            offer.update({k: v for k, v in old.items() if k not in FRESH_FIELDS})
            carried.append(title)
            report.append(f"CARRIED {title}: 沿用上一版的 {len(rows)} 列車款（價格庫存照常更新），請修正商品頁表格")
        elif not rows:
            skipped.append(title)
            continue
        else:
            offer.update(parsed.fields)
        products.append(offer)
        for brand, model, years, notes in rows:
            rows_total += 1
            slot = fits.setdefault((brand, model), {}).setdefault(offer["sku"], {"years": [], "notes": []})
            if years not in slot["years"]:
                slot["years"].append(years)
            for n in notes:
                if n not in slot["notes"]:
                    slot["notes"].append(n)

    prev_total = prev.get("stats", {}).get("rows") or 0
    broken = len(skipped) + len(carried)
    if broken > MAX_SKIPPED_PRODUCTS:
        report.append(f"REFUSE  {broken} 個商品讀不到適應表（上限 {MAX_SKIPPED_PRODUCTS}），像是版型整批變了；保留上一版資料")
        return None, 1, report
    if prev_total and rows_total < prev_total * MIN_ROWS_KEPT:
        report.append(f"REFUSE  車款列數從 {prev_total} 掉到 {rows_total}（低於 {int(MIN_ROWS_KEPT*100)}%）；保留上一版資料")
        return None, 1, report

    order = {p["sku"]: (spec.position_order.index(p.get("position"))
                        if p.get("position") in spec.position_order else 99) for p in products}

    def fit_out(sku: str, slot: dict) -> dict:
        f = {"sku": sku, "years": sorted(slot["years"], key=year_sort_key)}
        if slot["notes"]:
            f["notes"] = slot["notes"]
        return f

    brands: dict[str, dict[str, list]] = {}
    for (brand, model), by_sku in fits.items():
        brands.setdefault(brand, {})[model] = sorted(
            (fit_out(sku, slot) for sku, slot in by_sku.items()),
            key=lambda f: (order.get(f["sku"], 99), year_sort_key(f["years"][0]), f["sku"]))
    data = {
        "generated": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source": spec.source,
        "category_url": f"{carmall.SITE}/categories/brandlist/{spec.brand_handle}",
        "stats": {"products": len(products), "rows": rows_total, "skipped": len(skipped),
                  "carried": len(carried)},
        "products": sorted(products, key=lambda p: p["sku"]),
        "brands": [
            {"name": b, "models": [
                {"name": m, "fits": fl}
                for m, fl in sorted(ms.items(), key=lambda kv: kv[0].casefold())
            ]}
            for b, ms in sorted(brands.items(), key=lambda kv: kv[0].casefold())
        ],
    }
    report.append(f"OK      {len(summaries)} 個商品 → 收錄 {len(products)} 個（沿用舊表 {len(carried)} 個）、跳過 {len(skipped)} 個；"
                  f"{rows_total} 列車款、{sum(len(ms) for ms in brands.values())} 個車款、{len(brands)} 個廠牌")
    return data, (3 if skipped or carried or any(l.startswith("PROBLEM") for l in report) else 0), report


UNREACHABLE = 4


def gh_summary(text: str) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(text + "\n")


def keep_previous(out_rel: str, previous: dict | None, reason: str) -> int:
    """CarMall unreachable: leave data.json untouched and say so loudly."""
    if previous is None:
        print(f"REFUSE  連不上 CarMall，也沒有上一版 {out_rel} 可沿用：{reason}", file=sys.stderr)
        return 1
    finder = out_rel.split("/")[0]
    label = freshness.LABELS.get(finder, finder)
    a = freshness.age(previous)
    age_txt = f"{a['hours']:.0f} 小時前" if a["hours"] is not None else "時間不明"
    print(f"STALE   CarMall unreachable: {reason}")
    print(f"::warning title={label}價格庫存這次沒更新::連不上 CarMall，{label}查詢器沿用上一次的資料"
          f"（{a['when']}，{age_txt}）。")
    gh_summary(f"### ⚠️ {label}價格庫存這次沒更新\n連不上 CarMall，沿用 {a['when']} 的資料（{age_txt}）。\n\n"
               f"原因：`{reason}`")
    return UNREACHABLE


def run(out_rel: str, build_fn: Callable[[dict | None], tuple]) -> int:
    """Build one finder and publish its data.json under the exit-code rules above.
    build_fn(previous) -> (data or None, exit code, report lines)."""
    out = os.path.join(ROOT, out_rel)
    previous = None
    if os.path.exists(out):
        with open(out, encoding="utf-8") as f:
            previous = json.load(f)
    try:
        data, code, report = build_fn(previous)
    except BuildRefused as e:
        data, code, report = None, 1, e.report
    except carmall.Unreachable as e:
        if os.environ.get("CARMALL_NO_FALLBACK") == "1":
            # One attempt of several (build_all.py --no-fallback): another runner tries
            # next, so no warning yet — keep_previous warns once every attempt has failed.
            print(f"UNREACH {out_rel}: {e}")
            return UNREACHABLE
        return keep_previous(out_rel, previous, str(e))
    except carmall.FetchError as e:
        print(f"REFUSE  抓取失敗，保留上一版資料：{e}", file=sys.stderr)
        return 1
    if data is not None:
        # Display names only; never changes what gets published or the exit code.
        report += brand_names.apply(data, previous)
    for line in report:
        print(line)
    if data is not None:
        os.makedirs(os.path.dirname(out), exist_ok=True)
        tmp = out + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
        os.replace(tmp, out)
        print(f"wrote {out_rel}")
    return code


def main(spec: Spec) -> int:
    return run(spec.out, lambda previous: build(spec, previous=previous))
