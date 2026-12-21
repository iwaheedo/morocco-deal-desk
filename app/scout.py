#!/usr/bin/env python3
"""The scout: finds flats that fit the search in scout.json, puts each new one through the deal desk's own
analysis, and keeps a ranked shortlist.

    python3 app/scout.py                look for flats, analyse the new ones, update the shortlist, publish it
    python3 app/scout.py --no-sync      the same, without publishing to the website
    python3 app/scout.py --dry-run      only show what the search pages hold and what would be analysed
    python3 app/scout.py --reanalyse    also re-run every flat still on sale (after changing profile.json)
    python3 app/scout.py areas          rank the city's neighbourhoods from the Airbnb atlas (scout/areas.md)
    python3 app/scout.py rank           rebuild the shortlist from what is on file (reads no page)

What it reads: the FIRST page only of each Mubawab search page listed under "sources" in scout.json, one advert
page per new flat, and one advert page per tracked flat that has dropped off those pages (to see whether it is
gone or repriced). Mubawab's robots.txt disallows page 2 onwards and its price / sort filters (any address with
":"), so none of those are requested; the filtering happens here. One request at a time, a pause between each.

What it writes, all under the data folder:
    scout/seen.json                  every flat ever tracked: first seen, last seen, price history, latest analysis
    scout/shortlist.json             the ranked table the deal desk page shows
    scout/runs/<date>_<time>.json    what one run read, kept, skipped and analysed
    scout/digests/<date>_<time>.md   the same run as a page to read
    runs/, results/, properties/     each flat's full analysis, exactly as a pasted link produces
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import statistics
import sys
import time
import urllib.error
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pipeline  # noqa: E402
from pipeline import _norm, mubawab, str_comps  # noqa: E402

SITE = "https://morocco-deal-desk.vercel.app/"
PAUSE = 1.5                     # seconds between two requests to Mubawab
PUBLISH = ["scout.json", "scout", "runs", "results", "properties", "engine", "data"]     # what a scout run commits
DEFAULTS = {"city": "Rabat", "bedrooms": 2, "max_price_home": 120000, "show_over_cap_pct": 0.15, "min_price_mad": 250000,
            "skip_new_build": True, "areas": [], "recheck_after_days": 2, "max_rechecks_per_run": 30, "max_new_per_run": 40, "new_for_days": 3,
            "sources": {"city_page": True, "neighbourhood_pages": True, "price_pages_mad": [], "size_pages_m2": []}}
LIMITS = [
    "Mubawab only. Avito, Yakeey, Sarouty and Facebook turn away automated readers, so flats advertised only there are never seen: paste those links into the box above.",
    "First pages only. Each search page shows about 33 adverts and the site does not allow page 2 to be read automatically, so an older advert deep in a busy list can be missed. Mubawab's price and size pages (each short enough to fit on one page) fill most of that gap for flats up to about 1,650,000 MAD.",
    "Adverts rarely give the title status, the exact address, the service charge or the building's rule on short lets. Every flat here is a first pass until the agent answers those.",
    "The Airbnb figures are for the neighbourhood's centre, not the building, and are the atlas's estimates from review counts.",
    "Adverts whose title says new-build or off-plan are skipped, and so are adverts with no price or no bedroom count.",
]


# ---------------------------------------------------------------- settings
def load_settings():
    s = dict(DEFAULTS)
    s.update({k: v for k, v in pipeline.scout_settings().items() if not k.startswith("_")})
    s["sources"] = dict(DEFAULTS["sources"], **(s.get("sources") or {}))
    return s


def tracked(s):
    return [a for a in s["areas"] if a.get("track")]


slug = pipeline.mubawab_slug


def search_pages(s):
    city = slug(s["city"])
    root = "https://www.mubawab.ma/fr"
    src, out = s["sources"], []
    if src.get("city_page"):
        out.append({"kind": "city", "label": "%s, all flats for sale" % s["city"], "url": "%s/st/%s/appartements-a-vendre" % (root, city)})
    if src.get("neighbourhood_pages"):
        for a in tracked(s):
            out.append({"kind": "area", "label": "%s" % a["name"], "url": "%s/sd/%s/%s/appartements-a-vendre" % (root, city, a.get("mubawab_slug") or slug(a["name"]))})
    for mad in src.get("price_pages_mad") or []:
        # Mubawab names these pages by the price in euros at a fixed 11 dirhams: 1,500,000 MAD -> "136363"
        out.append({"kind": "price", "label": "flats around %s MAD" % format(int(mad), ","), "url": "%s/is/appartement-vente_%s_%d" % (root, city, int(mad / 11))})
    for m2 in src.get("size_pages_m2") or []:
        out.append({"kind": "size", "label": "flats around %d m²" % m2, "url": "%s/is/appartement-vente_%s_%d-m²" % (root, city, int(m2))})
    return out


def area_of(card, s):
    """Which neighbourhood a search card is in: the site's own label, else a neighbourhood named in the title.
    Returns (name or None, how)."""
    parts = [p.strip() for p in (card.get("location") or "").split(",") if p.strip()]
    names = {}
    for a in s["areas"]:
        for n in [a["name"]] + list(a.get("also_called") or []):
            names[_norm(n)] = a["name"]
    if len(parts) >= 2 and _norm(parts[-1]) == _norm(s["city"]):
        return names.get(_norm(parts[0]), parts[0]), "site"
    if len(parts) >= 2:
        return None, "other city"
    title = " %s " % _norm(card.get("title"))
    for alias in sorted(names, key=len, reverse=True):            # longest first: "guich oudaya" before "oudaya"
        if (" %s " % alias) in title:
            return names[alias], "title"
    return None, "not stated"


# ---------------------------------------------------------------- polite, remembered requests
class Fetcher:
    """Every Mubawab page is requested at most once per run, with a pause before the next one. The deal analysis
    asks for the same neighbourhood pages for every flat in it; here the second flat gets the first one's copy."""

    def __init__(self):
        self.memo, self.requests, self._last = {}, 0, 0.0
        self._fetch, self._get, self._get_memo = mubawab.fetch, pipeline._get, {}

    def fetch(self, url):
        key = urllib.parse.unquote(url)
        if key in self.memo:
            return self.memo[key]
        wait = PAUSE - (time.time() - self._last)
        if wait > 0:
            time.sleep(wait)
        try:
            out = self._fetch(url)
        finally:
            self._last, self.requests = time.time(), self.requests + 1
        self.memo[key] = out
        return out

    def get(self, url, *a, **kw):
        if url not in self._get_memo:
            self._get_memo[url] = self._get(url, *a, **kw)
        return self._get_memo[url]

    def __enter__(self):
        mubawab.fetch, pipeline._get = self.fetch, self.get
        return self

    def __exit__(self, *exc):
        mubawab.fetch, pipeline._get = self._fetch, self._get


def listing_url(kind, lid):
    return "https://www.mubawab.ma/fr/%s/%s/x" % (kind, lid)


# ---------------------------------------------------------------- reading the search pages
def read_pages(s, fx, say):
    cards, log = {}, []
    for p in search_pages(s):
        entry = dict(p, cards=0, on_site=None, error=None)
        try:
            page, _final = mubawab.fetch(p["url"])
            found, total = mubawab.parse_search_page(page, fx)
        except urllib.error.HTTPError as e:
            entry["error"] = "HTTP %s" % e.code
            found, total = [], None
        except Exception as e:
            entry["error"] = str(e)[:120]
            found, total = [], None
        entry["cards"], entry["on_site"] = len(found), total
        # a page that holds more adverts than it shows has been cut at the first page: say so in the run file
        entry["cut"] = bool(total and total > len(found))
        log.append(entry)
        say("%-34s %2d adverts%s" % (p["label"], len(found), (" (first page of %d)" % total) if entry["cut"] else (" — " + entry["error"]) if entry["error"] else ""))
        for c in found:
            if not c.get("id"):
                continue
            c0 = cards.setdefault(c["id"], dict(c, found_on=[]))
            c0["found_on"].append(p["label"])
    return cards, log


def screen(card, s, cap, cap_over):
    """Keep or drop a search card. Returns (keep, reason, area)."""
    kind = re.search(r"/fr/(pa|a|p)/\d+", card.get("url") or "")
    area, how = area_of(card, s)
    if not kind or kind.group(1) == "p" or card.get("new_development"):
        return False, "developer project page", area
    if card.get("bedrooms") != s["bedrooms"]:
        return False, "not %d bedrooms" % s["bedrooms"], area
    if how == "other city":
        return False, "another city", area
    if area is None:
        return False, "neighbourhood not stated", area
    if area not in [a["name"] for a in tracked(s)]:
        return False, "outside your areas", area
    if s.get("skip_new_build") and card.get("mentions_new_build"):
        return False, "new-build or off-plan advert", area
    if not card.get("price_mad"):
        return False, "no price", area
    if card.get("price_per") or card["price_mad"] < s["min_price_mad"]:
        return False, "a rent, or a price too low to be real", area
    if card["price_mad"] > cap_over:
        return False, "over your price cap", area
    return True, "", area


# ---------------------------------------------------------------- one flat's row in the shortlist
NEEDS_WORK = re.compile(r"r[ée]nover|travaux|rafra[iî]chir", re.I)


def row_from_run(run, A, at_asking=None):
    """The figures the shortlist shows, all taken from the stored analysis (the pipeline's own numbers).
    The analysis prices a flat at what the area's evidence supports when that is below the asking price; the shortlist
    also wants the same sums at the full asking price, so they are run again at that price by the pipeline's own function."""
    rec0 = run.get("record") or {}
    if at_asking is None:                 # worked out once, when the flat is analysed, on the same assumptions as the analysis
        try:
            xa = pipeline._extras(dict(rec0, model_price_mad=rec0.get("asking_price_mad")), A) if rec0.get("asking_price_mad") else {}
        except Exception:
            xa = {}
        at_asking = {"topup_mad": {k: (xa.get("topup") or {}).get(k) for k in ("base", "bear")}, "nearby_ok": xa.get("nearby_ok"), "nearby_ok_stretch": xa.get("nearby_ok_stretch")} if xa else {}
    m, rec, x, ev, fx = run.get("metrics") or {}, run.get("record") or {}, run.get("extras") or {}, run.get("evidence") or {}, run.get("fx_home") or 1.0
    top, S, agz, sale = x.get("topup") or {}, ev.get("str") or {}, ev.get("agenz") or {}, ev.get("sale") or {}
    h = lambda v: None if v is None else v / fx
    budget, ceiling = x.get("budget_mad") or 0.0, x.get("stretch_mad") or x.get("budget_mad") or 0.0
    return {
        "run_id": run["run_id"], "analysed_at": run["at"], "title": rec.get("title"), "advert_title": rec.get("advert_title"),
        "area": rec.get("neighbourhood"), "city": rec.get("city"), "surface_m2": m.get("surface"), "bedrooms": rec.get("bedrooms"), "furnished": bool(rec.get("furnished")),
        "asking_mad": m.get("asking"), "price_mad": m.get("price"), "ask_m2": m.get("ask_m2"),
        "ref_m2": agz.get("mad_per_m2"), "ref_area": agz.get("area"),
        "comp_m2": m.get("comp_median_m2") or (sale.get("stats_mad_per_m2") or {}).get("median"), "comp_n": sale.get("count") or m.get("comp_count") or 0,
        "comp_next_door": sale.get("next_door") or [],
        "area_m2": m.get("area_mid"), "asking_over_fair": m.get("asking_over_fair"), "price_checked": bool(m.get("fair_mid")),
        "price_typo": any(f.get("code") == "price_typo" for f in rec.get("flags") or []),
        "verdict": rec.get("verdict"), "verdict_label": rec.get("verdict_label"), "verdict_reason": (rec.get("verdict_reason") or "").replace("Automatic first pass. ", ""),
        "off_plan": bool(rec.get("off_plan")),
        "topup_mad": {k: top.get(k) for k in ("base", "bear", "bull")}, "topup_asking_mad": x.get("topup_at_asking"),
        "at_asking": at_asking or None,
        "floor": rec.get("floor"), "lift": rec.get("lift"), "condition": rec.get("condition"), "needs_work": bool(NEEDS_WORK.search(str(rec.get("condition") or ""))),
        "discount_assumed": (1 - m["price"] / m["asking"]) if m.get("price") and m.get("asking") else 0.0,
        "guide_mad": budget, "ceiling_mad": ceiling,
        "nearby_ok": x.get("nearby_ok"), "nearby_ok_stretch": x.get("nearby_ok_stretch"), "nearby_n": x.get("nearby_n") or 0,
        "str_method": S.get("method"), "str_where": S.get("where"), "str_whole_city": bool(S.get("whole_city")),
        "revenue_month_mad": (S.get("revenue_month_mad") or {}).get("median"), "nightly_mad": (m.get("adr") or {}).get("base"),
        "plan_b_topup_mad": (x.get("plan_b") or {}).get("topup"), "after_payoff_month_mad": x.get("income_after_payoff_month"),
        "cash_needed_mad": m.get("cash_needed_m"), "fx_home": fx, "home_currency": run.get("home_currency"),
        "checked": bool((run.get("check") or {}).get("verified")),
    }


GROUPS = [("fits", "Fits your test"), ("check", "Passes the monthly test, but check first"), ("over", "Over the most you allow each month"),
          ("offplan", "Off-plan or still being built"), ("gone", "No longer advertised"), ("unread", "Could not be analysed")]


def group_of(e):
    r = e.get("row")
    if e.get("gone_on"):
        return "gone"
    if not r:
        return "unread"
    if r["off_plan"] or r.get("verdict_label") == "OFF-PLAN":
        return "offplan"
    base = (r["topup_mad"] or {}).get("base")
    if base is None:
        return "unread"
    if base > r["ceiling_mad"] + 0.5:
        return "over"
    proven = r["str_method"] == "nearby_listings" and not r["str_whole_city"] and r["nearby_n"] >= 8
    if not proven or not r["price_checked"] or r["price_typo"]:
        return "check"
    return "fits"


def why_check(r):
    out = []
    if r["price_typo"]:
        out.append("the price or the size in the advert looks like a typing error")
    if not r["price_checked"]:
        out.append("no evidence of what flats sell for there")
    if r["str_method"] != "nearby_listings":
        out.append("no Airbnbs near it in your atlas")
    elif r["str_whole_city"] or r["nearby_n"] < 8:
        out.append("too few Airbnbs this size near it, so the income is judged on the whole city")
    return out


TIERS = ["inside your guide at the asking price", "inside your guide only if the price comes down", "over your guide, inside your margin"]


def asked(r):
    """The flat's figures at the full asking price (falling back to the analysis's own if they could not be re-run)."""
    a = r.get("at_asking") or {}
    t = a.get("topup_mad") or {}
    if t.get("base") is None:
        return {"topup_mad": r["topup_mad"], "nearby_ok": r.get("nearby_ok"), "nearby_ok_stretch": r.get("nearby_ok_stretch")}
    return a


def tier_of(r):
    """0: a typical year is inside the guide at the full asking price, and the asking price is inside the cap.
    1: inside the guide only at the lower price the area's evidence supports (or the flat asks more than the cap).
    2: over the guide but inside the margin."""
    guide = r["guide_mad"] + 0.5
    if r["topup_mad"]["base"] > guide:
        return 2
    return 1 if (asked(r)["topup_mad"]["base"] > guide or r.get("over_cap")) else 0


def sort_key(r):
    """Best fit first: the tier above; then how sure the income is at the asking price (the share of nearby Airbnbs
    that take enough to keep you inside the most you allow, then what a weak year costs); then a typical year's cost."""
    a = asked(r)
    ok = a["nearby_ok_stretch"] if a.get("nearby_ok_stretch") is not None else (a.get("nearby_ok") or 0)
    share = ok / r["nearby_n"] if r.get("nearby_n") else 0.0
    return (tier_of(r), -round(share, 2), round(a["topup_mad"]["bear"] or 0), round(a["topup_mad"]["base"] or 0))


# ---------------------------------------------------------------- the run
def run_scout(args, say=print):
    s = load_settings()
    c = pipeline.context()
    A, home = c["A"], c["home"]
    fx = A["fx_home"]
    cap = float(s["max_price_home"]) * fx
    cap_over = cap * (1 + float(s.get("show_over_cap_pct") or 0))
    now = dt.datetime.now()
    today, stamp = now.date().isoformat(), now.strftime("%Y-%m-%d_%H%M")
    folder = pipeline.DATA / "scout"
    store = pipeline._json_file(folder / "seen.json", {"version": 1, "listings": {}})
    L = store["listings"]
    sym = pipeline._sym(home)
    both = lambda v, unit="": "—" if v is None else "%s MAD%s (%s%s)" % (format(round(v), ","), unit, sym, format(round(v / fx), ","))
    say("Scout: %d-bed flats in %s, asking up to %s; up to %s listed as only-if-negotiated" % (s["bedrooms"], ", ".join(a["name"] for a in tracked(s)), both(cap), both(cap_over)))

    report = {"run": stamp, "at": now.isoformat(timespec="seconds"), "search": {"city": s["city"], "bedrooms": s["bedrooms"], "areas": [a["name"] for a in tracked(s)],
              "cap_home": s["max_price_home"], "cap_mad": cap, "cap_over_mad": cap_over, "fx_home": fx, "home_currency": home},
              "pages": [], "skipped": {}, "new": [], "price_changes": [], "gone": [], "back": [], "analysed": [], "failed": [], "left_for_next_run": []}
    days_since = lambda d: (now.date() - dt.date.fromisoformat(d)).days if d else 10 ** 6

    with Fetcher() as net:
        cards, report["pages"] = read_pages(s, {"EUR": A["fx_eur"], "USD": A.get("fx_usd"), "GBP": A.get("fx_gbp")}, say)
        if not cards:
            raise pipeline.Refusal("No search page could be read (%s). Nothing was changed." % "; ".join("%s: %s" % (p["label"], p["error"]) for p in report["pages"] if p["error"])[:300])

        # -- which cards are candidates
        kept, examples = {}, {}
        for lid, card in cards.items():
            ok, reason, area = screen(card, s, cap, cap_over)
            card["area"] = area
            if ok:
                kept[lid] = card
            else:
                report["skipped"][reason] = report["skipped"].get(reason, 0) + 1
                examples.setdefault(reason, []).append(lid)
        report["adverts_read"] = len(cards)
        say("%d adverts read on %d pages; %d are %d-bed flats in your areas within the price range" % (len(cards), len(report["pages"]), len(kept), s["bedrooms"]))

        def note_price(e, price):
            """Record a new price; True if it changed."""
            if price and abs(price - (e.get("price_mad") or 0)) > 0.5:
                if e.get("price_mad"):
                    e["price_was"], e["price_changed_on"] = e["price_mad"], today
                    report["price_changes"].append({"id": e["id"], "from": e["price_mad"], "to": price})
                e["price_mad"] = price
                e.setdefault("price_history", []).append({"date": today, "price_mad": price})
                return True
            return False

        # -- flats seen today
        for lid, card in cards.items():
            e = L.get(lid)
            if e is None and lid in kept:
                kind = re.search(r"/fr/(pa|a)/", card["url"]).group(1)
                e = L[lid] = {"id": lid, "kind": kind, "url": listing_url(kind, lid), "advert_url": card["url"], "advert_title": card.get("title"), "area": card["area"],
                              "surface_m2": card.get("surface_m2"), "bedrooms": card.get("bedrooms"), "first_seen": today, "price_history": [], "pending": "new"}
                note_price(e, card["price_mad"])
                report["new"].append(lid)
            if e is None or e.get("excluded"):
                continue
            e["last_seen"] = e["last_checked"] = today
            e["found_on"] = card["found_on"]
            if e.get("gone_on"):
                e.pop("gone_on")
                report["back"].append(lid)
            if lid not in report["new"] and card.get("price_mad") and note_price(e, card["price_mad"]):
                e["pending"] = "price changed"

        # -- tracked flats that were not on today's pages: open the advert itself now and then
        due = sorted((e for e in L.values() if not e.get("gone_on") and not e.get("excluded") and e.get("last_seen") != today
                      and days_since(e.get("last_checked")) >= int(s["recheck_after_days"])), key=lambda e: e.get("last_checked") or "")
        for e in ([] if args.dry_run else due[:int(s["max_rechecks_per_run"])]):
            try:
                _page, final = mubawab.fetch(e["url"])
                alive = bool(re.search(r"/fr/(?:pa|a)/%s/" % re.escape(e["id"]), final))
            except urllib.error.HTTPError as err:
                if err.code not in (404, 410):
                    continue                               # the site is having a moment: try again next run
                alive = False
            except Exception:
                continue
            e["last_checked"] = today
            if not alive:
                e["gone_on"] = today
                e.pop("pending", None)
                report["gone"].append(e["id"])
                say("gone: %s (%s)" % (e["id"], e.get("advert_title")))
            else:
                li = mubawab.get_listing(e["url"])
                if note_price(e, li.get("price_mad")):
                    e["pending"] = "price changed"

        # -- analyse what is new or changed
        todo = [e for e in L.values() if not e.get("gone_on") and not e.get("excluded") and (e.get("pending") or args.reanalyse or not e.get("run_id"))
                and (e.get("failed") or {}).get("tries", 0) < 3]
        todo.sort(key=lambda e: (e.get("pending") != "new", e["id"]))
        if args.only:
            todo = [e for e in todo if e["id"] in args.only]
        limit = args.limit if args.limit is not None else int(s["max_new_per_run"])
        report["left_for_next_run"] = [e["id"] for e in todo[limit:]]
        todo = todo[:limit]
        if args.dry_run:
            say("\nWould analyse %d flats:" % len(todo))
            for e in todo:
                say("  %s  %-22s %3s m²  %s  %s" % (e["id"], e.get("area"), ("%d" % e["surface_m2"]) if e.get("surface_m2") else "?", both(e.get("price_mad")), (e.get("advert_title") or "")[:50]))
            say("\nSkipped: " + "; ".join("%d %s" % (n, r) for r, n in sorted(report["skipped"].items(), key=lambda kv: -kv[1])))
            return report
        run_ids = []
        for i, e in enumerate(todo, 1):
            say("[%d/%d] %s  %s, %s" % (i, len(todo), e["id"], e.get("area"), both(e.get("price_mad"))))
            try:
                li = mubawab.get_listing(e["url"])
                if li.get("id") != e["id"]:
                    e["gone_on"] = today
                    e.pop("pending", None)
                    report["gone"].append(e["id"])
                    continue
                kind_txt = str((li.get("main_features") or {}).get("Type de bien") or "appartement").lower()
                why = ("the advert page says %s bedrooms" % li.get("bedrooms")) if li.get("bedrooms") is not None and li["bedrooms"] != s["bedrooms"] else \
                      ("the advert page says it is a %s" % kind_txt) if not re.search(r"appartement|duplex|studio", kind_txt) else \
                      "the price is a rent" if li.get("price_per") else None
                if why:
                    e["excluded"] = why
                    e.pop("pending", None)
                    report["skipped"][why] = report["skipped"].get(why, 0) + 1
                    continue
                run = pipeline.analyse_url(e["url"], say=lambda m: None, build=False, found_by="scout")
            except pipeline.Refusal as err:
                e["failed"] = {"on": today, "why": str(err), "tries": (e.get("failed") or {}).get("tries", 0) + 1}
                report["failed"].append({"id": e["id"], "why": str(err)})
                say("   not analysed: %s" % err)
                continue
            except Exception as err:      # one bad advert must not stop the rest
                e["failed"] = {"on": today, "why": "the analysis stopped (%s)" % type(err).__name__, "tries": (e.get("failed") or {}).get("tries", 0) + 1}
                report["failed"].append({"id": e["id"], "why": repr(err)[:200]})
                say("   not analysed: %r" % err)
                continue
            e.pop("failed", None)
            e.pop("pending", None)
            e["run_id"], e["analysed_on"] = run["run_id"], today
            e.setdefault("run_ids", []).append(run["run_id"])
            note_price(e, run["record"].get("asking_price_mad"))
            run_ids.append(run["run_id"])
            report["analysed"].append({"id": e["id"], "run_id": run["run_id"]})
            say("   %s — typical year %s%d a month" % (run["record"].get("verdict_label"), sym, round(((run["extras"].get("topup") or {}).get("base") or 0) / fx)))
        report["requests_to_mubawab"] = net.requests

    # -- one spreadsheet build for the lot, with its independent re-check
    check = None
    if run_ids:
        try:
            check = pipeline.stamp_from_build(run_ids, say=say)
        except pipeline.Refusal as err:
            check = {"verified": False, "note": str(err)}
        say("Sums %s" % (("re-checked: %s spreadsheet cells recalculated and matched; model and sheet %s" % (check.get("cells_checked"), check.get("model_vs_sheet")))
                         if check.get("verified") else "NOT independently re-checked: %s" % (check.get("note") or check.get("mismatches"))))
    report["check"] = check

    # -- rows, ranks, files
    refresh_rows(L, A, run_ids)
    store["updated_at"], store["last_run"] = report["at"], stamp
    payload = shortlist_payload(store, s, report, c, cap, cap_over)
    report["counts"] = payload["counts"]
    folder.mkdir(exist_ok=True)
    for sub in ("runs", "digests"):
        (folder / sub).mkdir(exist_ok=True)
    dump = lambda path, obj: path.write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")
    dump(folder / "seen.json", store)
    dump(folder / "shortlist.json", payload)
    dump(folder / "runs" / (stamp + ".json"), dict(report, skipped_examples={k: v[:8] for k, v in examples.items()}))
    digest = render_digest(payload, report)
    (folder / "digests" / (stamp + ".md")).write_text(digest, encoding="utf-8")
    report["digest"] = "scout/digests/%s.md" % stamp
    return report


def refresh_rows(L, A, new_run_ids=()):
    """Each flat's row, read again from its stored analysis. The asking-price figures are kept from when it was analysed."""
    for e in L.values():
        run = pipeline.load_run(e["run_id"]) if e.get("run_id") else None
        if run:
            old = e.get("row") or {}
            keep = None if (e["run_id"] in new_run_ids or old.get("run_id") != e["run_id"]) else old.get("at_asking")
            e["row"] = row_from_run(run, A, keep)


def cmd_rank(say=print):
    """Rebuild the shortlist from what is already on file: no page is read and nothing is analysed.
    For after changing the price cap or which neighbourhoods are tracked, or after an update to how rows are shown."""
    s, c = load_settings(), pipeline.context()
    folder = pipeline.DATA / "scout"
    store, last = pipeline._json_file(folder / "seen.json", None), pipeline._json_file(folder / "shortlist.json", None)
    if not store or not last:
        raise pipeline.Refusal("The scout has not run yet: there is nothing to rank.")
    fx = c["A"]["fx_home"]
    cap = float(s["max_price_home"]) * fx
    cap_over = cap * (1 + float(s.get("show_over_cap_pct") or 0))
    refresh_rows(store["listings"], c["A"])
    q, lr = last["search"], last["last_run"]
    report = {"at": last["updated_at"], "run": last["run"], "pages": [None] * int(q.get("pages_read") or 0), "adverts_read": q.get("adverts_read"),
              "search": {"city": s["city"], "bedrooms": s["bedrooms"], "areas": [a["name"] for a in tracked(s)], "cap_home": s["max_price_home"], "cap_mad": cap, "cap_over_mad": cap_over,
                         "fx_home": fx, "home_currency": c["home"]},
              "new": [0] * lr["new"], "price_changes": [0] * lr["price_changes"], "gone": [0] * lr["gone"], "analysed": [0] * lr["analysed"], "failed": [0] * lr["failed"],
              "left_for_next_run": [0] * lr["left_for_next_run"], "check": {"verified": lr["check_verified"], "cells_checked": lr["cells_checked"]}}
    payload = shortlist_payload(store, s, report, c, cap, cap_over)
    dump = lambda path, obj: path.write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")
    dump(folder / "seen.json", store)
    dump(folder / "shortlist.json", payload)
    say("Shortlist rebuilt from what is on file: %d tracked, %d fit your test." % (payload["counts"]["tracked"], payload["counts"]["fits"]))
    return payload


def shortlist_payload(store, s, report, c, cap, cap_over):
    fx, home = c["A"]["fx_home"], c["home"]
    budget = float(c["profile"].get("max_monthly_topup_home") or 0)
    flex = float(c["profile"].get("max_monthly_topup_flex") or 0)
    today = dt.date.fromisoformat(report["at"][:10])
    fresh = lambda d: bool(d) and (today - dt.date.fromisoformat(d)).days < int(s["new_for_days"])
    rows = []
    for e in store["listings"].values():
        if e.get("excluded"):
            continue
        g = group_of(e)
        r = dict(e.get("row") or {})
        status = "gone" if e.get("gone_on") else "new" if fresh(e.get("first_seen")) else "price changed" if fresh(e.get("price_changed_on")) else "tracking"
        price_now = e.get("price_mad")
        r.update({"id": e["id"], "url": e.get("advert_url") or e["url"], "group": g, "status": status, "first_seen": e.get("first_seen"), "last_seen": e.get("last_seen"),
                  "gone_on": e.get("gone_on"), "price_was_mad": e.get("price_was") if fresh(e.get("price_changed_on")) else None, "price_changed_on": e.get("price_changed_on"),
                  "price_history": e.get("price_history") or [], "advert_title": e.get("advert_title") or r.get("advert_title"), "area": r.get("area") or e.get("area"),
                  "asking_mad": r.get("asking_mad") or price_now, "surface_m2": r.get("surface_m2") or e.get("surface_m2"),
                  "over_cap": bool(price_now and price_now > cap + 0.5), "out_of_range": bool(price_now and price_now > cap_over + 0.5),
                  "why_check": why_check(e["row"]) if g == "check" else [], "not_read": (e.get("failed") or {}).get("why") if g == "unread" else None})
        rows.append((g, e, r))
    order = [g for g, _ in GROUPS]
    ranked = []
    for g in order:
        mine = [(e, r) for gg, e, r in rows if gg == g]
        if g in ("fits", "check"):
            mine.sort(key=lambda er: sort_key(er[1]))
        elif g in ("over", "offplan"):           # nearest to fitting first
            mine.sort(key=lambda er: ((er[1].get("topup_mad") or {}).get("base") or 0))
        else:
            mine.sort(key=lambda er: er[0].get("gone_on") or er[0].get("first_seen") or "", reverse=True)
        for i, (e, r) in enumerate(mine, 1):
            r["rank"] = i if g == "fits" else None
            r["tier"] = tier_of(r) if g in ("fits", "check") else None
            ranked.append(r)
    counts = {g: sum(1 for r in ranked if r["group"] == g) for g in order}
    counts["tracked"] = sum(1 for r in ranked if r["group"] != "gone")
    return {
        "updated_at": report["at"], "run": report["run"],
        "search": dict(report["search"], guide_home=budget, ceiling_home=budget * (1 + flex), over_cap_pct=float(s.get("show_over_cap_pct") or 0),
                       pages_read=len(report["pages"]), adverts_read=report.get("adverts_read") or 0, new_for_days=int(s["new_for_days"])),
        "last_run": {"new": len(report["new"]), "price_changes": len(report["price_changes"]), "gone": len(report["gone"]), "analysed": len(report["analysed"]),
                     "failed": len(report["failed"]), "left_for_next_run": len(report["left_for_next_run"]),
                     "check_verified": bool((report.get("check") or {}).get("verified")), "cells_checked": (report.get("check") or {}).get("cells_checked")},
        "groups": [{"key": g, "title": t} for g, t in GROUPS], "tiers": TIERS, "counts": counts, "rows": ranked, "limits": LIMITS,
    }


# ---------------------------------------------------------------- the digest
def render_digest(p, report):
    q, fx = p["search"], p["search"]["fx_home"]
    sym = pipeline._sym(q["home_currency"])
    n = lambda v: "—" if v is None else format(round(v), ",")
    hm = lambda v: "—" if v is None else "%s%s" % (sym, n(v / fx))
    both = lambda v, unit="": "—" if v is None else "%s MAD%s (%s)" % (n(v), unit, hm(v))
    put = lambda v: "—" if v is None else ("%s (%s MAD)" % (hm(v), n(v)) if v > 0.5 else "nothing: it covers itself")
    when = dt.datetime.fromisoformat(p["updated_at"]).strftime("%-d %b %Y, %H:%M")
    lr, cnt = p["last_run"], p["counts"]
    L = ["# Scout: %d-bed flats in %s — %s" % (q["bedrooms"], q["city"], when), "",
         "**%d new, %d price change%s, %d gone.** %d flats tracked: %d fit your test, %d pass the monthly test but need a check first, %d are over the most you allow each month, %d off-plan."
         % (lr["new"], lr["price_changes"], "" if lr["price_changes"] == 1 else "s", lr["gone"], cnt["tracked"], cnt["fits"], cnt["check"], cnt["over"], cnt["offplan"]), "",
         "Search: %d-bed flats for sale in %s, asking up to %s. Flats asking up to %s are listed too, marked *only if negotiated*. "
         "Your test: about %s%s a month out of your own pocket in a typical year (%s MAD), %s%s at most (%s MAD), with the flat yours when the loan ends."
         % (q["bedrooms"], ", ".join(q["areas"]), both(q["cap_mad"]), both(q["cap_over_mad"]), sym, n(q["guide_home"]), n(q["guide_home"] * fx), sym, n(q["ceiling_home"]), n(q["ceiling_home"] * fx)), "",
         "[Open the shortlist on the deal desk](%s)" % SITE, ""]

    def flat(r):
        tags = [t for t in (r["status"].upper() if r["status"] in ("new", "price changed") else None, "only if negotiated" if r.get("over_cap") else None,
                            "needs renovating, says the advert: no building work is in the sums" if r.get("needs_work") else None) if t]
        return "[%s](%s)%s" % (r.get("title") or r.get("advert_title") or ("Mubawab %s" % r["id"]), (r["url"] or "").replace(" ", "%20"), (" · **%s**" % " · ".join(tags)) if tags else "")

    def per_m2(r):
        if not r.get("ask_m2"):
            return "—"
        ref = ("Agenz reference %s" % both(r["ref_m2"])) if r.get("ref_m2") else \
              ("%d similar adverts%s, middle %s" % (r["comp_n"], (" (some next door in %s)" % ", ".join(r["comp_next_door"])) if r.get("comp_next_door") else " nearby", both(r["comp_m2"]))) if r.get("comp_m2") and r.get("price_checked") else \
              ("only %d similar advert%s nearby (middle %s): too few to check the price" % (r["comp_n"], "" if r["comp_n"] == 1 else "s", both(r["comp_m2"]))) if r.get("comp_m2") else "nothing to check the price against"
        return "%s · %s" % (both(r["ask_m2"]), ref)

    def table(rows, ranked):
        T = ["| %sFlat | Asking | Per m² · reference | You put in a month at the asking price: typical / weak year | Nearby Airbnbs that take enough, at the asking price | Verdict |" % ("# | " if ranked else ""),
             "|%s---|---:|---|---|---|---|" % ("---:|" if ranked else "")]
        for r in rows:
            a, t = asked(r), r.get("topup_mad") or {}
            ok2 = a["nearby_ok_stretch"] if a.get("nearby_ok_stretch") is not None else a.get("nearby_ok")
            near = ("%d of %d keep you at %s or less; %d at %s" % (a["nearby_ok"], r["nearby_n"], hm(r["guide_mad"]), ok2, hm(r["ceiling_mad"]))) if r.get("nearby_n") and a.get("nearby_ok") is not None else "no nearby Airbnbs in the atlas"
            lower = abs((r.get("price_mad") or 0) - (r.get("asking_mad") or 0)) > 1
            T.append("| %s%s<br>%s%s | %s%s | %s | %s / %s%s | %s | %s |" % (
                ("%d | " % r["rank"]) if ranked else "", flat(r), r.get("area") or "", (", %s m²" % n(r["surface_m2"])) if r.get("surface_m2") else "",
                both(r.get("asking_mad")), (" (was %s)" % both(r["price_was_mad"])) if r.get("price_was_mad") else "", per_m2(r), put(a["topup_mad"].get("base")), put(a["topup_mad"].get("bear")),
                ("<br>if you got it for %s, the %d%% less the area's prices point to: %s" % (both(r["price_mad"]), round(r.get("discount_assumed", 0) * 100), put(t.get("base")))) if lower else "",
                near, (r.get("verdict_label") or "").capitalize()))
        return T

    by = lambda g: [r for r in p["rows"] if r["group"] == g]
    if by("fits"):
        L += ["## Fits your test", "", "Each of these has Airbnbs around it in your atlas, a price that could be checked, and a typical year inside the most you allow. "
              "Ranked: flats inside your guide at the full asking price first; then those inside it only if the price comes down (or asking more than your cap); then those over the guide but inside your margin. "
              "Within each, the flats where more of the Airbnbs around them take enough come first, then the cheaper weak year.", ""] + table(by("fits"), True) + [""]
        L += ["### Why, flat by flat", ""] + ["%d. **%s** (%s) — %s" % (r["rank"], r.get("title"), p["tiers"][r["tier"]], r.get("verdict_reason") or "") for r in by("fits")[:8]] + [""]
    else:
        L += ["## Fits your test", "", "No flat on the pages read today passes all three: nearby Airbnb data, a checked price, and a typical year inside the most you allow.", ""]
    if by("check"):
        L += ["## Passes the monthly test, but check first", ""] + table(by("check"), False) + [""]
        L += ["- **%s**: %s." % (r.get("title"), "; ".join(r["why_check"])) for r in by("check")] + [""]
    if by("over"):
        L += ["## Over the most you allow each month", ""] + table(by("over"), False) + [""]
    if by("offplan"):
        L += ["## Off-plan or still being built", ""] + ["- %s — %s" % (flat(r), both(r.get("asking_mad"))) for r in by("offplan")] + [""]
    if report["price_changes"]:
        L += ["## Price changes", ""] + ["- %s: %s → %s" % (x["id"], both(x["from"]), both(x["to"])) for x in report["price_changes"]] + [""]
    if by("gone"):
        L += ["## No longer advertised", ""] + ["- %s — last asking %s, gone by %s" % (r.get("title") or r.get("advert_title"), both(r.get("asking_mad")), r.get("gone_on")) for r in by("gone")] + [""]
    if by("unread") or report["failed"]:
        L += ["## Could not be analysed", ""] + ["- [%s](%s): %s" % (r.get("advert_title") or r["id"], r["url"], r.get("not_read") or "waiting for the next run") for r in by("unread")] + [""]
    L += ["## What this run read", "", "| Mubawab page (first page only) | Adverts read | On the site |", "|---|---:|---:|"]
    L += ["| [%s](%s) | %s | %s |" % (x["label"], x["url"].replace(" ", "%20"), x["cards"] if not x["error"] else "not read: " + x["error"], n(x["on_site"]) if x["on_site"] else "—") for x in report["pages"]]
    sk = "; ".join("%d %s" % (v, k) for k, v in sorted(report["skipped"].items(), key=lambda kv: -kv[1]))
    chk = report.get("check") or {}
    L += ["", "Adverts set aside: %s." % (sk or "none"), "",
          ("Sums: %s spreadsheet cells recalculated independently and matched." % chk.get("cells_checked")) if chk.get("verified") else
          ("Sums: no new analysis this run." if not report["analysed"] else "Sums: worked out by the reference model; the spreadsheet re-check did not run (%s)." % (chk.get("note") or "see the run file")),
          "", "## What the scout cannot see", ""] + ["- " + x for x in p["limits"]] + ["", "Automatic first pass, not legal, tax or financial advice. Run `%s`." % p["run"], ""]
    return "\n".join(L)


# ---------------------------------------------------------------- which neighbourhoods: ranked from the atlas
def cmd_areas(say=print):
    """Rank the neighbourhoods in scout.json by the whole-home Airbnbs around each one's centre, from the atlas."""
    s = load_settings()
    c = pipeline.context()
    text, source = pipeline.listings_text()
    if not text:
        raise pipeline.Refusal("The Airbnb atlas could not be read.")
    data = json.loads(re.search(r"=\s*(\{.*\})\s*;?\s*$", text, flags=re.S).group(1))
    meta = data.get("meta", {})
    cur = (meta.get("currency") or "GBP").upper()
    fxl = 1.0 if cur == "MAD" else c["A"].get("fx_" + cur.lower())
    fx = c["A"]["fx_home"]
    homes = [i for i in data["items"] if i.get("room") == "entire_home" and i.get("lat") is not None and i.get("adr")
             and _norm(i.get("city") or (meta.get("market") or {}).get("locality")) == _norm(s["city"])]
    areas = [a for a in s["areas"] if a.get("lat") is not None]
    nearest = {a["name"]: 0 for a in areas}
    for i in homes:
        nearest[min(areas, key=lambda a: str_comps.km(a["lat"], a["lng"], i["lat"], i["lng"]))["name"]] += 1
    med = lambda v: statistics.median(v) if v else None
    rows = []
    for a in areas:
        near = [i for i in homes if str_comps.km(a["lat"], a["lng"], i["lat"], i["lng"]) <= 1.0]
        est = [i for i in near if (i.get("reviews") or 0) >= 3 and i.get("occ") is not None and i.get("rev") and not i.get("priceOdd")]
        same = [i for i in est if i.get("bedrooms") == s["bedrooms"]]
        rows.append({"name": a["name"], "track": bool(a.get("track")), "homes_1km": len(near), "nearest": nearest[a["name"]], "same_size": len(same),
                     "rev_month_mad": med([i["rev"] * fxl / 12 for i in same]), "nightly_mad": med([i["adr"] * fxl for i in same]), "occ": med([i["occ"] / 100.0 for i in same])})
    rows.sort(key=lambda r: (-r["homes_1km"], -r["same_size"]))
    sym = pipeline._sym(c["home"])
    both = lambda v: "—" if v is None else "%s MAD (%s%s)" % (format(round(v), ","), sym, format(round(v / fx), ","))
    L = ["# Where the Airbnbs are in %s" % s["city"], "",
         "From your atlas (%d whole-home Airbnbs in %s, collected %s). For each neighbourhood: whole homes within 1 km of its centre, which is the same circle the deal analysis draws round a flat there. "
         "The circles overlap, so the second column gives each Airbnb to its nearest centre only (those add up to the city total). "
         "The last three columns are for %d-bed homes with at least 3 reviews: how many there are, what the middle one takes in a month by the atlas's estimate, and its nightly price."
         % (len(homes), s["city"], meta.get("pulledAt"), s["bedrooms"]), "",
         "| Neighbourhood | Whole homes within 1 km | Nearest-centre count | %d-beds with reviews | Middle one takes a month | Middle nightly price | Booked (open nights) | Scout looks here |" % s["bedrooms"],
         "|---|---:|---:|---:|---:|---:|---:|---|"]
    for r in rows:
        L.append("| %s | %d | %d | %d | %s | %s | %s | %s |" % (r["name"], r["homes_1km"], r["nearest"], r["same_size"], both(r["rev_month_mad"]), both(r["nightly_mad"]),
                                                              ("%d%%" % round(r["occ"] * 100)) if r["occ"] is not None else "—", "**yes**" if r["track"] else "no"))
    on = [r for r in rows if r["track"]]
    L += ["", "The scout's areas hold %d of the city's %d whole-home Airbnbs (%d%%) by nearest centre. To add or drop one, set its `track` to true or false in `scout.json`."
          % (sum(r["nearest"] for r in on), len(homes), round(100.0 * sum(r["nearest"] for r in on) / max(1, len(homes)))), ""]
    out = pipeline.DATA / "scout"
    out.mkdir(exist_ok=True)
    (out / "areas.md").write_text("\n".join(L), encoding="utf-8")
    (out / "areas.json").write_text(json.dumps({"city": s["city"], "atlas_collected": meta.get("pulledAt"), "homes": len(homes), "rows": rows}, ensure_ascii=False, indent=1), encoding="utf-8")
    say("\n".join(L))
    return rows


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", nargs="?", default="run", choices=["run", "areas", "rank"])
    ap.add_argument("--no-sync", action="store_true", help="do not publish to GitHub and the website")
    ap.add_argument("--dry-run", action="store_true", help="read the search pages and list what would be analysed; change nothing")
    ap.add_argument("--reanalyse", action="store_true", help="re-run every flat still on sale")
    ap.add_argument("--limit", type=int, help="analyse at most this many flats this run")
    ap.add_argument("--only", nargs="*", help="analyse only these listing ids")
    args = ap.parse_args()
    out = lambda *a: print(*a, flush=True)
    try:
        if args.command == "areas":
            cmd_areas(out)
            return
        if not args.no_sync and not args.dry_run:
            # GitHub runs the scout every morning too, so start from what it last published; otherwise this
            # run would work from an old list of flats and could overwrite the newer one.
            out("Latest from GitHub: %s" % pipeline.sync(push=False))
        if args.command == "rank":
            cmd_rank(out)
            if not args.no_sync:
                out("Website: %s" % pipeline.sync(message="Scout: shortlist rebuilt from what is on file", paths=PUBLISH))
            return
        report = run_scout(args, out)
    except pipeline.Refusal as e:
        out("Scout stopped: %s" % e)
        sys.exit(1)
    if args.dry_run:
        return
    cnt = report["counts"]
    out("\n%d new, %d price changes, %d gone. Tracked: %d (%d fit your test, %d need a check first, %d over the most you allow, %d off-plan). %d requests to Mubawab."
        % (len(report["new"]), len(report["price_changes"]), len(report["gone"]), cnt["tracked"], cnt["fits"], cnt["check"], cnt["over"], cnt["offplan"], report.get("requests_to_mubawab", 0)))
    out("Digest: %s" % (pipeline.DATA / report["digest"]))
    if os.environ.get("GITHUB_STEP_SUMMARY"):          # on GitHub's servers the digest is the run's summary page
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
            f.write((pipeline.DATA / report["digest"]).read_text(encoding="utf-8"))
    if not args.no_sync:
        status = pipeline.sync(message="Scout %s: %d new, %d price changes, %d gone" % (report["run"], len(report["new"]), len(report["price_changes"]), len(report["gone"])), paths=PUBLISH)
        out("Website: %s%s" % (status, (" — %s" % SITE) if status == "in step with GitHub" else ""))


if __name__ == "__main__":
    main()
