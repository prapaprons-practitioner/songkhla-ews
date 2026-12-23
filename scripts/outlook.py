"""แนวโน้มฝน 7–14 วัน (ทดลอง): พยากรณ์รายวันของ 3 แบบจำลอง + พยากรณ์แบบกลุ่ม (ensemble) บอกเป็นโอกาส

- ดึงทุก `every_hours` ชั่วโมง (ไม่ใช่ทุกรอบ) จาก Open-Meteo ที่จุดกึ่งกลางอำเภอเดียวกับระบบหลัก
- แบบจำลองเดี่ยว (ECMWF, GFS, ICON): ฝนรายวัน 07:00–07:00 น. เท่าที่แต่ละตัวพยากรณ์ได้ (ICON สั้นกว่า)
- พยากรณ์แบบกลุ่ม: ECMWF ENS / GFS ENS หลายสิบชุด → ค่ากลาง ช่วง 10–90% และ "กี่ % ของชุดพยากรณ์"
  ที่เห็นฝนวันเดียว ≥ day_mm หรือฝน 3 วันติดกัน ≥ three_day_mm
- สัญญาณล่วงหน้า (ไม่ใช่ระดับเตือนภัยรายตำบล): เฝ้าดู / สูง ตามโอกาสข้างต้น
  ระดับเตือนภัยรายตำบลยังใช้กติกาเดิมในช่วง 3 วัน ซึ่งเป็นช่วงที่พยากรณ์แม่นพอจะสั่งให้ลงมือทำ
- บันทึกสัญญาณที่ออกแต่ละวันไว้ใน outlook_log เพื่อตรวจย้อนหลังว่าแม่นแค่ไหน
- (fix18) ความเสี่ยงรวม = สัดส่วนชุดพยากรณ์ที่ฝน 3 วันเกิน "ฝนที่พื้นที่รับไหว" (readiness.py) หลังหักฝนที่ตกก่อนหน้าในชุดเดียวกัน
  ขั้นล่วงหน้า: เฝ้าดู (≥ watch_prob, อีก ≥ 4 วัน) / เตรียมพร้อม (≥ high_prob, อีก 4–7 วัน) ต้องมีแบบจำลองอย่างน้อย 2 ค่ายเห็นตรงกัน
  และต้องเห็นติดกัน 2 รอบโดยวันไม่เลื่อนเกิน 1 วัน · ส่งแจ้งเตือนไปหัวข้อ ntfy แยก (NTFY_TOPIC_OUTLOOK) รวมข้อความยกเลิก/ส่งต่อ
"""
from datetime import datetime, timedelta

from common import ICT, iso, parse_iso

API = "https://api.open-meteo.com/v1/forecast"
ENS = "https://ensemble-api.open-meteo.com/v1/ensemble"


def _rain_days(times, vals):
    """Hourly series → {rain day 'YYYY-MM-DD': mm} with the rain day running 07:00–07:00; partial days dropped."""
    acc, cnt = {}, {}
    for t, v in zip(times or [], vals or []):
        if v is None:
            continue
        dt = datetime.fromisoformat(t)
        day = (dt - timedelta(hours=7)).strftime("%Y-%m-%d")
        acc[day] = acc.get(day, 0.0) + v
        cnt[day] = cnt.get(day, 0) + 1
    return {d: round(v, 1) for d, v in acc.items() if cnt[d] >= 20}


def _pct(xs, q):
    xs = sorted(xs)
    if not xs:
        return None
    k = (len(xs) - 1) * q
    lo, hi = int(k), min(int(k) + 1, len(xs) - 1)
    return round(xs[lo] + (xs[hi] - xs[lo]) * (k - lo), 1)


def fetch(ctx, admin):
    c = ctx.cfg.get("outlook", {})
    acs = [a["amphoe"] for a in c["areas"].values()]
    amph = {a["ac"]: a for a in admin["amphoes"] if a["ac"] in acs}
    pts = [amph[ac] for ac in acs if ac in amph]
    lat = ",".join(str(a["lat"]) for a in pts)
    lon = ",".join(str(a["lon"]) for a in pts)
    out = {"fetched_at": iso(ctx.now), "areas": {}, "notes": []}
    for p in pts:
        out["areas"][p["ac"]] = {"det": {}, "ens": {}}
    # single models, as far as each one reaches
    for m in ctx.cfg["open_meteo"]["models"]:
        url = f"{API}?latitude={lat}&longitude={lon}&hourly=precipitation&models={m}&forecast_days={c.get('days', 16)}&timezone=Asia%2FBangkok"
        try:
            d = ctx.fetch(f"outlook_{m}", url)
        except Exception as e:  # noqa: BLE001
            out["notes"].append(f"{m}: {str(e)[:120]}")
            continue
        for p, loc in zip(pts, d if isinstance(d, list) else [d]):
            h = (loc or {}).get("hourly", {})
            vals = h.get("precipitation") or h.get(f"precipitation_{m}")
            out["areas"][p["ac"]]["det"][m] = _rain_days(h.get("time"), vals)
    # ensembles: every member's daily rain
    for m in c.get("ensemble_models", []):
        d, err = None, None
        for nd in (c.get("ensemble_days", 15), 10, 7):  # a model that reaches less far may refuse a long window
            url = f"{ENS}?latitude={lat}&longitude={lon}&hourly=precipitation&models={m}&forecast_days={nd}&timezone=Asia%2FBangkok"
            try:
                d = ctx.fetch(f"outlook_ens_{m}", url)
                break
            except Exception as e:  # noqa: BLE001
                err = e
                if ctx.fixtures:
                    break
        if d is None:
            out["notes"].append(f"ensemble {m}: {str(err)[:120]}")
            continue
        for p, loc in zip(pts, d if isinstance(d, list) else [d]):
            h = (loc or {}).get("hourly", {})
            members = [v for k, v in h.items() if k.startswith("precipitation")]
            out["areas"][p["ac"]]["ens"][m] = [_rain_days(h.get("time"), v) for v in members]
    return out


FAMILY = {"ecmwf_ifs025": "ECMWF", "gfs_seamless": "GFS", "gfs025": "GFS", "gfs05": "GFS", "icon_seamless": "ICON"}


def _d(day, k):
    return (datetime.fromisoformat(day) + timedelta(days=k)).strftime("%Y-%m-%d")


def _member_risk(mem, d, days, thr3, R):
    """Does this run put more rain over d..d+2 than the area can take, once the rain that falls before d is counted?"""
    d3 = [d, _d(d, 1), _d(d, 2)]
    if not all(x in mem for x in d3):
        return None, None
    prior = sum(mem[x] for x in days if x < d and x in mem)
    eff = max(R["thr3_floor"], thr3 - R["prior_factor"] * prior)
    return sum(mem[x] for x in d3) >= eff, eff


def summarize(cfg, raw, now, ready=None):
    """Per area and day: each single model, ensemble median / 10–90%, fixed-threshold chances, and the combined risk:
    the share of ensemble runs whose 3-day rain beats what the area can take (readiness), per model family too."""
    c = cfg.get("outlook", {})
    th = c["thresholds"]
    R = c["readiness"]
    res = {"fetched_at": raw.get("fetched_at"), "thresholds": th, "notes": raw.get("notes", []),
           "models": cfg["open_meteo"]["models"], "ensemble_models": c.get("ensemble_models", []), "areas": {}}
    today = (now.astimezone(ICT) - timedelta(hours=7)).strftime("%Y-%m-%d")
    for key, ar in c["areas"].items():
        A = raw["areas"].get(ar["amphoe"])
        if not A:
            continue
        thr3 = ((ready or {}).get("areas", {}).get(key) or {}).get("thr3") or R["thr3_dry"]
        days = sorted({d for v in A["det"].values() for d in v} | {d for ms in A["ens"].values() for mem in ms for d in mem})
        days = [d for d in days if d >= today]
        members = [mem for ms in A["ens"].values() for mem in ms]
        rows = []
        for i, d in enumerate(days):
            vals = [mem[d] for mem in members if d in mem]
            d3 = [d, _d(d, 1), _d(d, 2)]
            three = [sum(mem[x] for x in d3) for mem in members if all(x in mem for x in d3)]
            fam, effs, hits_all = {}, [], []
            for m, ms in A["ens"].items():
                hs = []
                for mem in ms:
                    h, eff = _member_risk(mem, d, days, thr3, R)
                    if h is not None:
                        hs.append(h)
                        effs.append(eff)
                if hs:
                    f = FAMILY.get(m, m)
                    fam[f] = round(sum(hs) / len(hs), 2)
                    hits_all += hs
            det3 = {}
            for m in res["models"]:
                h, eff = _member_risk(A["det"].get(m, {}), d, days, thr3, R)
                if h is not None:
                    det3[m] = {"mm": round(sum(A["det"][m][x] for x in d3), 1), "hit": h}
            rows.append({
                "date": d, "lead": i + 1,
                "det": {m: A["det"].get(m, {}).get(d) for m in res["models"]},
                "ens_n": len(vals), "ens_med": _pct(vals, 0.5), "ens_p10": _pct(vals, 0.1), "ens_p90": _pct(vals, 0.9),
                "p_day": round(sum(1 for v in vals if v >= th["day_mm"]) / len(vals), 2) if vals else None,
                "p_3day": round(sum(1 for v in three if v >= th["three_day_mm"]) / len(three), 2) if three else None,
                "risk": round(sum(hits_all) / len(hits_all), 2) if hits_all else None,
                "risk_fam": fam, "det3": det3, "thr_eff": _pct(effs, 0.5),
            })
        top = max((r for r in rows if r["p_3day"] is not None or r["p_day"] is not None),
                  key=lambda r: max(r["p_3day"] or 0, r["p_day"] or 0), default=None)
        p = max((top or {}).get("p_3day") or 0, (top or {}).get("p_day") or 0)
        level = "na" if not members else "high" if p >= th["high_prob"] else "watch" if p >= th["watch_prob"] else "low"
        srd = c.get("short_range_days", 4)  # nearer than this, the tambon warning rules take over
        rk = max((r for r in rows if r["risk"] is not None and r["lead"] - 1 >= srd), key=lambda r: r["risk"], default=None)
        near = max((r["risk"] for r in rows if r["risk"] is not None and r["lead"] - 1 < srd), default=None)
        res["areas"][key] = {"name": ar["name"], "amphoe": ar["amphoe"], "rows": rows, "signal": level,
                             "signal_p": p, "signal_date": (top or {}).get("date"), "signal_lead": (top or {}).get("lead"),
                             "ens_members": len(members), "thr3": thr3,
                             "risk_peak": (rk or {}).get("risk"), "risk_date": (rk or {}).get("date"), "risk_lead": (rk or {}).get("lead"),
                             "risk_near": near}
    return res


def _agree(rows, peak, th_watch):
    """Model families that see the heavy rain within ±1 day of the peak: an ensemble family at ≥ watch, or its single run beating the threshold."""
    fams = set()
    for r in rows:
        if abs((datetime.fromisoformat(r["date"]) - datetime.fromisoformat(peak)).days) > 1:
            continue
        fams |= {f for f, v in (r.get("risk_fam") or {}).items() if v >= th_watch}
        fams |= {FAMILY.get(m, m) for m, v in (r.get("det3") or {}).items() if v["hit"]}
    return sorted(fams)


def _candidate(a, A):
    """Advance tier this run would give (peak at least short_range_days ahead), before the persistence check: 0 none, 1 เฝ้าดู, 2 เตรียมพร้อม."""
    th = A["thresholds"]
    if a.get("risk_peak") is None or not a.get("risk_date"):
        return 0, []
    lead = a["risk_lead"] - 1  # days from today's rain day (always ≥ short_range_days here)
    fams = _agree(a["rows"], a["risk_date"], th["watch_prob"])
    if len(fams) < A.get("min_families", 2):
        return 0, fams
    if lead <= 7 and a["risk_peak"] >= th["high_prob"]:
        return 2, fams
    if a["risk_peak"] >= th["watch_prob"]:
        return 1, fams
    return 0, fams


def tiers(cfg, res, runs, now):
    """Add this run to the history, then confirm each area's tier: it must show in two runs in a row (≥ 4 h apart)
    with the peak within ±1 day. Returns the updated run history."""
    A = cfg["outlook"]
    rec = {"t": iso(now), "areas": {}}
    for key, a in res["areas"].items():
        cand, fams = _candidate(a, A)
        peak = a.get("risk_date")
        rec["areas"][key] = {"cand": cand, "peak": peak, "risk": a.get("risk_peak"), "fams": fams,
                             "det3": {m: (next((r["det3"].get(m, {}).get("mm") for r in a["rows"] if r["date"] == peak), None)) for m in res["models"]} if peak else {}}
        prev = None
        for r in reversed(runs or []):
            t = parse_iso(r.get("t"))
            if t and now - t >= timedelta(hours=4):
                prev = (r.get("areas") or {}).get(key)
                break
        conf = 0
        if cand > 0 and prev and (prev.get("cand") or 0) > 0 and prev.get("peak") and peak and \
                abs((datetime.fromisoformat(prev["peak"]) - datetime.fromisoformat(peak)).days) <= 1:
            conf = min(cand, prev["cand"])
        # how often the peak date has moved over the last 2 days of runs
        hist = [(r.get("areas") or {}).get(key, {}).get("peak") for r in (runs or [])
                if parse_iso(r.get("t")) and now - parse_iso(r["t"]) <= timedelta(days=2)]
        hist = [h for h in hist if h] + ([peak] if peak else [])
        shifts = sum(1 for x, y in zip(hist, hist[1:]) if abs((datetime.fromisoformat(x) - datetime.fromisoformat(y)).days) > 1)
        a.update({"tier": conf, "tier_cand": cand, "families": fams, "peak_shifts_2d": shifts})
        rec["areas"][key]["tier"] = conf
    runs = (runs or []) + [rec]
    cut = now - timedelta(days=A.get("keep_runs_days", 20))
    return [r for r in runs if parse_iso(r.get("t")) and parse_iso(r["t"]) >= cut]


TIER_NAME = {1: "เฝ้าดู", 2: "เตรียมพร้อม"}


def alerts(cfg, res, state, now):
    """Decide what to tell people: tier up, a big jump in risk, hand-over to the short-range warnings, or all clear."""
    A = cfg["outlook"]
    state = state or {}
    msgs = []
    for key, a in res["areas"].items():
        s = state.get(key) or {"tier": 0}
        tier, cand = a.get("tier", 0), a.get("tier_cand", 0)
        last = parse_iso(s.get("sent_at"))
        pk = a.get("risk_date")
        pct = round((a.get("risk_peak") or 0) * 100)
        same_day = last and last.astimezone(ICT).date() == now.astimezone(ICT).date()
        if tier > s.get("tier", 0) and not (same_day and s.get("last_kind") == f"up{tier}"):
            msgs.append({"area": key, "kind": f"up{tier}", "text": f"[{TIER_NAME[tier]}] {a['name']}: ฝนหนักเกินที่พื้นที่รับไหว โอกาส {pct}% ช่วง {pk} (อีก {a['risk_lead'] - 1} วัน) แบบจำลองที่เห็นตรงกัน: {', '.join(a['families'])}"})
            s.update({"tier": tier, "peak": pk, "risk": a.get("risk_peak"), "sent_at": iso(now), "last_kind": f"up{tier}", "zero_runs": 0})
        elif tier and tier == s.get("tier") and (a.get("risk_peak") or 0) - (s.get("risk") or 0) >= A.get("jump", 0.2) and not same_day:
            msgs.append({"area": key, "kind": "jump", "text": f"[{TIER_NAME[tier]}] {a['name']}: โอกาสเพิ่มเป็น {pct}% ช่วง {pk}"})
            s.update({"risk": a.get("risk_peak"), "peak": pk, "sent_at": iso(now), "last_kind": "jump", "zero_runs": 0})
        elif s.get("tier", 0) > 0 and tier == 0:
            today = (now.astimezone(ICT) - timedelta(hours=7)).strftime("%Y-%m-%d")
            if s.get("peak") and s["peak"] < _d(today, A.get("short_range_days", 4)):
                msgs.append({"area": key, "kind": "handoff", "text": f"{a['name']}: ช่วงที่จับตา ({s['peak']}) เหลือไม่ถึง {A.get('short_range_days', 4)} วัน ต่อจากนี้ให้ดูระดับเตือนภัยรายตำบลในแอป"})
                s = {"tier": 0, "sent_at": iso(now), "last_kind": "handoff"}
            else:
                s["zero_runs"] = s.get("zero_runs", 0) + 1
                if s["zero_runs"] >= 2:
                    msgs.append({"area": key, "kind": "clear", "text": f"{a['name']}: สัญญาณฝนหนักช่วง {s.get('peak')} หายไปแล้ว (แบบจำลองไม่เห็นตรงกันแล้ว)"})
                    s = {"tier": 0, "sent_at": iso(now), "last_kind": "clear"}
        elif tier and tier == s.get("tier"):
            s["zero_runs"] = 0
        state[key] = s
    return state, msgs


def send(msgs, ctx):
    import json
    import os
    import urllib.request
    topic = os.environ.get("NTFY_TOPIC_OUTLOOK", "").strip()
    if not msgs:
        return "ไม่มีข้อความใหม่"
    if ctx.fixtures:
        return "ทดสอบ: ไม่ได้ส่ง"
    if not topic:
        return "ไม่ได้ส่ง (ยังไม่ได้ตั้ง secret NTFY_TOPIC_OUTLOOK)"
    server = os.environ.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
    up = any(m["kind"].startswith("up2") for m in msgs)
    body = {"topic": topic, "title": "แนวโน้มฝน 7–14 วัน (ทดลอง ไม่ใช่ประกาศทางการ)",
            "message": "\n".join(m["text"] for m in msgs) + "\nเป็นโอกาสจากแบบจำลอง ยังเปลี่ยนได้ ติดตามประกาศกรมอุตุนิยมวิทยา",
            "priority": 4 if up else 3, "tags": ["cloud_with_rain"]}
    if os.environ.get("PAGES_URL"):
        body["click"] = os.environ["PAGES_URL"].rstrip("/") + "/#outlook"
    try:
        req = urllib.request.Request(server, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=30).read()
        return f"ส่งแล้ว {len(msgs)} ข้อความ"
    except Exception as e:  # noqa: BLE001
        print(f"::warning::ส่งแจ้งเตือนแนวโน้มฝนไม่สำเร็จ: {e}")
        return "ส่งไม่สำเร็จ"


def update(ctx, admin, prev, prev_log, ready=None, runs=None, state=None):
    """Refresh every `every_hours`; otherwise keep the previous outlook (readiness is refreshed every run).
    Returns (outlook, log, runs, state)."""
    c = ctx.cfg.get("outlook", {})
    if not c.get("enabled"):
        return None, prev_log, runs, state
    t = parse_iso((prev or {}).get("fetched_at"))
    if prev and t and not ctx.fixtures and ctx.now - t < timedelta(hours=c.get("every_hours", 6)):
        prev["readiness"] = ready
        return prev, prev_log, runs, state
    raw = fetch(ctx, admin)
    res = summarize(ctx.cfg, raw, ctx.now, ready)
    if not res["areas"]:
        if prev:
            prev["readiness"] = ready
        return prev, prev_log, runs, state
    res["readiness"] = ready
    runs = tiers(ctx.cfg, res, runs, ctx.now)
    state, msgs = alerts(ctx.cfg, res, state, ctx.now)
    res["alerts"] = {"at": iso(ctx.now), "messages": msgs, "sent": send(msgs, ctx), "state": state}
    res["history"] = {k: [{"t": r["t"], **(r["areas"].get(k) or {})} for r in runs[-12:]] for k in res["areas"]}
    log = prev_log or {}
    day = ctx.now.astimezone(ICT).strftime("%Y-%m-%d")
    log[day] = {k: {"signal": a["signal"], "p": a["signal_p"], "date": a["signal_date"], "lead": a["signal_lead"],
                    "risk": a.get("risk_peak"), "risk_date": a.get("risk_date"), "tier": a.get("tier"),
                    "readiness": ((ready or {}).get("areas", {}).get(k) or {}).get("index")}
                for k, a in res["areas"].items()}
    cut = (ctx.now - timedelta(days=400)).astimezone(ICT).strftime("%Y-%m-%d")
    log = {k: v for k, v in log.items() if k >= cut}
    return res, log, runs, state
