"""Automatic first-pass analysis of a Mubawab listing, the video's way.

paste a link -> read the advert -> comparables (for sale, to rent, Airbnb) -> property record
-> build the tracker -> a result the page can show, saved under runs/ so history survives.

This is the rule-based version of what the morocco-property skill does with judgement.
Every rule is written down below and echoed in the result's "basis" texts, so nothing is hidden.
For a deeper look at one flat (choosing comparables by eye, reading the photos, drafting an
offer), ask Claude with the skill.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import shutil
import statistics
import subprocess
import threading
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# Where records and runs are written. On a hosted server the code folder is read-only, so it points elsewhere.
DATA = Path(os.environ.get("DEAL_DESK_DATA") or ROOT)
# Hosted servers have no spreadsheet program: the numbers then come straight from the reference model.
DIRECT = bool(os.environ.get("DEAL_DESK_DIRECT"))
# The engine (model, spreadsheet builder, Mubawab reader, defaults). On this Mac it is the installed
# skill; anywhere else (GitHub's servers) it is the copy kept in engine/, refreshed on every sync.
_LOCAL_SKILL = Path.home() / ".claude" / "skills" / "morocco-property"
SKILL = _LOCAL_SKILL if (_LOCAL_SKILL / "scripts").exists() else ROOT / "engine"
# Airbnb listings collected for the Rabat dashboard: the live file on this Mac, else the synced copy.
_LIVE_LISTINGS = Path.home() / "Desktop" / "Other random coding" / "morocco-str" / "listings.js"
LISTINGS = _LIVE_LISTINGS if _LIVE_LISTINGS.exists() else ROOT / "data" / "listings.js"
sys.path.insert(0, str(SKILL / "scripts"))

import deal_model  # noqa: E402
import mubawab  # noqa: E402
import str_comps  # noqa: E402

UA = "property-research-script/1.0 (personal, low-volume)"

# The same Mubawab page is never requested twice within two minutes: one analysis asks for a neighbourhood's page
# more than once (a narrow look, then a wider one), and a second flat in the same neighbourhood asks again.
_PAGES, _mubawab_fetch = {}, mubawab.fetch


def _fetch_once(url):
    key, now = urllib.parse.unquote(url), time.time()
    hit = _PAGES.get(key)
    if hit and now - hit[0] < 120:
        return hit[1]
    out = _mubawab_fetch(url)
    if len(_PAGES) > 60:
        _PAGES.clear()
    _PAGES[key] = (now, out)
    return out


mubawab.fetch = _fetch_once
ASKING_RENT_HAIRCUT = 0.95
FURNISH_PER_M2 = 1200
MIN_COMPS = 5                # fewer comparable adverts than this cannot check a price
SALE_FLOOR_MAD = 150000      # a "for sale" advert priced below this is a rent typed into the wrong section
OFF_PLAN = re.compile(r"en cours de construction|sur plan|hors[ -]plan|\bvefa\b", re.I)   # "livraison immédiate" and "à partir de" alone prove nothing
FURNISHED = re.compile(r"\bmeubl[ée]e?s?\b", re.I)


class Refusal(Exception):
    """A problem the user can act on; shown as-is on the page."""


def _norm(s):
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


_OUTBOUND = {"agenz.ma", "nominatim.openstreetmap.org", "iwaheedo.github.io"}   # besides Mubawab, the only sites this ever contacts


class _NoRedirectElsewhere(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if (urllib.parse.urlsplit(newurl).hostname or "").lower() not in _OUTBOUND or not newurl.startswith("https://"):
            raise urllib.error.URLError("redirect to another site refused")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_opener = urllib.request.build_opener(_NoRedirectElsewhere)


def _get(url, timeout=30, cap=4_000_000):
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https" or (parts.hostname or "").lower() not in _OUTBOUND:
        raise urllib.error.URLError("outbound request refused: %s" % parts.hostname)
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "fr,en;q=0.8"})
    with _opener.open(req, timeout=timeout) as r:
        return r.read(cap).decode("utf-8", errors="ignore")


ATLAS_URL = "https://iwaheedo.github.io/morocco-str-atlas/listings.js"   # the user's own Airbnb atlas
_atlas = {"text": None, "at": 0.0}


def _freshness(text):
    """(latest date in the file's header, number of listings): which of two copies of the atlas to believe."""
    dates = re.findall(r'"(?:updatedAt|pulledAt)":\s*"(\d{4}-\d\d-\d\d)"', text[-3000:] + text[:3000])
    return (max(dates) if dates else "", text.count('"lat":'))


def listings_text():
    """The atlas's listing file: the Mac's own copy if this is the Mac; otherwise the published atlas or the copy
    shipped with the code, whichever is newer (the shipped copy has no listing names or links)."""
    if _LIVE_LISTINGS.exists():
        return _LIVE_LISTINGS.read_text(encoding="utf-8"), "your atlas"
    if not _atlas["text"] or time.time() - _atlas["at"] > 6 * 3600:
        try:
            text = _get(ATLAS_URL, timeout=20, cap=16_000_000)
            if text.rstrip().endswith(("}", "};")):      # a cut-off download is no use
                _atlas["text"], _atlas["at"] = text, time.time()
        except Exception:
            pass
    bundled = ROOT / "data" / "listings.js"
    shipped = bundled.read_text(encoding="utf-8") if bundled.exists() else None
    if _atlas["text"] and (not shipped or _freshness(_atlas["text"]) >= _freshness(shipped)):
        return _atlas["text"], "your atlas"
    return (shipped, "your atlas (the copy saved with the desk)") if shipped else (None, None)


def _json_file(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def context():
    spec = json.loads((SKILL / "assets" / "defaults.json").read_text(encoding="utf-8"))
    profile = _json_file(DATA / "profile.json", {})
    A, buyer_type, home = deal_model.resolve_assumptions(spec["assumptions"], profile)
    A["budget_topup_mad"] = float(profile.get("max_monthly_topup_home") or 0) * A["fx_home"]
    A["budget_flex"] = max(0.0, float(profile.get("max_monthly_topup_flex") or 0))     # the limit is a guide: this much over it is still acceptable
    A["home_ccy"] = home
    market = json.loads((SKILL / "assets" / "str_market.json").read_text(encoding="utf-8"))
    return {"A": A, "buyer_type": buyer_type, "home": home, "profile": profile, "market": market,
            "defaults_as_of": spec.get("as_of")}


def profile_summary():
    c = context()
    A, p = c["A"], c["profile"]
    return {"buyer_type": c["buyer_type"], "home_currency": c["home"], "financing": p.get("financing") or "undecided",
            "strategy": p.get("strategy") or [], "ltv": A["ltv"], "rate": A["rate"], "rate_eff": A["rate_eff"],
            "term_years": A["term_years"], "home_tax_rate": A["home_tax_rate"], "fx_home": A["fx_home"],
            "defaults_as_of": c["defaults_as_of"], "video_occ": A["video_occ"], "video_mgmt_pct": A["video_mgmt_pct"],
            "budget_home": float(p.get("max_monthly_topup_home") or 0) or None, "budget_flex": float(p.get("max_monthly_topup_flex") or 0),
            "live_progress": not DIRECT, "spreadsheet": not DIRECT}


# ---------------------------------------------------------------- evidence
def scout_settings():
    """The search settings in scout.json (the data folder's copy, else the one shipped with the code)."""
    for folder in (DATA, ROOT):
        s = _json_file(folder / "scout.json", None)
        if s:
            return s
    return {}


def known_centre(area, city):
    """Neighbourhood centres written down in scout.json. A map search for "L'Ocean, Rabat" lands on a restaurant
    100 km away, so the neighbourhoods that matter are pinned by hand (from OpenStreetMap's own place points)."""
    s = scout_settings()
    if not area or _norm(s.get("city")) != _norm(city):
        return None
    want = _norm(area)
    for a in s.get("areas") or []:
        if a.get("lat") is not None and want in [_norm(n) for n in [a.get("name")] + list(a.get("also_called") or [])]:
            return {"lat": float(a["lat"]), "lng": float(a["lng"]), "name": "%s, %s (centre set in scout.json)" % (a.get("name"), s.get("city"))}
    return None


def _area_entry(area, city):
    """scout.json's entry for a neighbourhood, by its Mubawab name or any other name it goes by."""
    s = scout_settings()
    if not area or _norm(s.get("city")) != _norm(city):
        return None
    want = _norm(area)
    for a in s.get("areas") or []:
        if want in [_norm(n) for n in [a.get("name")] + list(a.get("also_called") or [])]:
            return a
    return None


def mubawab_slug(name):
    """Mubawab's address for a place: "Hassan - Centre Ville" -> "hassan---centre-ville"."""
    return (name or "").strip().lower().replace(" ", "-")


def _page_for(url, name):
    """The same Mubawab search page for another neighbourhood of the same city (from a city page or a neighbourhood page)."""
    m = re.match(r"(.*/fr)/(?:st/([^/]+)|sd/([^/]+)/[^/]+)(/[^/]+)$", url or "")
    return "%s/sd/%s/%s%s" % (m.group(1), m.group(2) or m.group(3), mubawab_slug(name), m.group(4)) if m else None


def _size_pages(url, surface):
    """Mubawab's ready-made pages of flats of about this size for sale in the city (each covers the size give or take 10%)."""
    m = re.match(r"(.*/fr)/s[dt]/([^/]+)/", url or "")
    if not m or not url.endswith("appartements-a-vendre"):
        return []
    tens = sorted({int(surface // 10) * 10, int(-(-surface // 10)) * 10})
    return ["%s/is/appartement-vente_%s_%d-m²" % (m.group(1), m.group(2), t) for t in tens if 40 <= t <= 150]


def geocode(area, city):
    """Centre of a neighbourhood: scout.json's own list first, then OpenStreetMap (cached). Only the place name is sent.
    A place OpenStreetMap finds outside the city asked for is refused: a wrong centre is worse than none."""
    known = known_centre(area, city)
    if known:
        return known
    cache_path = DATA / "geocode_cache.json"
    cache = _json_file(cache_path, {})
    key = "%s|%s" % (_norm(area), _norm(city))
    if cache.get(key):                  # an empty answer is asked again next time: it may have been a passing failure
        return cache[key]
    whole_country = _norm(city) == "morocco"
    q = urllib.parse.urlencode({"q": ("%s, Morocco" % area) if whole_country else ("%s, %s, Morocco" % (area, city)), "format": "json", "limit": 5})
    try:
        hits = json.loads(_get("https://nominatim.openstreetmap.org/search?" + q, timeout=20))
    except Exception:
        return None
    if not whole_country:
        hits = [h for h in hits if (" %s " % _norm(city)) in (" %s " % _norm(h.get("display_name")))]
        hits.sort(key=lambda h: 0 if h.get("class") in ("place", "boundary") else 1)     # a named quarter beats a shop that carries its name
    res = {"lat": float(hits[0]["lat"]), "lng": float(hits[0]["lon"]), "name": hits[0].get("display_name")} if hits else None
    if res:
        cache[key] = res
        cache_path.write_text(json.dumps(cache, ensure_ascii=False, indent=1), encoding="utf-8")
    return res


AGENZ_KEEP_DAYS = 180        # a saved copy of the reference older than this is not used
_agenz = {}                  # city slug -> (when, table, saved_on): one read of the page per city every ten minutes


def _agenz_key(name):
    """A neighbourhood's name as the table is keyed: plain letters, without the table's own words in front
    (the text before a name runs on from the previous cell, and "Quartier Administratif" loses its first word with them)."""
    toks = _norm(name).split()
    while toks and toks[0] in {"dh", "mad", "moyen", "villa", "appartement", "prix", "m", "m2", "quartier"}:
        toks.pop(0)
    return " ".join(toks)


def _agenz_live(slug):
    """Agenz's city page as it is now: {"updated": "dd/mm/yyyy" or None, "areas": {name: MAD per m²}}. None if it cannot be read.
    The page changes shape now and then (in Dec 2026 its prices went from "DH" to "MAD" and its date went away), and a
    change this reader does not know yields no areas, which counts as "cannot be read": the saved copy is then used."""
    try:
        page = _get("https://agenz.ma/fr/prix-immobilier-maroc/" + urllib.parse.quote(slug))
    except Exception:
        return None
    text = re.sub(r"<script.*?</script>|<style.*?</style>", "", page, flags=re.S)
    text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", text))
    start = text.find("par quartier")
    if start < 0:
        return None
    updated = re.search(r"mise à jour le (\d\d/\d\d/\d{4})", text)
    areas = {}
    for m in re.finditer(r"([A-Za-zÀ-ÿ'’ \-]{3,40}?)\s+(\d{1,3}(?:[   ]\d{3})+)\s*(?:DH|MAD)\b", text[start:start + 6000]):
        name, value = _agenz_key(m.group(1)), int(re.sub(r"\D", "", m.group(2)))
        if name and 3000 <= value <= 80000:      # the first price after a name is the apartment column; anything outside this range is not a price per m²
            areas.setdefault(name, value)
    return {"updated": updated.group(1) if updated else None, "areas": areas} if areas else None


def _days_since(iso):
    try:
        return (dt.date.today() - dt.date.fromisoformat(iso)).days
    except Exception:
        return 10 ** 6


def _agenz_table(city):
    """(table, saved_on). Today's page when it can be read (saved_on is None). Some servers cannot read it
    (GitHub's got nothing on 25 Dec 2026), so every good read is kept in data/agenz.json with its date, and that
    copy is used, and named as a copy, when today's page cannot be read. Nothing is done to get round a refusal."""
    slug = _norm(city).replace(" ", "-")
    hit = _agenz.get(slug)
    if hit and time.time() - hit[0] < 600:
        return hit[1], hit[2]
    table, saved_on = _agenz_live(slug), None
    if table:
        try:
            path = DATA / "data" / "agenz.json"
            store = _json_file(path, {}) or {}
            kept = store.get(slug) or {}
            if kept.get("areas") != table["areas"] or kept.get("updated") != table["updated"] or _days_since(kept.get("read_on")) > 30:
                store[slug] = dict(table, read_on=dt.date.today().isoformat())
                path.parent.mkdir(exist_ok=True)
                path.write_text(json.dumps(store, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")
        except Exception:
            pass
    else:
        for path in (DATA / "data" / "agenz.json", ROOT / "data" / "agenz.json"):
            kept = (_json_file(path, {}) or {}).get(slug)
            if kept and kept.get("areas") and _days_since(kept.get("read_on")) <= AGENZ_KEEP_DAYS:
                table, saved_on = kept, kept["read_on"]
                break
    _agenz[slug] = (time.time(), table, saved_on)
    return table, saved_on


def agenz_unreadable(city):
    """True when neither today's page nor a saved copy could be used: "no reference" then means "could not look"."""
    return not _agenz_table(city)[0]


def agenz_reference(city, area):
    """Agenz's published price per m² for apartments in a neighbourhood, if its city page lists it."""
    table, saved_on = _agenz_table(city)
    value = (table or {}).get("areas", {}).get(_agenz_key(area))
    if not value:
        return None
    updated = table.get("updated")
    nice = lambda d: d.strftime("%d %b %Y").lstrip("0")
    ref = {"mad_per_m2": int(value), "area": area, "updated": updated,
           "url": "https://agenz.ma/fr/prix-immobilier-maroc/" + _norm(city).replace(" ", "-")}
    if saved_on:
        ref["saved_on"] = saved_on
        ref["when"] = "from the copy saved on %s, because the page could not be read this time" % nice(dt.date.fromisoformat(saved_on))
    else:
        ref["when"] = ("updated %s" % updated) if updated else ("read on %s" % nice(dt.date.today()))
    return ref


def area_from_wording(li, city):
    """Some adverts sit under the city only and name the neighbourhood in the title or text ("… 2 chambres Fadesa Nahda Rabat")."""
    if not city:
        return None
    s = scout_settings()
    if _norm(s.get("city")) == _norm(city):          # a neighbourhood this desk knows, named in the title (longest name first)
        names = {_norm(n): a["name"] for a in s.get("areas") or [] for n in [a.get("name")] + list(a.get("also_called") or []) if n}
        title = " %s " % _norm(li.get("title"))
        for alias in sorted(names, key=len, reverse=True):
            if (" %s " % alias) in title:
                return names[alias]
    c = re.escape(city)
    for text, pattern in ((li.get("title") or "", r"(?:chambres?|pi[eè]ces?|m²|studio)\s+(?:à\s+|a\s+|au\s+|en\s+|sur\s+|,\s*)?([A-Za-zÀ-ÿ'’\- ]{3,40}?)[\s,]+(?:à\s+)?%s\s*$" % c),
                          (li.get("description") or "", r"quartier(?:\s+(?:r[ée]sidentiel|calme|pris[ée]|recherch[ée]|populaire|hupp[ée]))?\s+(?:de\s+la\s+|de\s+|du\s+|d['’]\s*)?([A-ZÀ-Ý][A-Za-zÀ-ÿ'’\- ]{2,40}?)\s*(?:,|\.|\s+à\s+%s|\s+%s)" % (c, c))):
        m = re.search(pattern, text, flags=re.I)
        if m:
            name = re.sub(r"\s+", " ", m.group(1)).strip(" -,")
            if name and _norm(name) != _norm(city) and not re.fullmatch(r"(?:vendre|louer|vente|location|appartement|centre)", _norm(name)):
                return name.title()
    return None


def _quart(values):
    v = sorted(values)
    if not v:
        return None
    if len(v) < 4:
        return {"n": len(v), "p25": v[0], "median": statistics.median(v), "p75": v[-1]}
    q = statistics.quantiles(v, n=4, method="inclusive")
    return {"n": len(v), "p25": q[0], "median": q[1], "p75": q[2]}


def _round10(x):
    return int(round(x / 10.0)) * 10


def _in_area(card, area):
    """Mubawab pads a neighbourhood page that has few adverts with ones from other parts of the city.
    Only cards the site itself places in this neighbourhood count as comparables."""
    if not area:
        return True
    loc, want = _norm(card.get("location")), _norm(area)
    return loc == want or loc.startswith(want + " ")


def market_for(city, beds, market):
    key = _norm(city)
    for name, row in market["cities"].items():
        if key in [_norm(name)] + [_norm(a) for a in row.get("aliases", [])]:
            b = (row.get("by_bedrooms") or {}).get(str(beds))
            src = dict(row, **b) if b else row
            return {"occ": src["occ"], "adr_mad": src["adr_mad"], "city": name, "bedroom_specific": bool(b)}
    return {"occ": market["national"]["occ"], "adr_mad": market["national"]["adr_mad"], "city": None, "bedroom_specific": False}


# ---------------------------------------------------------------- the run
def analyse_url(url, say=lambda msg: None, build=True, found_by=None):
    """build=False skips the spreadsheet build (the scout analyses many flats, then builds once: stamp_from_build)."""
    url = (url or "").strip()
    host = urllib.parse.urlsplit(url).netloc.lower()
    if not url.startswith("http"):
        raise Refusal("That is not a link. Paste the full address of a listing, starting with https://")
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    if not (url.startswith("https://") or url.startswith("http://")) or not (host == "mubawab.ma" or host.endswith(".mubawab.ma")):
        raise Refusal("Only Mubawab links are read automatically. For %s, open the listing and ask Claude: “/morocco-property” "
                      "with the advert text or a screenshot." % (host or "this site"))
    if not re.search(r"/(a|pa)/\d+", url):
        raise Refusal("That Mubawab link is not a single listing. Open one property and paste its address "
                      "(it contains /a/ or /pa/ and a number).")
    # Any language version of the page (/en/, /ar/, /es/) is read through the French one, which the reader understands.
    m_id = re.search(r"/(pa|a)/(\d+)", url)
    url = "https://www.mubawab.ma/fr/%s/%s/x" % (m_id.group(1), m_id.group(2))
    c = context()
    A = c["A"]
    both = lambda v, unit="": "%s MAD%s (%s)" % (format(round(v), ","), unit, _money(v / A["fx_home"], c["home"]))   # every dirham figure with its home-currency twin

    say("Reading the advert")
    try:
        li = mubawab.get_listing(url)
    except Exception as e:
        raise Refusal("Mubawab did not return that listing (%s). Check the link still opens." % e)
    if not li.get("price_mad"):
        if li.get("price") and li.get("currency") == "EUR":
            li["price_mad"] = li["price"] * A["fx_eur"]
            li["_price_note"] = "Advertised at €%s; converted at %.4f MAD/EUR." % (format(int(li["price"]), ","), A["fx_eur"])
        else:
            raise Refusal("The advert shows no price (“prix à consulter”). Ask the agent for the price, then ask Claude to analyse it.")
    lid = li.get("id") or m_id.group(2)
    area = (li.get("breadcrumb") or [None])[-1] if li.get("comparable_searches", {}).get("for_sale", "").count("/sd/") else None
    city = None
    m = re.search(r"/fr/s[dt]/([^/]+)/", li.get("comparable_searches", {}).get("for_sale", ""))
    if m:
        city = urllib.parse.unquote(m.group(1)).replace("-", " ").title()
    # Mubawab files some adverts under the city only; the neighbourhood is then read from the advert's own wording
    area_said = None if area else area_from_wording(li, city)
    surface, beds = li.get("surface_m2"), li.get("bedrooms")
    text = " ".join([li.get("title") or "", li.get("description") or "", " ".join("%s %s" % kv for kv in (li.get("main_features") or {}).items())])
    feats = li.get("main_features") or {}
    off_plan = bool(li.get("new_development") or "Livraison" in feats or "construction" in str(feats.get("État") or "").lower() or OFF_PLAN.search(text))
    furnished = bool(FURNISHED.search(text))
    searches = li.get("comparable_searches") or {}
    evidence, flags, unknowns = {}, [], []
    titled = False
    if area_said and _area_entry(area_said, city):
        # the advert's own title names a neighbourhood Mubawab has pages for: compare it with flats and Airbnbs there
        area, area_said, titled = _area_entry(area_said, city)["name"], None, True
        searches = {k: _page_for(v, area) or v for k, v in searches.items()}
    next_door = list((_area_entry(area, city) or {}).get("next_to") or []) if area else []

    # -- the area's published reference price, if there is one
    say("Checking the area's reference price")
    ref = agenz_reference(city, area) if (city and area) else None
    said_parts = ([area_said] + sorted([w for w in area_said.split() if len(w) >= 4], key=len, reverse=True)) if area_said else []
    for name in ([] if ref or not city else said_parts):
        ref = agenz_reference(city, name)
        if ref:
            break
    evidence["agenz"] = ref
    ref_unread = bool(city) and not ref and agenz_unreadable(city)
    if ref_unread:
        evidence["agenz_unread"] = True

    # -- for-sale comparables: the neighbourhood's own page, Mubawab's page of flats this size in the city,
    #    and (only when there is no published reference and still too few) the next-door neighbourhoods
    say("Finding similar flats for sale")
    comps_sale, sale_stats, widened, n_own = [], None, [], 0

    def first_pages(urls, **kw):
        """Cards from the first page of each address; a page that fails is left out."""
        out = []
        for u in urls:
            try:
                out += mubawab.search([u], fx_eur=A["fx_eur"], **kw)["listings"]
            except Exception:
                pass
        return out

    if searches.get("for_sale") and surface:
        time.sleep(1.0)
        ok = lambda x: x.get("in_stats") and x.get("mad_per_m2") and not x.get("suspect_outlier") and x["price_mad"] >= SALE_FLOOR_MAD
        res = mubawab.search([searches["for_sale"]], min_m2=surface * 0.7, max_m2=surface * 1.35, beds=beds, exclude_id=lid, fx_eur=A["fx_eur"])
        pool = [x for x in res["listings"] if ok(x) and _in_area(x, area)]
        if len(pool) < 4:
            res = mubawab.search([searches["for_sale"]], min_m2=surface * 0.6, max_m2=surface * 1.5, exclude_id=lid, fx_eur=A["fx_eur"])
            pool = [x for x in res["listings"] if ok(x) and _in_area(x, area)]
        have = {x["id"] for x in pool}
        fresh = lambda cards, places: [x for x in cards if ok(x) and any(_in_area(x, n) for n in places) and x["id"] not in have and not have.add(x["id"])]
        by_size = first_pages(_size_pages(searches["for_sale"], surface), min_m2=surface * 0.7, max_m2=surface * 1.35, exclude_id=lid) if area else []
        pool += fresh(by_size, [area])              # same neighbourhood, same size, wherever it sits in the neighbourhood's own list
        n_own = len(pool)
        if area and not ref and n_own < MIN_COMPS and next_door:
            # no published reference and too few adverts in the neighbourhood itself: add the next-door ones named in scout.json, and say so
            more = fresh(by_size + first_pages([_page_for(searches["for_sale"], n) for n in next_door], min_m2=surface * 0.6, max_m2=surface * 1.5, exclude_id=lid), next_door)
            if n_own + len(more) >= MIN_COMPS:
                widened = [n for n in next_door if any(_in_area(x, n) for x in more)]
                pool += more
        pool.sort(key=lambda x: (0 if _in_area(x, area) else 1, abs(x["surface_m2"] - surface)))      # the neighbourhood's own adverts first
        for x in pool[:10]:
            comps_sale.append({"desc": "%s-bed %d m², %s" % (x.get("bedrooms") if x.get("bedrooms") is not None else "?", x["surface_m2"], x.get("location") or ""),
                               "price_mad": x["price_mad"], "surface_m2": x["surface_m2"], "url": x["url"],
                               "note": "new build / off-plan advert" if x.get("mentions_new_build") else ""})
        n_own = min(n_own, len(comps_sale))
        widened = widened if len(comps_sale) > n_own else []
        sale_stats = _quart([c_["price_mad"] / c_["surface_m2"] for c_ in comps_sale])
    evidence["sale"] = {"count": len(comps_sale), "in_the_neighbourhood": n_own, "next_door": widened, "stats_mad_per_m2": sale_stats, "search": searches.get("for_sale")}
    # how many adverts it takes to say anything about a price: three beside a published reference, five on their own
    enough = len(comps_sale) >= (3 if ref else MIN_COMPS)
    comps_where = ("%s and next-door %s" % (area, ", ".join(widened))) if widened else (area or city or "the area")

    area_override = None
    if ref and not area:
        # adverts found are from all over the city, so they say nothing about this flat: the published reference stands alone
        area_override = {"low": ref["mad_per_m2"] * 0.9, "mid": ref["mad_per_m2"], "high": ref["mad_per_m2"] * 1.1,
                         "basis": "Agenz's reference for %s (%s, %s), ± 10%%. Mubawab files this advert under the city only, so the flats for sale it shows are from all over %s and are not used to value this one."
                                  % (ref["area"], both(ref["mad_per_m2"], " per m²"), ref["when"], city)}
    elif ref and enough:
        asked = sale_stats["median"] * (1 - A["asking_discount"])
        area_override = {"low": min(ref["mad_per_m2"], asked), "mid": (ref["mad_per_m2"] + asked) / 2, "high": max(ref["mad_per_m2"], asked),
                         "basis": "Automatic: midpoint of Agenz's reference for %s (%s, %s) and the median of %d comparable adverts in %s less %d%% (%s). "
                                  "A placeholder until agents tell you what flats actually sold for."
                                  % (ref["area"], both(ref["mad_per_m2"], " per m²"), ref["when"], len(comps_sale), comps_where, round(A["asking_discount"] * 100), both(asked, " per m²"))}
    elif ref:
        area_override = {"low": ref["mad_per_m2"] * 0.9, "mid": ref["mad_per_m2"], "high": ref["mad_per_m2"] * 1.1,
                         "basis": "Agenz's reference for %s (%s, %s), ± 10%%. %s found in %s, too few to add anything to it."
                                  % (ref["area"], both(ref["mad_per_m2"], " per m²"), ref["when"],
                                     {0: "No comparable adverts were", 1: "Only 1 comparable advert was"}.get(len(comps_sale), "Only %d comparable adverts were" % len(comps_sale)), comps_where)}
    elif enough and widened:
        d = 1 - A["asking_discount"]
        per = [c_["price_mad"] / c_["surface_m2"] for c_ in comps_sale]
        area_override = {"low": min(per) * d, "mid": statistics.median(per) * d, "high": max(per) * d,
                         "basis": "Automatic: the median of %d comparable adverts less %d%% (%s). Only %d of them %s in %s itself; the rest are in next-door %s, which is weaker evidence than "
                                  "prices from the same neighbourhood. %s A placeholder until agents tell you what flats actually sold for."
                                  % (len(comps_sale), round(A["asking_discount"] * 100), both(statistics.median(per) * d, " per m²"), n_own, "is" if n_own == 1 else "are", area, ", ".join(widened),
                                     "The area's published reference could not be read this time, so nothing checks these adverts." if ref_unread else "There is no published reference for %s." % area)}
    priced = bool(area_override) or (enough and bool(area))      # is there anything to judge the asking price against?

    # -- long-let comparables
    say("Finding similar flats to rent")
    ltr, rent_stats, comps_ltr = None, None, []
    if searches.get("to_rent") and surface:
        time.sleep(1.0)
        res = mubawab.search([searches["to_rent"]], min_m2=surface * 0.7, max_m2=surface * 1.5, beds=beds, fx_eur=A["fx_eur"])
        rent_ok = lambda x: x.get("in_stats") and x.get("price_mad") and x["price_mad"] >= 2500 and x.get("surface_m2") and not x.get("price_per")
        pool = [x for x in res["listings"] if rent_ok(x) and _in_area(x, area)]
        rent_from = []
        if area and len(pool) < 4 and next_door:
            more = first_pages([_page_for(searches["to_rent"], n) for n in next_door], min_m2=surface * 0.7, max_m2=surface * 1.5, beds=beds)
            have = {x["id"] for x in pool}
            extra = [x for x in more if rent_ok(x) and any(_in_area(x, n) for n in next_door) and x["id"] not in have and not have.add(x["id"])]
            if len(pool) + len(extra) >= 4:
                rent_from = [n for n in next_door if any(_in_area(x, n) for x in extra)]
                pool += extra
        per_m2 = [x["price_mad"] / x["surface_m2"] for x in pool]
        if len(per_m2) >= 4:
            rent_stats = _quart(per_m2)
            ltr = {"rent_mad_month": {k: _round10(rent_stats[q] * surface * ASKING_RENT_HAIRCUT / 10) * 10
                                      for k, q in (("bear", "p25"), ("base", "median"), ("bull", "p75"))},
                   "rent_note": "Automatic: %d asking rents for similar flats in %s, as MAD per m² (lower quartile / median / upper quartile), × this flat's surface, less 5%% for negotiation."
                                % (len(per_m2), ("%s and next-door %s" % (area, ", ".join(rent_from))) if rent_from else "the area")}
            for x in sorted(pool, key=lambda x: abs(x["surface_m2"] - surface))[:8]:
                comps_ltr.append({"desc": "%s-bed %d m², %s" % (x.get("bedrooms"), x["surface_m2"], x.get("location") or ""),
                                  "rent_mad_month": x["price_mad"], "surface_m2": x["surface_m2"], "url": x["url"]})
            ltr["comps"] = comps_ltr
    evidence["rent"] = {"count": len(comps_ltr), "stats_mad_per_m2_month": rent_stats, "search": searches.get("to_rent")}

    # -- Airbnb nightly rate and occupancy
    say("Finding comparable Airbnb listings")
    mk = market_for(city or "", beds, c["market"])
    occ = {"bear": round(mk["occ"], 3), "base": round(min(mk["occ"] + 0.10, 0.75), 3), "bull": round(min(mk["occ"] + 0.22, 0.80), 3)}
    occ_note = ("Automatic: %s average occupancy %s (AirROI, 12 months to Oct 2026) as the bear case; +10 points for an always-available managed flat (base); +22 points, about the top quarter of listings (bull)."
                % ((mk["city"] or "national").title() + (" %s-bed" % beds if mk["bedroom_specific"] else ""), "%d%%" % round(mk["occ"] * 100)))
    adr, adr_note, comps_str, str_ev = None, "", [], {"method": None}
    geo, geo_is_city = None, False
    if area and city:   # "Hassan - Centre Ville" is not a place name a map knows; try its parts, then the city itself
        for name in [area] + [part.strip() for part in re.split(r"\s+-\s+|/", area) if part.strip() and part.strip() != area]:
            geo = geocode(name, city)
            if geo:
                break
    if not geo and city:
        for name in said_parts:
            geo = geocode(name, city)
            if geo:
                break
    if not geo and city:
        geo, geo_is_city = geocode(city, "Morocco"), True
    place = area or area_said or city
    nearby_rev, r = [], None
    ltext, lsource = listings_text()
    if geo and ltext:
        # widen until there are enough; the last pass is every listing the atlas holds for this city
        for radius, only_city in (((60.0, city),) if geo_is_city else ((1.0, None), (1.5, None), (2.5, None), (6.0, None), (60.0, city))):
            r = str_comps.comps(geo["lat"], geo["lng"], beds=beds, radius_km=radius, min_reviews=3, text=ltext, city=only_city)
            if "error" in r or sum(1 for x in r["each_listing"] if x.get("atlas_rev_month_mad")) >= 8:
                break
    each = [x for x in r["each_listing"] if x.get("atlas_rev_month_mad")] if r and "error" not in r else []
    if len(each) >= 8:
        # Everything here is read off the listings themselves, the way the atlas works it out:
        # a listing's revenue = its nightly price x its occupancy x the nights a typical host keeps the calendar open.
        sp, oq, rq = _quart([x["price_mad"] for x in each]), _quart([x["occ"] for x in each]), _quart([x["atlas_rev_month_mad"] for x in each])
        cal, open_n, n_each = r.get("calendar"), r.get("atlas_open_nights") or 243, len(each)
        if cal and cal["n"] < 8:
            cal = None
        rv = r.get("reviews_per_year")
        # Independent check on nights sold: reviews a year -> stays (50-70% of guests leave one) -> nights (about 3 a stay)
        review_check = {"per_year": rv["median"], "nights_low": rv["median"] / 0.7 * 3, "nights_high": rv["median"] / 0.5 * 3} if rv else None
        price0 = _round10(sp["median"])
        if review_check:
            sold = rq["median"] * 12 / price0
            review_check["verdict"] = "lower" if review_check["nights_high"] < sold * 0.85 else "higher" if review_check["nights_low"] > sold * 1.15 else "agrees"
        whole_city = r["filters"]["radius_km"] > 6
        where = (("across %s (the advert does not say which part of the city)" % city) if geo_is_city else ("across %s (too few this size near %s)" % (city, place))) if whole_city \
            else ("within %s km of central %s" % (("%.1f" % r["filters"]["radius_km"]).rstrip("0").rstrip("."), place))
        size = ("%s-bed " % beds) if beds is not None else ""
        price = _round10(sp["median"])
        adr = {k: price for k in deal_model.SCEN}
        # weak / typical / strong year = what the lower-quartile / middle / upper-quartile nearby listing takes,
        # written as the share of the whole year booked at the middle price
        occ = {k: round(min(0.95, rq[q] * 12 / (price * 365.0)), 4) for k, q in (("bear", "p25"), ("base", "median"), ("bull", "p75"))}
        nearby_rev = sorted(x["atlas_rev_month_mad"] for x in each)
        adr_note = ("From your atlas: %d %sAirbnb homes %s, each with a review history (collected %s). They list at %s / %s / %s a night (cheaper quarter / middle / dearer quarter). "
                    "The sum uses the middle price. These are prices shown for one night, so a real average over the year may be a little lower."
                    % (n_each, size, where, r.get("collected_on"), both(sp["p25"]), both(sp["median"]), both(sp["p75"])))
        occ_note = ("From your atlas: the same %d listings are booked %d%% / %d%% / %d%% of the nights their calendar is open (weakest quarter / middle / best quarter). "
                    "The atlas estimates each listing's figure from how fast it collects reviews, ranked against the city's measured spread, so it is an estimate, not a meter reading. "
                    "Hosts in %s keep the calendar open about %d nights a year, which is how the atlas gets each listing's revenue: %s / %s / %s a month.%s%s Across %s, %sAirbnbs average %d%% (AirROI)."
                    % (n_each, round(oq["p25"] * 100), round(oq["median"] * 100), round(oq["p75"] * 100), city or "this city", open_n,
                       both(rq["p25"]), both(rq["median"]), both(rq["p75"]),
                       (" A second check from review counts %s: the middle listing collects about %d reviews a year, which points to roughly %d to %d nights sold." % (
                           {"agrees": "agrees", "lower": "points LOWER than that", "higher": "points higher than that"}[review_check["verdict"]],
                           round(review_check["per_year"]), round(review_check["nights_low"], -1), round(review_check["nights_high"], -1))) if review_check else "",
                       (" Their calendars for %s to %s are %d%% taken already (bookings plus nights the host has blocked; %d listings read)." % (cal["from"], cal["to"], round(cal["median_taken"] * 100), cal["n"])) if cal else "",
                       (mk["city"] or city or "the city").title(), size if mk.get("bedroom_specific") else "", round(mk["occ"] * 100)))
        for x in r["most_established"][:12]:
            comps_str.append({"desc": ("%s (%s★, %.2f km away)" % (x["name"][:60], x.get("rating"), x["km_away"])) if x.get("name") else "%sAirbnb home, %.2f km away" % (size, x["km_away"]),
                              "nightly_mad": x["price_mad"], "bedrooms": x.get("bedrooms"), "reviews": x.get("reviews"), "url": x.get("url"),
                              "occ": (x["occ"] / 100.0) if x.get("occ") is not None else None, "note": "one-night price on %s" % x.get("price_date")})
        str_ev = {"method": "nearby_listings", "matches": n_each, "radius_km": r["filters"]["radius_km"], "whole_city": whole_city, "where": where,
                  "price_mad": sp, "occupancy_open_nights": oq, "open_nights": open_n, "revenue_month_mad": rq,
                  "potential_month_mad": (r.get("atlas_potential_month_mad") or {}).get("median"), "top_quarter_occupancy": r.get("atlas_top_quarter_occupancy"),
                  "review_check": review_check, "nights_year": {k: rq[q] * 12 / price for k, q in (("bear", "p25"), ("base", "median"), ("bull", "p75"))},
                  "calendar": cal, "collected_on": r.get("collected_on"), "centre": geo, "source": lsource,
                  "atlas_url": "https://iwaheedo.github.io/morocco-str-atlas/"}
    if adr is None and searches.get("holiday_rental"):
        time.sleep(1.0)
        try:
            res = mubawab.search([searches["holiday_rental"]], beds=beds, fx_eur=A["fx_eur"])
            pool = [x for x in res["listings"] if x.get("in_stats") and x.get("price_mad") and 150 <= x["price_mad"] <= 6000]
        except Exception:
            pool = []
        if len(pool) >= 4:
            q = _quart([x["price_mad"] for x in pool])
            adr = {"bear": _round10(q["p25"]), "base": _round10(q["median"]), "bull": _round10(q["p75"])}
            adr_note = ("NOT from nearby Airbnb listings: your atlas has no data for this city yet. Instead, %d holiday-let adverts for %s-bed flats in the area on Mubawab ask %s / %s / %s a night (cheaper quarter / middle / dearer quarter)."
                        % (len(pool), beds, both(q["p25"]), both(q["median"]), both(q["p75"])))
            for x in pool[:8]:
                comps_str.append({"desc": "%s, %s" % ((x.get("title") or "")[:60], x.get("location") or ""), "nightly_mad": x["price_mad"], "bedrooms": x.get("bedrooms"), "url": x["url"]})
            str_ev = {"method": "mubawab_holiday", "matches": len(pool)}
    if str_ev.get("method") != "nearby_listings":
        flags.append({"severity": "amber", "text": "Occupancy and revenue are NOT from nearby Airbnb listings: your atlas has no listings near this flat yet (it covers %s). They rest on the %s average (%d%% booked) and holiday-let adverts, which is much weaker evidence. Add this city to the atlas before trusting them."
                      % (", ".join((r or {}).get("cities_in_file") or ["Rabat"]), (mk["city"] or "national").title(), round(mk["occ"] * 100))})
    if adr is None:
        base = mk["adr_mad"]
        adr = {"bear": _round10(base * 0.8), "base": _round10(base), "bull": _round10(base * 1.2)}
        adr_note = "WEAK: no local comparables found, so this is the %s market's average nightly rate (AirROI), %s, ± 20%%. Check real Airbnb listings before trusting it." % (mk["city"] or "national", both(base))
        str_ev = {"method": "market_average"}
    evidence["str"] = str_ev
    evidence["market"] = mk

    # -- the record
    today = dt.date.today().isoformat()
    existing = None
    for f in sorted((DATA / "properties").glob("*.json")):
        rec0 = _json_file(f, {})
        if re.search(r"/%s(/|$)" % re.escape(lid), rec0.get("source_url") or ""):
            existing = (f, rec0)
            break
    curated = bool(existing and existing[1].get("origin") != "auto")
    if curated:
        path, rec = existing
        say("Using the fuller analysis already on file for this flat")
    else:
        furnishing = 0 if furnished else int(round(FURNISH_PER_M2 * (surface or 0), -3))
        rec = {
            "id": "mubawab-%s" % lid, "origin": "auto",
            "short_name": ("%s %s" % (city or "", area or area_said or "")).strip()[:20] or "Mubawab %s" % lid,
            "added": (existing[1].get("added") if existing else today),
            "added_at": (existing[1].get("added_at") if existing else dt.datetime.now().isoformat(timespec="seconds")),
            "title": "%s%s — %s" % (("%s-bed, " % beds) if beds is not None else "", ("%d m²" % surface) if surface else "surface unknown",
                                    ", ".join(x for x in (area or area_said, city) if x) or (li.get("title") or "")[:60]),
            "advert_title": li.get("title"), "source_url": li["url"], "listing_date": li.get("date_posted"),
            "contact": " ".join(x for x in (li.get("agency"), ("ref " + li["agency_ref"]) if li.get("agency_ref") else None) if x) or None,
            "city": city, "neighbourhood": area or area_said,
            "address_note": ("Mubawab files this advert under the city only; its title names %s, so it is compared with the flats and Airbnbs there." % area if titled else
                             "Advert gives the neighbourhood only; Airbnb comparables use its centre." if area else
                             "Mubawab files this advert under the city only; the neighbourhood is read from the advert's own wording and Airbnb comparables use its centre." if (area_said and not geo_is_city) else
                             "The advert does not say which part of the city the flat is in."),
            "property_type": (li.get("main_features") or {}).get("Type de bien", "apartment").lower(),
            "bedrooms": beds, "bathrooms": li.get("bathrooms"),
            "floor": (li.get("main_features") or {}).get("Étage du bien"), "lift": ("Ascenseur" in (li.get("amenities") or [])) or None,
            "year_built": None, "condition": (li.get("main_features") or {}).get("Etat") or (li.get("main_features") or {}).get("État"),
            "furnished": furnished, "title_status": "unknown", "off_plan": off_plan,
            "seller_type": "agent" if li.get("agency") else None,
            "asking_price_mad": round(li["price_mad"]), "asking_note": li.get("_price_note") or "From the advert (read %s)." % today,
            "surface_m2": surface, "surface_note": "From the advert. Confirm on the title certificate.",
            "furniture_value_mad": 0, "syndic_mad_month": None, "agent_fee_pct": None,
            # adverts from all over the city say nothing about this flat's value: they stay in the evidence, not in the sum
            "comps_sale": comps_sale if priced else [], "furnishing_mad": furnishing,
            "comps_sale_seen": [] if priced else comps_sale,       # too few to value the flat: shown as evidence, kept out of the sum
            "furnishing_note": "" if furnished else "ASSUMPTION: %s to furnish and equip for letting; the advert does not mention furniture." % both(FURNISH_PER_M2, " per m²"),
            "renovation_mad": 0,
            "str": {"comps": comps_str, "adr_mad": adr, "adr_note": adr_note, "occupancy": occ, "occupancy_note": occ_note, "nearby_revenue_month_mad": nearby_rev,
                    "potential_month_mad": str_ev.get("potential_month_mad")},
            "notes": "%s: automatic first pass from the web app." % today,
        }
        if area_override:
            rec["area_price_per_m2"] = area_override
        if ltr:
            rec["ltr"] = ltr
        path = existing[0] if existing else DATA / "properties" / ("%s-mubawab-%s.json" % (today, lid))

        # flags and verdict need the numbers: compute them with the reference model first
        m0 = deal_model.compute(rec, A)
        fx = A["fx_home"]
        flags.insert(0, {"severity": "red", "text": "Title status is not in the advert. Ask for the title number (titre foncier) before anything else."})
        if off_plan:
            flags.insert(1, {"severity": "red", "text": "Reads as off-plan or still under construction: staged payments, developer risk, no rent until delivery and normally no mortgage until the title exists."})
        financing = (c["profile"].get("financing") or "undecided")
        x0 = _extras(rec, A)
        budget, ceiling, top = x0["budget_mad"], x0["stretch_mad"], x0["topup"]
        money = lambda v: _money(v / fx, c["home"])
        flex_pc = round(A["budget_flex"] * 100)
        rng = ("your %s guide" % money(budget)) if ceiling <= budget else ("your %s guide, give or take %d%%" % (money(budget), flex_pc))
        if financing in ("mortgage", "undecided") and budget and top["base"] > ceiling:
            flags.append({"severity": "red", "text": "Needs about %s a month from your own pocket in a typical year, %s more than %s." % (money(top["base"]), money(top["base"] - ceiling), ("the %s you allow at most (%s, give or take %d%%)" % (money(ceiling), money(budget), flex_pc)) if ceiling > budget else rng)})
        elif financing in ("mortgage", "undecided") and budget and top["base"] > budget:
            flags.append({"severity": "amber", "text": "Needs about %s a month in a typical year: above your %s guide, but inside the %d%% margin you allow (up to %s)." % (money(top["base"]), money(budget), flex_pc, money(ceiling))})
        elif financing in ("mortgage", "undecided") and budget and top["bear"] > ceiling:
            flags.append({"severity": "amber", "text": "Inside your %s guide in a typical year (%s a month), but a weak year would need %s, more than the %s you allow at most." % (money(budget), money(top["base"]), money(top["bear"]), money(ceiling))})
        if ref and m0.get("ask_m2") and m0["ask_m2"] > ref["mad_per_m2"] * 1.2:
            flags.append({"severity": "amber", "text": "Asking %s is %d%% above Agenz's reference for %s, %s."
                          % (both(m0["ask_m2"], " per m²"), round((m0["ask_m2"] / ref["mad_per_m2"] - 1) * 100), ref["area"], both(ref["mad_per_m2"], " per m²"))})
        med = m0.get("comp_median_m2")
        if not area:
            med_city = (sale_stats or {}).get("median")
            flags.append({"severity": "amber", "text": "Mubawab files this advert under %s as a whole, so the flats for sale it shows alongside are from all over the city (middle one %s) and say nothing about this one. %s"
                          % (city or "the city", both(med_city, " per m²") if med_city else "none found",
                             ("The price check rests on the published reference for %s instead." % ref["area"]) if ref else "There is no published reference for the neighbourhood either, so the price is unchecked: ask local agents what flats there sell for.")})
        if titled:
            flags.append({"severity": "amber", "text": "Mubawab files this advert under %s as a whole; the neighbourhood (%s) is read from the advert's title. Confirm the address before relying on the comparison." % (city, area)})
        if area and enough and med and m0.get("ask_m2") and (m0["ask_m2"] > 2 * med or m0["ask_m2"] < 0.4 * med):
            flags.insert(1, {"severity": "red", "code": "price_typo", "text": "The asking price works out at %s against about %s for similar flats nearby. That is so far out that the advert probably has a typing error in the price or the size. Confirm both with the agent before reading anything into these numbers."
                             % (both(m0["ask_m2"], " per m²"), both(med, " per m²"))})
        if m0.get("asking_over_fair") and m0["asking_over_fair"] > 0.15 and not (area and enough and med and m0["ask_m2"] > 2 * med):
            flags.append({"severity": "amber", "text": "The sums assume you negotiate the price down to the fair value, %d%% below asking. If the seller will not move that far, every number here gets worse."
                          % round((1 - m0["price"] / m0["asking"]) * 100)})
        if area and not priced:
            flags.append({"severity": "amber", "text": "The price is unchecked: %s for sale found in %s%s, too few to judge it, and there is no published reference for %s. The sums use the asking price as it stands; ask local agents what similar flats sold for."
                          % ({0: "no comparable flats", 1: "only 1 comparable flat"}.get(len(comps_sale), "only %d comparable flats" % len(comps_sale)), area, (" and next-door %s" % ", ".join(next_door)) if next_door else "", area)})
        elif area and ref and not enough:
            flags.append({"severity": "amber", "text": "%s for sale found in %s, so the price check rests on Agenz's published reference alone."
                          % ({0: "No comparable flats", 1: "Only 1 comparable flat"}.get(len(comps_sale), "Only %d comparable flats" % len(comps_sale)), area)})
        elif area and widened:
            flags.append({"severity": "amber", "text": "Only %d comparable flat%s for sale in %s itself, so the price check also uses adverts in next-door %s. Weaker evidence than prices from the same neighbourhood."
                          % (n_own, "" if n_own == 1 else "s", area, ", ".join(widened))})
        state = str((li.get("main_features") or {}).get("Etat") or (li.get("main_features") or {}).get("État") or "")
        if re.search(r"r[ée]nover|travaux|rafra[iî]chir", state, re.I):
            flags.append({"severity": "amber", "code": "needs_work", "text": "The advert gives the flat's condition as “%s”. No building work is budgeted in these sums: get a builder's quote and add it before comparing this flat with ones that are ready to let." % state})
        flags.append({"severity": "amber", "text": "Short-let licensing for private flats is unsettled nationally and likely to tighten; this building's own rules are unknown."})
        flags.append({"severity": "amber", "text": "Service charge (syndic) and building age are not in the advert; the service charge is estimated."})
        if not furnished:
            flags.append({"severity": "amber", "text": "Furnishing budget is an assumption: %s." % both(furnishing)})
        if not surface:
            flags.insert(1, {"severity": "red", "text": "No surface in the advert: the price cannot be checked per m²."})
        unknowns = ["Is it titled (titre foncier)? Title number?", "Exact address / map pin", "Year the building was built",
                    "Monthly syndic charge and what it covers", "Surface on the title", "Do the building rules allow short-term letting?",
                    "Agent's buyer-side commission", "Is any furniture or equipment included?"]
        rec["flags"], rec["unknowns"] = flags, unknowns
        years = int(A["term_years"])
        share = (x0["nearby_ok_stretch"] / x0["nearby_n"]) if x0.get("nearby_n") else None      # neighbours that keep you inside the top of your range
        if share is not None and budget:
            nearby_txt = (" %d of the %d nearby Airbnbs take enough to keep you at %s or less" % (x0["nearby_ok"], x0["nearby_n"], money(budget))) + \
                         ((", %d of them at %s or less." % (x0["nearby_ok_stretch"], money(ceiling))) if ceiling > budget else ".")
        else:
            nearby_txt = ""
        margin = lambda v: (" (inside your %d%% margin)" % flex_pc) if budget < v <= ceiling else ""
        if off_plan and financing != "cash":
            rec["verdict"], rec["verdict_label"] = "pass", "OFF-PLAN"
            why = "It is off-plan or still being built, and you are buying with a mortgage: banks do not normally lend until the title exists, and there is no rent until it is finished."
        elif financing == "cash":
            rec["verdict"], rec["verdict_label"] = "conditional", "CHECK THE TITLE"
            why = "Bought for cash it would earn about %s a month after all costs and tax." % money(m0["net"]["base"] / 12)
        elif str_ev.get("method") != "nearby_listings":
            rec["verdict"], rec["verdict_label"] = "conditional", "NO NEARBY AIRBNB DATA"
            why = ("On city-wide averages it would need about %s a month from you (your guide is %s), but your atlas has no Airbnbs near this flat, so the income is unproven. Add the area to the atlas, or get a local manager's real figures, before relying on it."
                   % (money(top["base"]), money(budget))) if top["base"] > 0 else \
                  ("On city-wide averages it would cover itself, but your atlas has no Airbnbs near this flat, so the income is unproven. Add the area to the atlas, or get a local manager's real figures, before relying on it.")
        elif top["base"] > ceiling:
            rec["verdict"], rec["verdict_label"] = "pass", "OVER YOUR BUDGET"
            fix = []
            if x0.get("deposit_for_budget"):
                fix.append("a deposit of about %s (%d%% of the price)" % (money(x0["deposit_for_budget"]), round(x0["deposit_share_for_budget"] * 100)))
            if x0.get("price_for_budget"):
                fix.append("a price of about %s" % both(x0["price_for_budget"]))
            why = ("A typical year needs about %s a month from you, %s more than %s.%s%s"
                   % (money(top["base"]), money(top["base"] - ceiling), ("the %s you allow at most (%s, give or take %d%%)" % (money(ceiling), money(budget), flex_pc)) if ceiling > budget else rng, nearby_txt,
                      (" To get it down to %s a month it would take %s." % (money(x0["fit_target_mad"]), " or ".join(fix))) if fix else ""))
        elif top["base"] > budget:
            rec["verdict"], rec["verdict_label"] = "conditional", "INSIDE YOUR %d%% MARGIN" % flex_pc
            fix = []
            if x0.get("deposit_for_budget"):
                fix.append("a deposit of about %s (%d%% of the price)" % (money(x0["deposit_for_budget"]), round(x0["deposit_share_for_budget"] * 100)))
            if x0.get("price_for_budget"):
                fix.append("a price of about %s" % both(x0["price_for_budget"]))
            why = ("A typical year needs about %s a month from you: above your %s guide, but inside the %d%% margin you allow (up to %s). A weak year would need %s.%s%s After %d years the flat is yours and should then pay you about %s a month."
                   % (money(top["base"]), money(budget), flex_pc, money(ceiling), money(top["bear"]), nearby_txt,
                      (" To bring it down to %s it would take %s." % (money(budget), " or ".join(fix))) if fix else "", years, money(m0["net"]["base"] / 12)))
        elif top["bear"] > ceiling or (share is not None and share < 0.5):
            rec["verdict"], rec["verdict_label"] = "conditional", "TIGHT"
            why = ("A typical year needs about %s a month from you, inside your %s guide, but a weak year would need %s%s.%s After %d years the flat is yours."
                   % (money(top["base"]), money(budget), money(top["bear"]), (", more than the %s you allow at most" % money(ceiling)) if top["bear"] > ceiling else "", nearby_txt, years))
        elif (x0.get("topup_at_asking") or 0) > ceiling:
            rec["verdict"], rec["verdict_label"] = "conditional", "WITHIN BUDGET IF YOU NEGOTIATE"
            why = ("At a price of %s, %d%% under the asking price, you would put in about %s a month, inside your %s guide; a weak year would need %s%s.%s At the full asking price it would be %s a month, more than the %s you allow at most. After %d years the flat is yours and should then pay you about %s a month."
                   % (both(m0["price"]), round((1 - m0["price"] / m0["asking"]) * 100), money(top["base"]), money(budget), money(top["bear"]), margin(top["bear"]), nearby_txt, money(x0["topup_at_asking"]), money(ceiling), years, money(m0["net"]["base"] / 12)))
        else:
            rec["verdict"], rec["verdict_label"] = "pursue", "WITHIN YOUR BUDGET"
            asking_txt = ""
            if m0["asking"] and abs(m0["price"] - m0["asking"]) > 1 and x0.get("topup_at_asking") is not None:
                asking_txt = " That is at a price of %s, %d%% under asking; at the full asking price it would be %s a month%s." % (
                    both(m0["price"]), round((1 - m0["price"] / m0["asking"]) * 100), money(x0["topup_at_asking"]), margin(x0["topup_at_asking"]))
            why = ("You would put in about %s a month (your guide is %s); a weak year would need %s%s.%s%s After %d years the flat is yours and should then pay you about %s a month."
                   % (money(top["base"]), money(budget), money(top["bear"]), margin(top["bear"]), asking_txt, nearby_txt, years, money(m0["net"]["base"] / 12))) if top["base"] > 0 else \
                  ("It pays for itself: about %s a month left over in a typical year; a weak year would need %s from you%s.%s%s After %d years the flat is yours."
                   % (money(m0["c_profit"]), money(top["bear"]), margin(top["bear"]), asking_txt, nearby_txt, years))
        if rec["verdict"] == "pursue" and not m0.get("fair_mid"):      # a green light needs a checked price
            rec["verdict"], rec["verdict_label"] = "conditional", "WITHIN BUDGET, PRICE UNCHECKED"
            why += " The price itself could not be checked: there is no reliable evidence of what flats sell for in this neighbourhood, so find that out from local agents before offering."
        why = "The video's sum shows %s a month. " % _money(m0["v_profit"] / fx, c["home"], sign=True) + why
        rec["verdict_reason"] = "Automatic first pass. " + why
        (DATA / "properties").mkdir(exist_ok=True)
        path.write_text(json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")

    # -- the numbers: from the spreadsheet build (which re-checks them) or, on a hosted server, straight from the model
    if DIRECT or not build:
        say("Working out the sums")
        m = _rounded(deal_model.compute(rec, A))
        mine = {"sheet": None}
        built = {"check": {"verified": False, "note": "worked out by the reference model; the spreadsheet re-check only runs on the Mac"}}
    else:
        say("Building the spreadsheet and checking the sums")
        proc = subprocess.run([sys.executable, str(SKILL / "scripts" / "build_tracker.py"), "--data-dir", str(DATA)], capture_output=True, text=True, timeout=300)
        try:
            built = json.loads(proc.stdout)
        except ValueError:
            raise Refusal("The spreadsheet builder failed: %s" % (proc.stderr or proc.stdout)[-400:])
        if "error" in built:
            raise Refusal("The spreadsheet builder refused the record: %s" % built["error"])
        mine = next((p for p in built["properties"] if p["id"] == rec["id"]), None)
        if mine is None:
            raise Refusal("The property was saved but is missing from the tracker output.")
        m = mine["metrics"]

    extras = _extras(rec, A)
    msg_fr, msg_en = _screening_message(rec, li)
    run = {
        "run_id": "%s-%s" % (dt.datetime.now().strftime("%Y%m%d-%H%M%S"), lid),
        "at": dt.datetime.now().isoformat(timespec="seconds"),
        "url": li["url"], "source": "curated" if curated else "auto", "sheet": mine["sheet"],
        "home_currency": c["home"], "fx_home": A["fx_home"],
        "terms": {"ltv": A["ltv"], "rate": A["rate"], "rate_eff": A["rate_eff"], "term_years": A["term_years"],
                  "video_occ": A["video_occ"], "video_mgmt_pct": A["video_mgmt_pct"], "mgmt_pct": A["mgmt_pct"], "platform_pct": A["platform_pct"],
                  "utilities_month": A["utilities_month"], "internet_month": A["internet_month"], "subs_month": A["subs_month"],
                  "home_tax_rate": A["home_tax_rate"], "defaults_as_of": c["defaults_as_of"]},
        "record": rec, "metrics": m, "extras": extras, "evidence": evidence,
        "check": built.get("check"), "message_fr": msg_fr, "message_en": msg_en,
    }
    if found_by:
        run["found_by"] = found_by
    (DATA / "runs").mkdir(exist_ok=True)
    (DATA / "runs" / (run["run_id"] + ".json")).write_text(json.dumps(run, ensure_ascii=False, indent=1), encoding="utf-8")
    import report_md
    run["result_file"] = report_md.save(run, DATA / "results")
    return run


def stamp_from_build(run_ids, say=lambda msg: None):
    """Build the spreadsheet once and give each of these runs the numbers and the re-check it reports, exactly as a
    single analysis gets them. Returns the builder's check ({"verified": ...}); on a hosted server, a note saying why not."""
    if DIRECT:
        return {"verified": False, "note": "worked out by the reference model; the spreadsheet re-check only runs on the Mac"}
    say("Building the spreadsheet and checking the sums")
    proc = subprocess.run([sys.executable, str(SKILL / "scripts" / "build_tracker.py"), "--data-dir", str(DATA)], capture_output=True, text=True, timeout=900)
    try:
        built = json.loads(proc.stdout)
    except ValueError:
        raise Refusal("The spreadsheet builder failed: %s" % (proc.stderr or proc.stdout)[-400:])
    if "error" in built:
        raise Refusal("The spreadsheet builder refused a record: %s" % built["error"])
    by_id = {p["id"]: p for p in built["properties"]}
    import report_md
    check = dict(built.get("check") or {})
    drift = []
    for run_id in run_ids:
        path = DATA / "runs" / (run_id + ".json")
        run = _json_file(path, None)
        mine = by_id.get(((run or {}).get("record") or {}).get("id"))
        if not run or not mine:
            continue
        for k in ("price", "cash_needed_m", "c_profit", "v_profit"):          # the model's figure and the sheet's must be the same number
            a, b = run["metrics"].get(k), mine["metrics"].get(k)
            if a is not None and b is not None and abs(a - b) > max(1.0, abs(b) * 1e-6):
                drift.append("%s %s: model %s, sheet %s" % (run_id, k, a, b))
        run["metrics"], run["sheet"], run["check"] = mine["metrics"], mine["sheet"], built.get("check")
        path.write_text(json.dumps(run, ensure_ascii=False, indent=1), encoding="utf-8")
        report_md.save(run, DATA / "results")        # the flat's result page again, now saying the sums were re-checked
    check["model_vs_sheet"] = drift or "matched"
    return check


def shortlist():
    """What the scout last wrote for the Shortlist table (scout/shortlist.json), or an empty list if it has never run."""
    for folder in (DATA, ROOT):
        s = _json_file(folder / "scout" / "shortlist.json", None)
        if s:
            return s
    return {"rows": [], "never_run": True}


def _rounded(v):
    """Same rounding the spreadsheet builder applies to what it reports."""
    if isinstance(v, dict):
        return {k: _rounded(x) for k, x in v.items()}
    if isinstance(v, float):
        return round(v, 4) if abs(v) < 10 else round(v, 0)
    return v


def _sym(home):
    return {"GBP": "£", "EUR": "€", "USD": "$"}.get(home, home + " ")


def _money(x, home, sign=False):
    s = "%s%s" % (_sym(home), format(round(abs(x)), ","))
    if sign:
        return ("+" if x >= 0 else "−") + s
    return s


def _pc(x):
    return ("%.2f" % (x * 100)).rstrip("0").rstrip(".") + "%"


def _solve(f, lo, hi, increasing=True):
    for _ in range(60):
        mid = (lo + hi) / 2
        if (f(mid) < 0) == increasing:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


def _extras(rec, A):
    """Break-evens, the buyer's monthly limit, how many nearby listings earn enough, and the road to owning it outright."""
    import copy

    def calc(**kw):
        p, a = copy.deepcopy(rec), dict(A)
        if "occ" in kw:
            p["str"]["occupancy"] = {s: kw["occ"] for s in deal_model.SCEN}
        if "adr" in kw:
            p["str"]["adr_mad"] = {s: kw["adr"] for s in deal_model.SCEN}
        if "price" in kw:
            p["model_price_mad"] = kw["price"]
        if "ltv" in kw:
            a["ltv"] = kw["ltv"]
        if "term" in kw:
            a["term_years"] = kw["term"]
        return deal_model.compute(p, a)

    cf = lambda **kw: calc(**kw)["cf_m"]["base"] / 12
    base = deal_model.compute(rec, A)
    budget = float(A.get("budget_topup_mad") or 0)
    out = {"real_costs_at_video_occ": cf(occ=A["video_occ"])}
    out["be_adr_at_base_occ"] = _solve(lambda x: cf(adr=x), 100, 20000) if base["occ"]["base"] > 0 else None
    out["be_price"] = _solve(lambda x: cf(price=x), 50000, max(base["asking"], 100000) * 1.2, increasing=False) if cf(price=50000) > 0 else None
    out["gap"] = [
        ["Fewer nights booked than the video assumes", (base["v_rev"] - base["c_rev"]) * (1 - A["video_mgmt_pct"])],
        ["Airbnb's fee", base["c_platform"]],
        ["Moroccan taxes", base["c_ma_tax"]],
        ["Management at %d%% instead of %d%%" % (round(A["mgmt_pct"] * 100), round(A["video_mgmt_pct"] * 100)), base["c_mgmt"] - base["c_rev"] * A["video_mgmt_pct"]],
        ["Building service charge", base["c_syndic"]],
        ["Upkeep, linen, insurance", base["c_upkeep"]],
        ["VAT and insurance on the mortgage", base["c_mort"] - base["v_mort"]],
        ["Home-country tax", base["c_home_tax"]],
    ]
    out["gap"].sort(key=lambda r: -r[1])

    # -- the monthly limit
    out["budget_mad"] = budget
    stretch = budget * (1 + float(A.get("budget_flex") or 0))
    out["stretch_mad"], out["budget_flex"] = stretch, float(A.get("budget_flex") or 0)
    out["topup"] = {s: max(0.0, -base["cf_m_month"][s]) for s in deal_model.SCEN}
    price_night = base["adr"]["base"]
    if price_night > 0:
        occ_need = _solve(lambda x: cf(occ=x) + budget, 0.0, 1.6)
        out["occ_for_budget"] = occ_need
        out["rev_for_budget"] = price_night * 365 * occ_need / 12
        revs = (rec.get("str") or {}).get("nearby_revenue_month_mad") or []
        out["nearby_n"] = len(revs)
        out["nearby_ok"] = sum(1 for v in revs if v >= out["rev_for_budget"])
        out["rev_for_stretch"] = price_night * 365 * _solve(lambda x: cf(occ=x) + stretch, 0.0, 1.6) / 12
        out["nearby_ok_stretch"] = sum(1 for v in revs if v >= out["rev_for_stretch"])
    out["topup_at_asking"] = max(0.0, -cf(price=base["asking"])) if base["asking"] else None
    pot = (rec.get("str") or {}).get("potential_month_mad")
    if pot and price_night > 0:
        v = cf(occ=pot * 12 / (price_night * 365.0))
        out["potential"] = {"rev": pot, "topup": max(0.0, -v), "left": max(0.0, v)}
    out["stress"] = {"occ_down": max(0.0, -base["st_occ_cf"] / 12), "price_down": max(0.0, -base["st_adr_cf"] / 12), "both": max(0.0, -base["st_both_cf"] / 12),
                     "occ_pts": A["stress_occ_pts"], "price_pct": A["stress_adr_pct"]}
    out["empty_month"] = base["c_mort"] + A["utilities_month"] + A["internet_month"] + A["subs_month"] + base["c_syndic"] + base["insurance_y"] / 12
    if base["rent"]["base"] > 0:        # plan B: an ordinary long let if short lets are stopped
        out["plan_b"] = {"rent": base["rent"]["base"], "topup": max(0.0, -base["ltr_cf_m"]["base"] / 12), "left": max(0.0, base["ltr_cf_m"]["base"] / 12)}
    price, loan0 = base["price"], base["loan"]
    fee = max(price * A["notary_pct"], A["notary_min"])
    tw = lambda v: "%s MAD (%s)" % (format(round(v), ","), _money(v / A["fx_home"], A.get("home_ccy") or "GBP"))
    out["notary"] = {
        "price": price,
        "lines": [["Registration duty (%s of the price), passed to the tax office" % _pc(A["reg_duty_pct"]), base["reg"]],
                  ["Land registry (%s of the price) to put the flat in your name" % _pc(A["cf_pct"]), price * A["cf_pct"]],
                  ["Ownership certificate", A["cf_fixed"]],
                  ["Notary's own fee (%s of the price, at least %s)" % (_pc(A["notary_pct"]), tw(A["notary_min"])), fee],
                  ["VAT on the notary's fee (%s)" % _pc(A["notary_vat"]), fee * A["notary_vat"]],
                  ["Stamps, copies and file costs", A["misc_fixed"]]],
        "total": base["reg"] + base["cf"] + base["notary"] + base["misc"],
        "mortgage_lines": [["Registering the bank's mortgage at the land registry (%s on the first %s, %s above)" % (_pc(A["mort_reg_low_pct"]), tw(A["mort_reg_slice"]), _pc(A["mort_reg_pct"])),
                            min(loan0, A["mort_reg_slice"]) * A["mort_reg_low_pct"] + max(0.0, loan0 - A["mort_reg_slice"]) * A["mort_reg_pct"]],
                           ["Bank's file fee (%s of the loan)" % _pc(A["bank_fee_pct"]), loan0 * A["bank_fee_pct"]],
                           ["Mortgage deed and certificates", A["mort_fixed"] if loan0 > 0 else 0.0]],
        "mortgage_total": base["mort_costs"],
    }
    out["notary"]["share"] = out["notary"]["total"] / price if price else None
    eg = 1500000.0      # the worked example in Wafir's 2026 fee guide, for the cross-check line
    out["notary"]["example"] = {"price": eg, "guide_share": 0.068,
                                "share": (eg * (A["reg_duty_pct"] + A["cf_pct"]) + A["cf_fixed"] + max(eg * A["notary_pct"], A["notary_min"]) * (1 + A["notary_vat"]) + A["misc_fixed"]) / eg}
    if out["topup"]["base"] > budget:
        # over the top of the range: what gets it back inside the range; inside the margin: what gets it down to the guide figure
        target = stretch if out["topup"]["base"] > stretch else budget
        out["fit_target_mad"] = target
        if cf(ltv=0.0) + target > 0:        # a smaller loan can do it
            ltv = _solve(lambda x: cf(ltv=x) + target, 0.0, A["ltv"], increasing=False)
            out["deposit_share_for_budget"] = 1 - ltv
            out["deposit_for_budget"] = base["price"] * (1 - ltv)
        if cf(price=50000) + target > 0:
            out["price_for_budget"] = _solve(lambda x: cf(price=x) + target, 50000, max(base["asking"], 100000) * 1.2, increasing=False)

    # -- when the flat is yours
    term, loan = int(A["term_years"]), base["loan"]
    top = out["topup"]["base"]
    out["term_years"] = term
    out["topup_total"] = top * 12 * term
    out["cash_in_total"] = base["cash_needed_m"] + out["topup_total"]
    out["income_after_payoff_month"] = base["net"]["base"] / 12
    out["timeline"] = [{"year": y, "loan_left": deal_model.loan_balance(A["rate_eff"], term, loan, y * 12),
                        "paid_in": base["cash_needed_m"] + top * 12 * y, "owned_share": 1 - deal_model.loan_balance(A["rate_eff"], term, loan, y * 12) / base["price"]}
                       for y in sorted({5, 10, 15, 20, term}) if y <= term]
    out["terms"] = [{"years": t, "topup": max(0.0, -cf(term=t)), "repayment": calc(term=t)["c_mort"]} for t in (15, 20, 25)]
    return out


def _screening_message(rec, li):
    price = format(int(rec["asking_price_mad"]), ",").replace(",", " ")
    ref = (" réf. %s," % li["agency_ref"]) if li.get("agency_ref") else ""
    title = rec.get("advert_title") or rec.get("title") or ""
    fr = ("Bonjour, je suis intéressé par votre annonce « %s »,%s à %s DH.\n"
          "Avant d'organiser une visite, pourriez-vous me confirmer :\n"
          "1. Le bien est-il titré (titre foncier) ? Si oui, quel est le numéro du titre ?\n"
          "2. S'agit-il d'un bien achevé avec permis d'habiter, ou d'une vente sur plan ?\n"
          "3. L'adresse ou la localisation exacte (point Google Maps) ?\n"
          "4. La superficie exacte inscrite sur le titre (hors terrasse) et l'année de construction ?\n"
          "5. Le montant mensuel des charges de syndic ?\n"
          "6. La location de courte durée (type Airbnb) est-elle autorisée par le règlement de copropriété ?\n"
          "7. Le prix comprend-il des meubles ou de l'équipement ?\n"
          "8. Votre commission d'agence côté acheteur, TVA comprise ?\n"
          "Merci d'avance." % (title, ref, price))
    en = ("Hello, I'm interested in your listing “%s”,%s at %s DH. Before arranging a viewing, could you confirm: "
          "1. Is it titled, and what is the title number? 2. Is it finished with a certificate of occupancy, or an off-plan sale? "
          "3. The exact address or a map pin? 4. The exact surface on the title (excluding terrace) and the year built? "
          "5. The monthly service charge? 6. Do the building rules allow short-term letting? "
          "7. Does the price include any furniture or equipment? 8. Your buyer-side commission including VAT? Thank you."
          % (title, ref.replace("réf.", "ref."), price))
    return fr, en


# ---------------------------------------------------------------- history
def row_of(r):
    m, rec, fx, x = r.get("metrics") or {}, r.get("record") or {}, r.get("fx_home") or 1, r.get("extras") or {}
    return {"run_id": r["run_id"], "fx_home": fx, "nearby_ok": x.get("nearby_ok"), "nearby_n": x.get("nearby_n"),
            "topup_home": ((x.get("topup") or {}).get("base") / fx) if x.get("topup") else None, "at": r["at"], "title": rec.get("title"), "city": rec.get("city"), "area": rec.get("neighbourhood"),
            "asking_mad": rec.get("asking_price_mad"), "ask_m2": m.get("ask_m2"), "verdict": rec.get("verdict"), "verdict_label": rec.get("verdict_label"), "source": r.get("source"),
            "video_profit_home": (m.get("v_profit") or 0) / fx, "checked_profit_home": (m.get("c_profit") or 0) / fx,
            "be_occ": (m.get("be_occ_m") or {}).get("base"), "home_currency": r.get("home_currency"), "url": r.get("url"),
            "failed": bool(r.get("failed")), "error": r.get("error"), "found_by": r.get("found_by")}


def history():
    rows = []
    for f in sorted((DATA / "runs").glob("*.json"), reverse=True):
        r = _json_file(f, None)
        if r:
            rows.append(row_of(r))
    return rows


def log_failure(url, message):
    """Every link pasted is kept, including ones that could not be analysed, with the reason."""
    now = dt.datetime.now()
    c = context()
    m = re.search(r"/(?:pa|a)/(\d+)", url or "")
    run = {"run_id": "%s-%s" % (now.strftime("%Y%m%d-%H%M%S"), ("x" + m.group(1)) if m else "notread"), "at": now.isoformat(timespec="seconds"),
           "url": (url or "")[:500], "failed": True, "error": message, "source": "auto", "home_currency": c["home"], "fx_home": c["A"]["fx_home"],
           "record": {"title": "Not analysed", "verdict": "not read"}, "metrics": {}}
    (DATA / "runs").mkdir(exist_ok=True)
    (DATA / "runs" / (run["run_id"] + ".json")).write_text(json.dumps(run, ensure_ascii=False, indent=1), encoding="utf-8")
    return run


def load_run(run_id):
    if not re.fullmatch(r"[0-9]{8}-[0-9]{6}-[0-9A-Za-z]+", run_id or ""):
        return None
    return _json_file(DATA / "runs" / (run_id + ".json"), None)


# ---------------------------------------------------------------- GitHub sync
_SYNC = threading.Lock()
_last_pull = [0.0]


def _git(*args, timeout=90):
    return subprocess.run(["git", "-C", str(DATA)] + list(args), capture_output=True, text=True, timeout=timeout)


def sync(push=True, message="Update from the deal desk", paths=None):
    """Keep this folder and the GitHub repo in step. Never raises; returns a short status.
    paths: commit only these files and folders (the scout's own output) instead of everything that changed."""
    if not (DATA / ".git").exists():
        return "not linked to GitHub"
    if not _SYNC.acquire(blocking=False):
        return "sync already running"
    try:
        if push and _LOCAL_SKILL.exists():   # refresh the copies GitHub's servers run from
            eng = DATA / "engine"
            for name in ("scripts", "assets", "references"):
                shutil.copytree(_LOCAL_SKILL / name, eng / name, dirs_exist_ok=True, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
            shutil.copy2(_LOCAL_SKILL / "SKILL.md", eng / "SKILL.md")
            if _LIVE_LISTINGS.exists():
                (DATA / "data").mkdir(exist_ok=True)
                export_listings(_LIVE_LISTINGS, DATA / "data" / "listings.js")
        if push:
            if paths:
                _git("add", "-A", "--", *[x for x in paths if (DATA / x).exists()])
            else:
                _git("add", "-A")
            if _git("diff", "--cached", "--quiet").returncode != 0:
                _git("commit", "-m", message)
        pull = _git("pull", "--rebase", "--autostash", "-X", "theirs")
        _last_pull[0] = time.time()
        if pull.returncode != 0:
            _git("rebase", "--abort")
            return "could not fetch from GitHub: %s" % (pull.stderr or pull.stdout).strip()[-160:]
        if push:
            out = _git("push")
            if out.returncode != 0:
                return "saved here, not yet on GitHub: %s" % (out.stderr or out.stdout).strip()[-160:]
        return "in step with GitHub"
    except Exception as e:
        return "sync skipped: %s" % e
    finally:
        _SYNC.release()


def export_listings(src, dst):
    """Fallback copy, used only if the published atlas cannot be reached. It carries what the nearby-listing sum needs:
    rounded position, bedrooms, review count, spot price and the atlas's occupancy and revenue estimates. No ids, names or hosts."""
    m = re.search(r"=\s*(\{.*\})\s*;?\s*$", Path(src).read_text(encoding="utf-8"), flags=re.S)
    data = json.loads(m.group(1))
    items = [{"room": i.get("room"), "lat": round(i["lat"], 3), "lng": round(i["lng"], 3), "bedrooms": i.get("bedrooms"),
              "reviews": i.get("reviews"), "adr": i.get("adr"), "priceDate": i.get("priceDate"), "city": i.get("city"),
              "occ": i.get("occ"), "rev": i.get("rev"), "calOcc": i.get("calOcc"), "priceOdd": i.get("priceOdd"), "since": i.get("since")}
             for i in data.get("items", []) if i.get("lat") is not None and i.get("adr")]
    items = [{k: v for k, v in i.items() if v is not None} for i in items]
    meta = {k: data.get("meta", {}).get(k) for k in ("pulledAt", "updatedAt", "currency", "market", "calFrom", "calTo", "cities")}
    meta["note"] = "Reduced copy: positions rounded to about 100 m; no listing ids or names."
    Path(dst).write_text("// Reduced copy for the public deal desk.\nwindow.STR_LISTINGS = " + json.dumps({"meta": meta, "items": items}, separators=(",", ":")) + ";\n", encoding="utf-8")


def pull_if_stale(seconds=120):
    if time.time() - _last_pull[0] > seconds:
        return sync(push=False)
    return None
