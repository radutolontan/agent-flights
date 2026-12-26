#!/usr/bin/env python3
"""flightwatch - Stockholm <-> Bucharest weekend fare monitor with buy/wait advice.

Run daily (cron). Prices come from Google Flights via SerpApi (covers Wizz Air and
Norwegian). Each one-way leg is searched separately and combined per weekend.
Usage:  python flightwatch.py [--config config.json] [--mock] [--force]
"""
import argparse, json, os, sqlite3, statistics, sys, time, zlib, random
import urllib.parse, urllib.request
from datetime import date, datetime, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))


# ---------- helpers ----------
def norm(fn):
    return fn.replace(" ", "").upper()


def hm(s):
    h, m = s.split(":")
    return int(h) * 60 + int(m)


def fridays(cfg):
    d = date.fromisoformat(cfg["season_start"])
    end = date.fromisoformat(cfg["season_end"])
    while d.weekday() != 4:
        d += timedelta(days=1)
    while d <= end:
        yield d
        d += timedelta(days=7)


def legs_for(fri):
    # outbound Thu/Fri, return Sun/Mon (Mon = early-morning departure)
    return [(fri - timedelta(days=1), "out"), (fri, "out"),
            (fri + timedelta(days=2), "ret"), (fri + timedelta(days=3), "ret")]


# ---------- search providers ----------
def parse_serp(data):
    offers = []
    for o in data.get("best_flights", []) + data.get("other_flights", []):
        segs = o.get("flights", [])
        if not segs or "price" not in o:
            continue
        offers.append({
            "dep_ap": segs[0]["departure_airport"]["id"],
            "arr_ap": segs[-1]["arrival_airport"]["id"],
            "dep": datetime.strptime(segs[0]["departure_airport"]["time"], "%Y-%m-%d %H:%M"),
            "arr": datetime.strptime(segs[-1]["arrival_airport"]["time"], "%Y-%m-%d %H:%M"),
            "flights": [norm(s.get("flight_number", "")) for s in segs],
            "airline": "/".join(dict.fromkeys(s.get("airline", "?") for s in segs)),
            "stops": len(segs) - 1,
            "dur": o.get("total_duration", 0),
            "price": o["price"],
        })
    return offers


def serp_search(day, dirn, cfg):
    key = os.environ.get("SERPAPI_KEY")
    if not key:
        sys.exit("Set SERPAPI_KEY (https://serpapi.com) or run with --mock")
    dep, arr = (cfg["origins"], cfg["dests"]) if dirn == "out" else (cfg["dests"], cfg["origins"])
    q = {"engine": "google_flights", "departure_id": ",".join(dep), "arrival_id": ",".join(arr),
         "outbound_date": day.isoformat(), "type": 2, "currency": cfg["currency"], "hl": "en",
         "stops": 2 if cfg["max_stops"] >= 1 else 1, "max_duration": cfg["max_oneway_minutes"],
         "api_key": key}
    url = "https://serpapi.com/search.json?" + urllib.parse.urlencode(q)
    try:
        with urllib.request.urlopen(url, timeout=60) as r:
            return parse_serp(json.load(r))
    except Exception as e:  # not on sale yet / transient error -> treat as no offers
        print(f"  ! search failed {dirn} {day}: {e}", file=sys.stderr)
        return []


def mock_search(day, dirn, cfg):
    rnd = random.Random(zlib.crc32(f"{day}{dirn}".encode()) ^ int(time.time() // 86400))
    wd = day.weekday()
    def mk(h, m, o, d, fl, price, dur=170, stops=0, air="Wizz Air"):
        dep = datetime(day.year, day.month, day.day, h, m)
        return {"dep_ap": o, "arr_ap": d, "dep": dep, "arr": dep + timedelta(minutes=dur),
                "flights": fl, "airline": air, "stops": stops, "dur": dur,
                "price": int(price * 0.09 * rnd.uniform(0.8, 1.4))}
    out = []
    if dirn == "out":
        if wd == 3: out += [mk(18, 40, "ARN", "OTP", ["SK1234"], 700, air="SAS"), mk(21, 0, "NYO", "BBU", ["FR1111"], 520)]
        if wd == 4: out += [mk(19, 40, "NYO", "OTP", ["W43236"], 480), mk(15, 20, "ARN", "OTP", ["D84545"], 640, air="Norwegian"),
                            mk(8, 0, "ARN", "OTP", ["LH801", "LH1660"], 560, dur=380, stops=1, air="Lufthansa"),
                            mk(9, 0, "ARN", "BBU", ["X1", "X2"], 400, dur=500, stops=1)]
    else:
        if wd == 6: out += [mk(16, 5, "OTP", "ARN", ["SK1235"], 700, air="SAS"), mk(20, 30, "BBU", "NYO", ["FR1112"], 540)]
        if wd == 0: out += [mk(2, 10, "OTP", "NYO", ["W43235"], 450), mk(1, 50, "OTP", "ARN", ["D84546"], 600, air="Norwegian")]
    return out


def apply_discount(o, cfg):
    """Subtract membership discounts (e.g. Wizz Discount Club) from a one-way leg price."""
    o["disc"] = 0
    for d in cfg.get("discounts", []):
        if o["flights"] and all(f.startswith(tuple(d["carriers"])) for f in o["flights"]):
            o["disc"] = min(d["amount"], o["price"])
            o["price"] -= o["disc"]
            break
    return o


# ---------- rules ----------
def leg_ok(o, dirn, cfg):
    if dirn == "out" and not (o["dep_ap"] in cfg["origins"] and o["arr_ap"] in cfg["dests"]): return False
    if dirn == "ret" and not (o["dep_ap"] in cfg["dests"] and o["arr_ap"] in cfg["origins"]): return False
    if o["stops"] > cfg["max_stops"] or o["dur"] > cfg["max_oneway_minutes"]: return False
    wd, t = o["dep"].weekday(), o["dep"].hour * 60 + o["dep"].minute
    if dirn == "out":
        return (wd == 3 and t >= hm(cfg["thu_after"])) or wd == 4
    return (wd == 6 and t >= hm(cfg["sun_after"])) or (wd == 0 and t < hm(cfg["mon_before"]))


def describe(o):
    extra = ""
    if o["stops"]:
        extra = f" ({o['stops']} stop, {o['dur'] // 60}h{o['dur'] % 60:02d})"
    return (f"{o['dep']:%a %d %b %H:%M} {o['dep_ap']}>{o['arr_ap']} "
            f"{'+'.join(o['flights'])}{extra} {o['price']}"
            f"{' (WDC -%d)' % o['disc'] if o.get('disc') else ''}")


# ---------- storage ----------
def db_open(path):
    c = sqlite3.connect(path)
    c.executescript("""
    CREATE TABLE IF NOT EXISTS queried(day TEXT, dir TEXT, ts TEXT, PRIMARY KEY(day,dir));
    CREATE TABLE IF NOT EXISTS obs(ts TEXT, dir TEXT, day TEXT, dep_ap TEXT, arr_ap TEXT, dep TEXT,
        arr TEXT, flights TEXT, airline TEXT, stops INT, dur INT, price INT, disc INT);
    CREATE TABLE IF NOT EXISTS best(ts TEXT, fri TEXT, total INT, desc TEXT);
    CREATE TABLE IF NOT EXISTS notified(fri TEXT PRIMARY KEY, total INT);
    """)
    return c


def latest_offers(c, day, dirn):
    rows = c.execute("""SELECT dir,day,dep_ap,arr_ap,dep,arr,flights,airline,stops,dur,price,disc FROM obs
        WHERE dir=? AND day=? AND ts=(SELECT ts FROM queried WHERE day=? AND dir=?)""",
                     (dirn, str(day), str(day), dirn)).fetchall()
    return [{"dep_ap": r[2], "arr_ap": r[3], "dep": datetime.fromisoformat(r[4]), "arr": datetime.fromisoformat(r[5]),
             "flights": r[6].split("+"), "airline": r[7], "stops": r[8], "dur": r[9], "price": r[10], "disc": r[11] or 0} for r in rows]


# ---------- decision ----------
def decide(total, prior, days_out, cfg):
    if total is None:
        return "N/A", "no valid itinerary on sale (yet)"
    n = len(prior)
    thin = " (little history yet)" if n < 4 else ""
    if total <= cfg["target_roundtrip"]:
        return "BUY", f"at/below your target {cfg['target_roundtrip']}{thin}"
    if n >= 4 and total <= min(prior) and total < statistics.median(prior) * 0.9:
        return "BUY", "lowest seen so far and 10%+ under typical"
    if days_out <= 28 and (not prior or total <= statistics.median(prior) * 1.1):
        return "BUY", "inside 4 weeks - low-cost fares rarely fall from here"
    why = "above target"
    if prior: why += f"; lowest seen {min(prior)}"
    return "WAIT", why + thin


def notify(cfg, title, body):
    topic = os.environ.get("NTFY_TOPIC") or cfg.get("ntfy_topic")
    if not topic: return
    req = urllib.request.Request(f"https://ntfy.sh/{topic}", data=body.encode(), headers={"Title": title})
    try: urllib.request.urlopen(req, timeout=20)
    except Exception as e: print("ntfy failed:", e, file=sys.stderr)


# ---------- main ----------
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=os.path.join(HERE, "config.json"))
    ap.add_argument("--mock", action="store_true", help="fake data, for testing")
    ap.add_argument("--force", action="store_true", help="ignore refresh intervals")
    a = ap.parse_args()
    cfg = json.load(open(a.config))
    # one database per currency, so price history is never mixed across currencies
    c = db_open(os.path.join(HERE, f"flightwatch_{'mock_' if a.mock else ''}{cfg['currency']}.db"))
    search = mock_search if a.mock else serp_search
    now = datetime.now(); ts = now.isoformat(timespec="seconds"); today = now.date()
    calls = 0

    for fri in fridays(cfg):
        days_out = (fri - today).days
        interval = timedelta(days=cfg["near_refresh_days"] if days_out <= cfg["near_window_days"] else cfg["far_refresh_days"])
        for day, dirn in legs_for(fri):
            if day < today: continue
            r = c.execute("SELECT ts FROM queried WHERE day=? AND dir=?", (str(day), dirn)).fetchone()
            if r and not a.force and now - datetime.fromisoformat(r[0]) < interval: continue
            offers = [o for o in (apply_discount(x, cfg) for x in search(day, dirn, cfg)) if leg_ok(o, dirn, cfg)]
            calls += 1
            c.execute("DELETE FROM queried WHERE day=? AND dir=?", (str(day), dirn))
            c.execute("INSERT INTO queried VALUES(?,?,?)", (str(day), dirn, ts))
            c.executemany("INSERT INTO obs VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                          [(ts, dirn, str(day), o["dep_ap"], o["arr_ap"], o["dep"].isoformat(), o["arr"].isoformat(),
                            "+".join(o["flights"]), o["airline"], o["stops"], o["dur"], o["price"], o["disc"]) for o in offers])
    c.commit()

    lines = [f"# Flight watch {now:%Y-%m-%d %H:%M}  ({calls} searches this run)\n",
             "| Fri | Days | Best round trip | Signal | Why |", "|---|---|---|---|---|"]
    details, alerts = [], []
    for fri in fridays(cfg):
        days_out = (fri - today).days
        if days_out < -1: continue
        outs = [(o, d) for d in (fri - timedelta(days=1), fri) for o in latest_offers(c, d, "out")]
        rets = [(o, d) for d in (fri + timedelta(days=2), fri + timedelta(days=3)) for o in latest_offers(c, d, "ret")]
        total, desc = None, ""
        if outs and rets:
            bo, br = min(outs, key=lambda x: x[0]["price"])[0], min(rets, key=lambda x: x[0]["price"])[0]
            total = bo["price"] + br["price"]
            desc = f"OUT {describe(bo)}  |  RET {describe(br)}"
        prior = [r[0] for r in c.execute("SELECT total FROM best WHERE fri=? AND ts<?", (str(fri), ts))]
        last = c.execute("SELECT total FROM best WHERE fri=? ORDER BY ts DESC LIMIT 1", (str(fri),)).fetchone()
        if total is not None and (not last or last[0] != total):
            c.execute("INSERT INTO best VALUES(?,?,?,?)", (ts, str(fri), total, desc))
        sig, why = decide(total, prior, days_out, cfg)
        lines.append(f"| {fri:%a %d %b %Y} | {days_out} | {total if total else '-'} {cfg['currency'] if total else ''} | **{sig}** | {why} |")
        d = [f"### {fri:%d %b %Y}", f"Best: {desc or 'none'}"]
        for g in cfg["watch"]:
            go = [x for x in outs if g["out"] in x[0]["flights"]]
            gr = [x for x in rets if g["ret"] in x[0]["flights"]]
            if go and gr:
                po, pr = min(x[0]["price"] for x in go), min(x[0]["price"] for x in gr)
                d.append(f"- {g['name']}: {po} + {pr} = **{po + pr}**")
            else:
                d.append(f"- {g['name']}: " + ("outbound flight not found" if not go else "return flight not found"))
        details.append("\n".join(d))
        if sig == "BUY":
            n = c.execute("SELECT total FROM notified WHERE fri=?", (str(fri),)).fetchone()
            if not n or total < n[0]:
                alerts.append(f"BUY {fri:%a %d %b}: {total} {cfg['currency']} - {why}")
                c.execute("INSERT OR REPLACE INTO notified VALUES(?,?)", (str(fri), total))
    c.commit()
    report = "\n".join(lines) + "\n\n## Details\n\n" + "\n\n".join(details) + "\n"
    open(os.path.join(HERE, "report_mock.md" if a.mock else "report.md"), "w").write(report)
    print(report)
    if alerts and not a.mock:
        notify(cfg, "Flight watch: buy signal", "\n".join(alerts))


if __name__ == "__main__":
    main()
