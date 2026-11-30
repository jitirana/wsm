"""
wsm_landing.py - the data of the station landing page (a public page, e.g. https://example.org/).

WSPR numbers come from the WSM database; ADS-B numbers from the JSON files that readsb writes (aircraft.json, receiver.json).
Only public, coarse information leaves this module: counts, distances and the 4-character locator, never the exact position
of the station or any feeder ID. The result is cached for CACHE_S seconds so a busy page cannot load the Raspberry Pi.
"""
import json
import os
import threading
import time

import wsm_geo

CACHE_S = 30
_lock = threading.Lock()
_cache = {"t": 0.0, "data": None}
_rate = {"t": None, "n": None, "value": None}       # message counter of readsb between two reads -> messages per second


def _read_json(path):
    try:
        with open(path, "rb") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def adsb(json_dir):
    """-> dict(ok, aircraft, with_pos, msg_rate, farthest_km, farthest) from readsb, or dict(ok=False)."""
    ac = _read_json(os.path.join(json_dir, "aircraft.json"))
    if not ac or time.time() - float(ac.get("now", 0)) > 120:       # readsb stopped: the file is old
        return dict(ok=False)
    rx = _read_json(os.path.join(json_dir, "receiver.json")) or {}
    rlat, rlon = rx.get("lat"), rx.get("lon")
    seen = [a for a in ac.get("aircraft", []) if float(a.get("seen", 999)) < 60]
    pos = [a for a in seen if a.get("lat") is not None and float(a.get("seen_pos", 999)) < 60]
    far, far_km = None, None
    for a in pos:
        if a.get("r_dst") is not None:
            km = float(a["r_dst"]) * 1.852                           # readsb gives nautical miles
        elif rlat is not None and rlon is not None:
            km = wsm_geo.distance_bearing(float(rlat), float(rlon), float(a["lat"]), float(a["lon"]))[0]
        else:
            continue
        if far_km is None or km > far_km:
            far_km, far = km, a
    now, n = float(ac.get("now", 0)), ac.get("messages")
    if isinstance(n, (int, float)):
        if _rate["t"] is not None and now > _rate["t"] and n >= _rate["n"]:
            _rate["value"] = (n - _rate["n"]) / (now - _rate["t"])
        _rate["t"], _rate["n"] = now, n
    st = _read_json(os.path.join(json_dir, "stats.json")) or {}
    l1 = st.get("last1min") or {}
    m1 = l1.get("messages_valid", l1.get("messages"))                # the name changed between readsb versions
    if isinstance(m1, (int, float)) and m1 > 0:                       # readsb: messages in the last minute
        _rate["value"] = m1 / 60.0
    out = dict(ok=True, aircraft=len(seen), with_pos=len(pos), radio=radio_stats(st),
               msg_rate=None if _rate["value"] is None else round(_rate["value"], 1),
               farthest_km=None if far_km is None else round(far_km))
    if far:
        alt = far.get("alt_baro")
        out["farthest"] = dict(flight=(far.get("flight") or "").strip() or None,
                               alt_ft=alt if isinstance(alt, (int, float)) else None)
    return out


def _aircraft(d):
    """one aircraft record of adsb24.json, reduced to the expected fields and types (None when not usable)"""
    if not isinstance(d, dict) or not isinstance(d.get("ts"), (int, float)):
        return None
    out = dict(ts=int(d["ts"]))
    for k in ("flight", "reg", "type", "hex"):
        out[k] = str(d[k])[:12] if isinstance(d.get(k), str) and d[k] else None
    for k in ("alt_m", "speed_kmh", "km"):
        out[k] = d[k] if isinstance(d.get(k), (int, float)) and not isinstance(d.get(k), bool) else None
    p = d.get("photo")
    if isinstance(p, dict) and str(p.get("src", "")).startswith("https://t.plnspttrs.net/") \
            and str(p.get("link", "")).startswith("https://www.planespotters.net/"):
        out["photo"] = dict(src=str(p["src"])[:300], link=str(p["link"])[:300],
                            by=str(p["by"])[:60] if isinstance(p.get("by"), str) and p["by"] else None)
    else:
        out["photo"] = None
    out["route"] = _route(d.get("route"))
    pl = d.get("place")
    if isinstance(pl, dict):
        pl = {k: str(pl[k])[:60] if isinstance(pl.get(k), str) and pl[k] else None
              for k in ("city", "state", "country", "cc", "water")}
        out["place"] = pl if any(pl.values()) else None
    else:
        out["place"] = None
    return out


def _route(r):
    """dict(origin, destination) of dict(iata, icao, city, name) with short strings only, or None"""
    if not isinstance(r, dict):
        return None
    ends = []
    for k in ("origin", "destination"):
        e = r.get(k)
        if not isinstance(e, dict):
            return None
        e = {f: str(e[f])[:40] if isinstance(e.get(f), str) and e[f] else None for f in ("iata", "icao", "city", "name")}
        if not (e["iata"] or e["icao"]):
            return None
        ends.append(e)
    return dict(origin=ends[0], destination=ends[1])


def radio_stats(st):
    """the ADS-B receiver's radio numbers from readsb's stats.json (last 15 minutes), the same ones graphs1090 shows:
    dict(msg_rate, signal, peak, noise, strong_pct) or None. Nothing about the Pi (temperature, power) goes public."""
    l15 = (st or {}).get("last15min")
    if not isinstance(l15, dict):
        return None
    loc = l15.get("local") if isinstance(l15.get("local"), dict) else {}
    secs = max(1.0, float(l15.get("end", 0) or 0) - float(l15.get("start", 0) or 0)) if l15.get("end") else 900.0
    msgs = l15.get("messages_valid", l15.get("messages"))
    acc = loc.get("accepted")
    acc = sum(x for x in acc if isinstance(x, (int, float))) if isinstance(acc, list) else None
    num = lambda v: round(float(v), 1) if isinstance(v, (int, float)) and not isinstance(v, bool) and v > -100 else None
    strong = loc.get("strong_signals")
    base = acc or (msgs if isinstance(msgs, (int, float)) else None)
    return dict(msg_rate=round(msgs / secs, 1) if isinstance(msgs, (int, float)) else None,
                signal=num(loc.get("signal")), peak=num(loc.get("peak_signal")), noise=num(loc.get("noise")),
                strong_pct=round(100.0 * strong / base, 1) if isinstance(strong, (int, float)) and base else None)


def adsb24(path):
    """from tools/wsm_adsb24.py (run by a timer): dict(aircraft_24h, window_h, last_seen, farthest_ever) or {}"""
    d = _read_json(path)
    if not d or time.time() - float(d.get("updated", 0)) > 600 or not isinstance(d.get("aircraft_24h"), int):
        return {}
    out = dict(aircraft_24h=d["aircraft_24h"], window_h=d.get("window_h"))
    for src, dst in (("last", "last_seen"), ("farthest", "farthest_ever")):
        r = _aircraft(d.get(src))
        if r:
            out[dst] = r
    day = _day(d.get("day"))
    if day:
        out["day"] = day
    return out


def _num(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _day(d):
    """the "day" summary of adsb24.json, reduced to the expected fields and types (None when not usable)"""
    if not isinstance(d, dict):
        return None
    f = d.get("farthest")
    far = None
    if isinstance(f, dict) and _num(f.get("km")) is not None:
        hx = str(f.get("hex") or "").lower()
        far = dict(km=f["km"], flight=str(f["flight"])[:12] if isinstance(f.get("flight"), str) and f["flight"] else None,
                   hex=hx if len(hx) == 6 and all(c in "0123456789abcdef" for c in hx) else None,
                   ts=int(f["ts"]) if _num(f.get("ts")) is not None else None)
    airlines = [[str(a[0])[:3], int(a[1])] for a in (d.get("airlines") or [])[:4]
                if isinstance(a, list) and len(a) == 2 and isinstance(a[0], str) and _num(a[1]) is not None]
    hourly = [int(v) if _num(v) is not None else 0 for v in (d.get("hourly") or [])[:24]]
    return dict(farthest=far, airlines=airlines, hourly=hourly, flights=_num(d.get("flights")),
                hour_now=int(d["hour_now"]) if _num(d.get("hour_now")) is not None else None,
                since=int(d["since"]) if _num(d.get("since")) is not None else None)


def _spot(s):
    if not s:
        return None
    return dict(call=s.get("call"), grid=s.get("grid"), band=s.get("band"), snr=s.get("snr"), ts=s.get("ts"),
                dist_km=None if s.get("dist_km") is None else round(s["dist_km"]))


def landing(cfg, db, state):
    """-> the JSON of the landing page (cached)."""
    with _lock:
        if _cache["data"] is not None and time.time() - _cache["t"] < CACHE_S:
            return _cache["data"]
        L, st = cfg.get("landing") or {}, cfg["station"]
        own = st["callsign"]
        sm = db.summary(time.time() - 24 * 3600, own, hide_own=True)
        radios = state.snapshot() if state is not None else []
        data = dict(
            station=dict(callsign=own, grid=str(st["grid"])[:4]),
            title=L.get("title") or f"{own} radio station",
            about=L.get("about") or "", equipment=list(L.get("equipment") or []),
            links=list(L.get("links") or []), projects=list(L.get("projects") or []),
            monitor_url=L.get("monitor_url") or "", adsb_url=L.get("adsb_url") or "",
            wspr=dict(spots_24h=sm.get("spots"), stations_24h=sm.get("calls"), best_24h=_spot(sm.get("best")),
                      best_all=_spot(sm.get("best_all")),
                      bands_24h=[dict(band=b["band"], spots=b["spots"], calls=b["calls"]) for b in sm.get("bands", [])],
                      listening=[dict(name=r.get("name"), state=r.get("state"), band=r.get("band")) for r in radios]),
            adsb=dict(adsb((cfg.get("adsb") or {}).get("json_dir") or "/run/readsb"),
                      **adsb24((cfg.get("adsb") or {}).get("count_file") or "/var/www/station/adsb24.json")),
            now=int(time.time()))
        _cache.update(t=time.time(), data=data)
        return data
