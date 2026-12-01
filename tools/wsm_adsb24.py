#!/usr/bin/env python3
"""How many different aircraft the ADS-B receiver saw in the last 24 hours, for the station landing page.

usage:  python3 tools/wsm_adsb24.py [--json-dir /run/readsb] [--state ~/wsm/data/adsb24_state.json]
                                     [--out /var/www/station/adsb24.json]
Run once a minute (deploy/wsm-adsb24.timer). Each run reads readsb's aircraft.json, remembers when every aircraft
(ICAO hex address) was last heard, forgets the ones older than 24 h, and writes
  {"aircraft_24h": N, "window_h": hours covered (< 24 right after the first start), "updated": unix time,
   "last": the last aircraft heard, "farthest": the farthest aircraft ever heard with a position}
"last" and "farthest" are dict(ts, flight, reg, type, hex, alt_m, speed_kmh[, km], photo, route); they stay after the aircraft
is gone. "photo" is a thumbnail of that airframe from planespotters.net's public API, dict(src, link, by), or None.
planespotters.net only answers servers that send a descriptive User-Agent with a contact URL or e-mail, so the Pi looks
photos up only with --contact (e.g. --contact https://example.org/contact); without it the landing page looks the photo up
itself from the visitor's browser. Lookups happen only when "last" or "farthest" changes to an aircraft not asked about
recently (cached in the state file); the page shows the photo with the photographer's credit and a link to it.
"route" is the scheduled route of the flight number from adsbdb.com (ADS-B itself carries no origin or destination):
dict(origin, destination) of dict(iata, icao, city, name), or None; cached a day per flight number (--no-routes: off).
"place" is where the aircraft was when heard, from OpenStreetMap's Nominatim (only with --contact; --no-places: off):
dict(city, state, country, cc) or dict(water). The aircraft position itself stays in the state file ("_" keys), out of
adsb24.json.
The state file keeps only what the aircraft broadcast (and the distance in km); nothing about the station position.
"""
import argparse
import json
import math
import re
import os
import tempfile
import time
import urllib.request

DAY = 86400
PHOTO_API = "https://api.planespotters.net/pub/photos/hex/{}"
PHOTO_SRC = "https://t.plnspttrs.net/"                   # thumbnails (allowed in the page's Content-Security-Policy)
PHOTO_LINK = "https://www.planespotters.net/"
PHOTO_KEEP = 7 * DAY                                    # ask again after a week (a newer photo may exist)
PHOTO_MISS = DAY                                        # no photo of this aircraft: ask again after a day
PHOTO_RETRY = 600                                       # the lookup failed (network, timeout): ask again in 10 minutes
PHOTO_CACHE = 300                                       # aircraft kept in the cache
ROUTE_API = "https://api.adsbdb.com/v0/callsign/{}"     # scheduled route of a flight number (adsbdb.com, no key)
ROUTE_KEEP = DAY                                        # routes change with the schedule: ask again after a day
PLACE_API = ("https://nominatim.openstreetmap.org/reverse?format=jsonv2&zoom=10&addressdetails=1&accept-language=en"
             "&lat={:.2f}&lon={:.2f}")                 # OpenStreetMap's reverse geocoder (needs a contact; 1 request/s max)
MAX_KM = 600            # beyond the radio horizon of an airliner seen from the ground: a bad position, not a record


def _ident(a):
    def txt(k):
        v = a.get(k)
        return (str(v).strip()[:12] or None) if v is not None else None
    return dict(flight=txt("flight"), reg=txt("r"), type=txt("t"), hex=(txt("hex") or "").lower() or None)


def _alt_m(a):
    alt = a.get("alt_baro", a.get("alt_geom"))                         # alt_baro is the string "ground" on the ground
    return round(alt * 0.3048) if isinstance(alt, (int, float)) else None


def _speed_kmh(a):
    gs = a.get("gs")
    return round(gs * 1.852) if isinstance(gs, (int, float)) else None


def _dist_km(a, receiver):
    if a.get("r_dst") is not None:
        return float(a["r_dst"]) * 1.852                                   # readsb gives nautical miles
    rx = receiver or {}
    if rx.get("lat") is None or rx.get("lon") is None or a.get("lat") is None or a.get("lon") is None:
        return None
    r = math.pi / 180
    la1, lo1, la2, lo2 = float(rx["lat"]) * r, float(rx["lon"]) * r, float(a["lat"]) * r, float(a["lon"]) * r
    h = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
    return 12742.0 * math.asin(math.sqrt(h))


def update(state, aircraft_json, now=None, receiver=None):
    """state: {"first": ts, "seen": {hex: ts}, "last": {...}, "farthest": {...}} (changed in place) -> (count, window_h)"""
    now = float(now if now is not None else time.time())
    seen = state.setdefault("seen", {})
    state.setdefault("first", now)
    if "hours_first" not in state:                # when the per-hour counts started (older versions had none)
        state["hours_first"] = min([float(k) for k in state.get("hours") or {}] + [now])
    if aircraft_json and now - float(aircraft_json.get("now", 0)) < 120:      # readsb is running
        live = []
        for a in aircraft_json.get("aircraft", []):
            h = str(a.get("hex") or "").lower()
            if h and not h.startswith("~") and float(a.get("seen", 999)) < 60:  # "~": non-ICAO (TIS-B) ids, not aircraft
                seen[h] = now
                live.append(a)
        if live:
            # the last aircraft heard: the freshest one that sent its flight number, else the freshest one
            a = min(live, key=lambda a: (not (a.get("flight") or "").strip(), float(a.get("seen", 999))))
            state["last"] = dict(ts=int(now - float(a.get("seen", 0))), **_ident(a), alt_m=_alt_m(a),
                                 speed_kmh=_speed_kmh(a))
            if a.get("lat") is not None and a.get("lon") is not None and float(a.get("seen_pos", 999)) < 60:
                # where it was, for the place name; "_" keys stay in the state file (see public())
                state["last"].update(_lat=float(a["lat"]), _lon=float(a["lon"]), _km=_dist_km(a, receiver),
                                     _trk=_track(a))
        info, hours = state.setdefault("info", {}), state.setdefault("hours", {})
        hour = hours.setdefault(str(int(now // 3600 * 3600)), [])
        for a in live:                                                    # per aircraft of the last 24 h, for "day"
            h = str(a.get("hex")).lower()
            i = info.setdefault(h, {})
            f = (a.get("flight") or "").strip()[:12]
            if f:
                i["f"] = f
            if h not in hour:
                hour.append(h)
        best = state.get("farthest") or {}
        for a in live:
            if a.get("lat") is None or float(a.get("seen_pos", 999)) >= 60:
                continue
            km = _dist_km(a, receiver)
            if km is None or km > MAX_KM:
                continue
            i = info[str(a.get("hex")).lower()]
            if km > float(i.get("km", -1)):
                i["km"], i["kt"] = round(km, 1), int(now - float(a.get("seen_pos", 0)))
            if km > float(best.get("km", -1)):
                best = dict(ts=int(now - float(a.get("seen_pos", 0))), km=round(km, 1), **_ident(a), alt_m=_alt_m(a),
                            speed_kmh=_speed_kmh(a), _lat=float(a["lat"]), _lon=float(a["lon"]), _km=km,
                            _trk=_track(a))
        if best:
            state["farthest"] = best
    for h in [h for h, t in seen.items() if now - t > DAY]:
        del seen[h]
    info = state.get("info") or {}
    for h in [h for h in info if h not in seen]:
        del info[h]
    hours = state.get("hours") or {}
    for k in [k for k in hours if now - float(k) >= DAY]:
        del hours[k]
    window = min(DAY, now - float(state["first"])) / 3600.0
    return len(seen), round(window, 1)


AIRLINE = re.compile(r"^([A-Z]{3})[0-9]")         # airline flight numbers: 3-letter ICAO airline code + digits


def day_summary(state, now=None):
    """the last 24 h for the first card: dict(farthest, airlines, hourly, flights)"""
    now = float(now if now is not None else time.time())
    info, hours = state.get("info") or {}, state.get("hours") or {}
    far_hex = max((h for h, i in info.items() if i.get("km") is not None), key=lambda h: info[h]["km"], default=None)
    far = info[far_hex] if far_hex else None
    count = {}
    for i in info.values():
        m = AIRLINE.match(i.get("f") or "")
        if m:
            count[m.group(1)] = count.get(m.group(1), 0) + 1
    top = sorted(count.items(), key=lambda kv: (-kv[1], kv[0]))[:4]
    cur = int(now // 3600 * 3600)
    hourly = [len(hours.get(str(cur - k * 3600), [])) for k in range(23, -1, -1)]
    return dict(farthest=None if far is None else dict(flight=far.get("f"), hex=far_hex, km=far["km"], ts=far.get("kt")),
                airlines=[[c, n] for c, n in top], hourly=hourly, flights=sum(1 for i in info.values() if i.get("f")),
                hour_now=cur, since=int(state.get("hours_first", now)))


def _fetch(url, contact=None):
    ua = f"WSM-adsb24/1.0 (+{contact})" if contact else "WSM-adsb24/1.0"
    req = urllib.request.Request(url, headers={"User-Agent": ua, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=6) as r:
        return json.loads(r.read(200_000))


def photo_from(answer):
    """planespotters.net answer -> dict(src, link, by) or None (only https thumbnails and photo pages of planespotters)"""
    try:
        p = (answer or {}).get("photos")[0]
        src = str((p.get("thumbnail_large") or p.get("thumbnail") or {}).get("src") or "")
        link, by = str(p.get("link") or ""), str(p.get("photographer") or "").strip()
    except (TypeError, IndexError, AttributeError):
        return None
    if not src.startswith(PHOTO_SRC) or not link.startswith(PHOTO_LINK) or len(src) > 300 or len(link) > 300:
        return None
    return dict(src=src, link=link, by=by[:60] or None)


def attach_photos(state, now, fetch):
    """add "photo" to state["last"] and state["farthest"], asking planespotters.net only on a cache miss"""
    now = float(now if now is not None else time.time())
    cache = state.setdefault("photos", {})
    for key in ("last", "farthest"):
        rec = state.get(key)
        h = (rec or {}).get("hex")
        if not h:
            continue
        c = cache.get(h)
        wait = PHOTO_KEEP if (c or {}).get("p") else PHOTO_RETRY if (c or {}).get("err") else PHOTO_MISS
        if c is None or now - float(c.get("t", 0)) > wait:
            try:
                c = dict(t=now, p=photo_from(fetch(PHOTO_API.format(h))))
            except Exception:                    # no internet, timeout, refused: not "no photo", so ask again soon
                c = dict(t=now, p=(c or {}).get("p"), err=True)
            cache[h] = c
        rec["photo"] = c.get("p")
    if len(cache) > PHOTO_CACHE:                # forget the oldest lookups
        for h in sorted(cache, key=lambda k: cache[k].get("t", 0))[:len(cache) - PHOTO_CACHE]:
            del cache[h]


_LOWER = {"de", "da", "do", "das", "dos", "e", "del", "la", "las", "los", "y", "di", "du", "des", "van", "von"}


def tidy_place(name):
    """'Rio De Janeiro' -> 'Rio de Janeiro', 'São José Dos Campos' -> 'São José dos Campos' (connectors in lower case)"""
    words = (name or "").split()
    return " ".join(w if i == 0 or w.lower() not in _LOWER else w.lower() for i, w in enumerate(words)) or None


def _track(a):
    t = a.get("track", a.get("true_heading", a.get("mag_heading")))
    return float(t) % 360 if isinstance(t, (int, float)) and not isinstance(t, bool) else None


ROUTE_OFF_KM = 300          # farther than this from the line origin -> destination: not on that route


def _gc(lat1, lon1, lat2, lon2):
    """great circle: (distance in km, initial bearing in degrees) from point 1 to point 2"""
    r = math.pi / 180
    p1, p2, dl = lat1 * r, lat2 * r, (lon2 - lon1) * r
    h = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    d = 2 * 6371.0 * math.asin(min(1.0, math.sqrt(h)))
    b = math.atan2(math.sin(dl) * math.cos(p2), math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl))
    return d, (b / r) % 360


def route_plausible(rec, route):
    """True when the aircraft (rec: _lat, _lon, _trk) is on the route: near the line between the airports, between them,
    and heading for the destination. False (route of another leg, or no position to check it) otherwise."""
    if not route or rec.get("_lat") is None or rec.get("_lon") is None:
        return False
    o, d = route.get("origin") or {}, route.get("destination") or {}
    if None in (o.get("lat"), o.get("lon"), d.get("lat"), d.get("lon")):
        return False
    lat, lon = rec["_lat"], rec["_lon"]
    d12, b12 = _gc(o["lat"], o["lon"], d["lat"], d["lon"])
    d13, b13 = _gc(o["lat"], o["lon"], lat, lon)
    d23, _ = _gc(d["lat"], d["lon"], lat, lon)
    xt = abs(math.asin(max(-1.0, min(1.0, math.sin(d13 / 6371.0) * math.sin(math.radians(b13 - b12))))) * 6371.0)
    if xt > ROUTE_OFF_KM or d13 > d12 + ROUTE_OFF_KM or d23 > d12 + ROUTE_OFF_KM:
        return False
    trk = rec.get("_trk")
    if trk is not None and d23 > 50:                       # close to the destination the heading says little
        _, to_dest = _gc(lat, lon, d["lat"], d["lon"])
        if abs((to_dest - trk + 540) % 360 - 180) > 90:     # flying away from the destination: the other leg
            return False
    return True


def route_from(answer):
    """adsbdb.com answer -> dict(origin, destination), each dict(iata, icao, city, name), or None"""
    try:
        fr = (answer or {}).get("response", {}).get("flightroute")
        ends = [fr["origin"], fr["destination"]]
    except (TypeError, KeyError, AttributeError):
        return None

    def end(e):
        if not isinstance(e, dict):
            return None
        out = {k: (str(e[src]).strip()[:40] or None) if isinstance(e.get(src), str) else None
               for k, src in (("iata", "iata_code"), ("icao", "icao_code"), ("city", "municipality"), ("name", "name"))}
        out["city"], out["name"] = tidy_place(out["city"]), tidy_place(out["name"])
        for k in ("latitude", "longitude"):                    # airport position, to check the route against the flight
            out[k[:3]] = float(e[k]) if isinstance(e.get(k), (int, float)) and not isinstance(e.get(k), bool) else None
        return out if out["iata"] or out["icao"] else None
    o, d = end(ends[0]), end(ends[1])
    return dict(origin=o, destination=d) if o and d else None


def attach_routes(state, now, fetch):
    """add "route" to state["last"] and state["farthest"] from their flight numbers, asking only on a cache miss"""
    cache = state.setdefault("routes", {})
    for key in ("last", "farthest"):
        rec = state.get(key)
        cs = ((rec or {}).get("flight") or "").upper()
        if not AIRLINE.match(cs) or not cs.isalnum():          # only airline flight numbers have a route
            if rec is not None:
                rec["route"] = None
            continue
        c = cache.get(cs)
        if c is None or now - float(c.get("t", 0)) > ROUTE_KEEP:
            r = None
            # aircraft often send "IBE0268" while route databases know "IBE268": try without the leading zeros too
            for q in dict.fromkeys((cs, cs[:3] + (cs[3:].lstrip("0") or "0"))):
                try:
                    r = route_from(fetch(ROUTE_API.format(q)))
                except Exception:                # 404 (unknown flight), no internet, timeout: no route line
                    r = None
                if r:
                    break
            if r is None and c is not None:
                r = c.get("r")
            cache[cs] = c = dict(t=now, r=r)
        r = c.get("r")
        # flight numbers are reused for other legs: show the route only when this flight is really flying it
        rec["route"] = r if route_plausible(rec, r) else None
    for cs in [cs for cs, c in cache.items() if now - float(c.get("t", 0)) > 2 * DAY]:
        del cache[cs]


def place_from(answer, lat, lon):
    """Nominatim answer -> dict(city, state, country, cc) or dict(water) (nothing on land there: the sea), or None"""
    if not isinstance(answer, dict):
        return None
    if answer.get("error"):                                    # "Unable to geocode": open water
        return dict(water="Atlantic Ocean" if -60 < lon < -10 and -40 < lat < 15 else "open water")
    ad = answer.get("address")
    if not isinstance(ad, dict):
        return None
    def txt(*keys):
        for k in keys:
            if isinstance(ad.get(k), str) and ad[k].strip():
                return ad[k].strip()[:60]
        return None
    p = dict(city=txt("city", "town", "village", "municipality", "county"), state=txt("state", "region"),
             country=txt("country"), cc=(txt("country_code") or "").lower()[:2] or None)
    return p if p["city"] or p["state"] or p["country"] else None


def attach_places(state, now, fetch):
    """add "place" (where the aircraft was) to state["last"] and state["farthest"], asking only on a cache miss"""
    cache = state.setdefault("places", {})
    for key in ("last", "farthest"):
        rec = state.get(key)
        if rec is None:
            continue
        lat, lon = rec.get("_lat"), rec.get("_lon")
        if lat is None or lon is None:
            rec["place"] = None
            continue
        k = f"{lat:.2f},{lon:.2f}"
        c = cache.get(k)
        if c is None or now - float(c.get("t", 0)) > (30 * DAY if c.get("p") else DAY):
            try:
                p = place_from(fetch(PLACE_API.format(lat, lon)), lat, lon)
            except Exception:                    # no internet, timeout: no place line
                p = (c or {}).get("p")
            cache[k] = c = dict(t=now, p=p)
        rec["place"] = dict(c["p"]) if c.get("p") else None
    if len(cache) > 500:
        for k in sorted(cache, key=lambda k: cache[k].get("t", 0))[:len(cache) - 500]:
            del cache[k]


def public(rec):
    """a record without its "_" keys (position of the aircraft, distance): what adsb24.json shows"""
    return None if rec is None else {k: v for k, v in rec.items() if not k.startswith("_")}


def _read(path):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _write(path, obj, mode=0o644):
    d = os.path.dirname(path) or "."
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".tmp_")
    with os.fdopen(fd, "w") as f:
        json.dump(obj, f, separators=(",", ":"))
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def main():
    ap = argparse.ArgumentParser(description="aircraft seen in the last 24 h (for the landing page)")
    ap.add_argument("--json-dir", default="/run/readsb")
    ap.add_argument("--state", default="~/wsm/data/adsb24_state.json")
    ap.add_argument("--out", default="/var/www/station/adsb24.json")
    ap.add_argument("--contact", help="URL or e-mail sent to planespotters.net to look aircraft photos up from the Pi "
                                      "(without it the landing page looks them up from the visitor's browser)")
    ap.add_argument("--no-routes", action="store_true", help="do not look flight routes up on adsbdb.com")
    ap.add_argument("--no-places", action="store_true", help="do not look place names up on OpenStreetMap (Nominatim)")
    a = ap.parse_args()
    state_path = os.path.expanduser(a.state)
    os.makedirs(os.path.dirname(state_path), exist_ok=True)
    state = _read(state_path) or {}
    now = time.time()
    n, window = update(state, _read(os.path.join(a.json_dir, "aircraft.json")), now,
                       _read(os.path.join(a.json_dir, "receiver.json")))
    if a.contact:
        attach_photos(state, now, lambda url: _fetch(url, a.contact))
    if not a.no_routes:
        attach_routes(state, now, lambda url: _fetch(url, a.contact))
    if a.contact and not a.no_places:                  # OpenStreetMap's geocoder asks for a contact in the User-Agent
        attach_places(state, now, lambda url: _fetch(url, a.contact))
    _write(state_path, state, 0o600)
    _write(os.path.expanduser(a.out), dict(aircraft_24h=n, window_h=window, updated=int(now),
                                           last=public(state.get("last")), farthest=public(state.get("farthest")),
                                           day=day_summary(state, now)))


if __name__ == "__main__":
    main()
