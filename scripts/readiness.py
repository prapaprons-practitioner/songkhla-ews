"""ความพร้อมรับน้ำของพื้นที่ (ทดลอง): ตอนนี้พื้นที่รับฝนได้อีกแค่ไหนก่อนน้ำจะล้น

ดัชนี 0–100 (100 = รับน้ำได้มาก, 0 = อิ่มน้ำแล้ว) รวมจาก 3 ส่วน
  ดิน      : ความชื้นดิน 3–9 ซม. จาก Open-Meteo ที่จุดกึ่งกลางอำเภอ (soil_dry = แห้ง, soil_wet = อิ่มน้ำ)
  คลอง/แม่น้ำ: ระยะจากระดับน้ำถึงตลิ่งของสถานีในพื้นที่ สถานีที่ใกล้ตลิ่งที่สุดเป็นตัวกำหนด (comfort_m = ห่างพอแล้ว)
  ฝน 7 วัน : ฝนสะสมจริงจากบันทึกฝนรายชั่วโมง (สถานีอันดับ 3 ของพื้นที่ กันสถานีเดียวที่ฝนตกเฉพาะจุด)
แล้วแปลงเป็น "ฝน 3 วันที่พื้นที่รับไหว": ดัชนี 100 → thr3_dry มม., ดัชนี 0 → thr3_wet มม. (ไล่ระดับเป็นเส้นตรง)
ค่าทั้งหมดเป็นค่าเริ่มต้นที่ยังต้องปรับจากเหตุการณ์จริง (พ.ย. 2568, 20 ต.ค. 69, 8–9 พ.ย. 69, 12 พ.ย. 69)
"""
from datetime import timedelta

from common import iso, norm_code, parse_local
from tracker import _hourly_rain, _km


def _clamp(x):
    return max(0.0, min(1.0, x))


def _soil_now(fc_a, now):
    best = None
    for t, v in zip(fc_a.get("soil_times") or [], fc_a.get("soil") or []):
        if v is None:
            continue
        dt = parse_local(t)
        if dt and dt <= now:
            best = v
        elif dt and best is None:
            best = v
            break
    return best


def compute(cfg, fc, stations, gauges, rain_log_dir, tam_props, now):
    c = cfg["outlook"]
    R = c["readiness"]
    by_code = {norm_code(s.get("code")): s for s in stations or [] if s.get("code")}
    sus = {g["k"] for g in gauges or [] if g.get("suspect")}
    hourly = {k: v for k, v in _hourly_rain(rain_log_dir, now - timedelta(days=7), now).items() if k not in sus}
    meta = {g["k"]: g for g in gauges or []}
    out = {"at": iso(now), "params": {k: R[k] for k in ("soil_dry", "soil_wet", "rain7_full", "thr3_dry", "thr3_wet", "weights")}, "areas": {}}
    for key, ar in c["areas"].items():
        parts, notes = {}, []
        # soil
        soil = _soil_now(((fc or {}).get("amphoes") or {}).get(ar["amphoe"], {}), now)
        if soil is not None:
            parts["soil"] = _clamp((R["soil_wet"] - soil) / (R["soil_wet"] - R["soil_dry"])) * 100
        # rivers and canals: the station closest to its bank decides
        rivers = []
        for code in R["stations"].get(key, []):
            s = by_code.get(norm_code(code))
            if not s or s.get("level") is None or s.get("bank") is None or s.get("stale"):
                continue
            rel = round(s["level"] - s["bank"], 2)
            comfort = R["comfort_m"].get(code, R["comfort_m"]["default"])
            rivers.append({"code": code, "name": (s.get("name") or "").strip(), "rel": rel, "comfort_m": comfort,
                           "score": round(_clamp(-rel / comfort) * 100), "time": s.get("time")})
        if rivers:
            parts["river"] = min(r["score"] for r in rivers)
        # rain over the past 7 days (3rd-highest gauge in the area)
        vals = []
        for k, (name, tc, mm) in hourly.items():
            g = meta.get(k) or {"lat": None, "lon": None, "ac": (tam_props.get(tc) or {}).get("ac")}
            ac = g.get("ac") or (tam_props.get(tc) or {}).get("ac")
            inside = ac == ar["amphoe"] if not ar.get("center") else (
                g.get("lat") is not None and _km(g["lat"], g["lon"], ar["center"][0], ar["center"][1]) <= ar.get("radius_km", 6))
            if inside:
                vals.append(mm)
        vals.sort(reverse=True)
        rain7 = round(vals[min(2, len(vals) - 1)], 1) if vals else 0.0
        parts["rain7"] = _clamp(1 - rain7 / R["rain7_full"]) * 100
        if not vals:
            notes.append("ไม่มีฝนในบันทึก 7 วัน")
        w = {k: R["weights"][k] for k in parts}
        idx = round(sum(parts[k] * w[k] for k in parts) / sum(w.values())) if w else None
        thr3 = round(R["thr3_wet"] + (R["thr3_dry"] - R["thr3_wet"]) * idx / 100) if idx is not None else R["thr3_dry"]
        out["areas"][key] = {"name": ar["name"], "index": idx, "thr3": thr3, "soil": soil, "rivers": rivers, "rain7": rain7,
                             "parts": {k: round(v) for k, v in parts.items()}, "notes": notes}
    return out
