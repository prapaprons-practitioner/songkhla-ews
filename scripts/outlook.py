"""แนวโน้มฝน 7–14 วัน (ทดลอง): พยากรณ์รายวันของ 3 แบบจำลอง + พยากรณ์แบบกลุ่ม (ensemble) บอกเป็นโอกาส

- ดึงทุก `every_hours` ชั่วโมง (ไม่ใช่ทุกรอบ) จาก Open-Meteo ที่จุดกึ่งกลางอำเภอเดียวกับระบบหลัก
- แบบจำลองเดี่ยว (ECMWF, GFS, ICON): ฝนรายวัน 07:00–07:00 น. เท่าที่แต่ละตัวพยากรณ์ได้ (ICON สั้นกว่า)
- พยากรณ์แบบกลุ่ม: ECMWF ENS / GFS ENS หลายสิบชุด → ค่ากลาง ช่วง 10–90% และ "กี่ % ของชุดพยากรณ์"
  ที่เห็นฝนวันเดียว ≥ day_mm หรือฝน 3 วันติดกัน ≥ three_day_mm
- สัญญาณล่วงหน้า (ไม่ใช่ระดับเตือนภัยรายตำบล): เฝ้าดู / สูง ตามโอกาสข้างต้น
  ระดับเตือนภัยรายตำบลยังใช้กติกาเดิมในช่วง 3 วัน ซึ่งเป็นช่วงที่พยากรณ์แม่นพอจะสั่งให้ลงมือทำ
- บันทึกสัญญาณที่ออกแต่ละวันไว้ใน outlook_log เพื่อตรวจย้อนหลังว่าแม่นแค่ไหน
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


def summarize(cfg, raw, now):
    """Per area and day: each single model, ensemble median / 10–90%, chance of a heavy day and of a heavy 3 days."""
    c = cfg.get("outlook", {})
    th = c["thresholds"]
    res = {"fetched_at": raw.get("fetched_at"), "thresholds": th, "notes": raw.get("notes", []),
           "models": cfg["open_meteo"]["models"], "ensemble_models": c.get("ensemble_models", []), "areas": {}}
    today = (now.astimezone(ICT) - timedelta(hours=7)).strftime("%Y-%m-%d")
    for key, ar in c["areas"].items():
        A = raw["areas"].get(ar["amphoe"])
        if not A:
            continue
        days = sorted({d for v in A["det"].values() for d in v} | {d for ms in A["ens"].values() for mem in ms for d in mem})
        days = [d for d in days if d >= today]
        members = [mem for ms in A["ens"].values() for mem in ms]
        rows = []
        for i, d in enumerate(days):
            vals = [mem[d] for mem in members if d in mem]
            d3 = [d] + [(datetime.fromisoformat(d) + timedelta(days=k)).strftime("%Y-%m-%d") for k in (1, 2)]
            three = [sum(mem[x] for x in d3) for mem in members if all(x in mem for x in d3)]
            rows.append({
                "date": d, "lead": i + 1,
                "det": {m: A["det"].get(m, {}).get(d) for m in res["models"]},
                "ens_n": len(vals), "ens_med": _pct(vals, 0.5), "ens_p10": _pct(vals, 0.1), "ens_p90": _pct(vals, 0.9),
                "p_day": round(sum(1 for v in vals if v >= th["day_mm"]) / len(vals), 2) if vals else None,
                "p_3day": round(sum(1 for v in three if v >= th["three_day_mm"]) / len(three), 2) if three else None,
            })
        top = max((r for r in rows if r["p_3day"] is not None or r["p_day"] is not None),
                  key=lambda r: max(r["p_3day"] or 0, r["p_day"] or 0), default=None)
        p = max((top or {}).get("p_3day") or 0, (top or {}).get("p_day") or 0)
        level = "na" if not members else "high" if p >= th["high_prob"] else "watch" if p >= th["watch_prob"] else "low"
        res["areas"][key] = {"name": ar["name"], "amphoe": ar["amphoe"], "rows": rows, "signal": level,
                             "signal_p": p, "signal_date": (top or {}).get("date"), "signal_lead": (top or {}).get("lead"),
                             "ens_members": len(members)}
    return res


def update(ctx, admin, prev, prev_log):
    """Refresh every `every_hours`; otherwise keep the previous outlook. Returns (outlook, log)."""
    c = ctx.cfg.get("outlook", {})
    if not c.get("enabled"):
        return None, prev_log
    t = parse_iso((prev or {}).get("fetched_at"))
    if prev and t and not ctx.fixtures and ctx.now - t < timedelta(hours=c.get("every_hours", 6)):
        return prev, prev_log
    raw = fetch(ctx, admin)
    res = summarize(ctx.cfg, raw, ctx.now)
    if not res["areas"]:
        return prev, prev_log
    log = prev_log or {}
    day = ctx.now.astimezone(ICT).strftime("%Y-%m-%d")
    log[day] = {k: {"signal": a["signal"], "p": a["signal_p"], "date": a["signal_date"], "lead": a["signal_lead"]}
                for k, a in res["areas"].items()}
    cut = (ctx.now - timedelta(days=400)).astimezone(ICT).strftime("%Y-%m-%d")
    log = {k: v for k, v in log.items() if k >= cut}
    return res, log
