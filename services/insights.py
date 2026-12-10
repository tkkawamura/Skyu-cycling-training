"""Extra report blocks: same-menu comparison, Fuji Hill time estimate, chart data."""
from __future__ import annotations

import math
import re
from typing import Any

# Mt. Fuji Hill Climb (Fuji Subaru Line): 24km, 1,255m climb.
FUJI_DISTANCE_M = 24000
FUJI_CLIMB_M = 1255
BIKE_KIT_KG = 8.0
CRR = 0.0045
CDA = 0.35
RHO = 1.05
DRIVETRAIN = 0.975
RACE_FTP_RATIO = 0.95  # ~70-minute all-out effort

GENERIC_NAME = re.compile(
    r"^(morning|afternoon|evening|night|lunch)?\s*(virtual\s*)?ride$|バーチャルライド$|ライド$|^ride$|^zwift$",
    re.IGNORECASE,
)


# --- Fuji Hill ---------------------------------------------------------------
def _power_for_speed(v: float, rider_kg: float) -> float:
    g = 9.81
    theta = math.atan(FUJI_CLIMB_M / FUJI_DISTANCE_M)
    mass = rider_kg + BIKE_KIT_KG
    return (mass * g * (math.sin(theta) + CRR * math.cos(theta)) * v + 0.5 * CDA * RHO * v**3) / DRIVETRAIN


def fuji_minutes(power_w: float, rider_kg: float) -> float:
    lo, hi = 0.3, 15.0
    for _ in range(60):
        mid = (lo + hi) / 2
        lo, hi = (mid, hi) if _power_for_speed(mid, rider_kg) < power_w else (lo, mid)
    return FUJI_DISTANCE_M / ((lo + hi) / 2) / 60


def fuji_power_for(minutes: float, rider_kg: float) -> float:
    return _power_for_speed(FUJI_DISTANCE_M / (minutes * 60), rider_kg)


def markdown_fuji(ftp: float | None, weight: float | None, targets_min: tuple[int, ...], final_kg: float) -> list[str]:
    if not ftp or not weight:
        return []
    race_w = ftp * RACE_FTP_RATIO
    lines = [
        "### 富士ヒル予想タイム（ツール計算・物理モデルの目安）",
        f"- 今のFTP{ftp:.0f}W・体重{weight:.1f}kgでの予想：**{fuji_minutes(race_w, weight):.1f}分**（平均{race_w:.0f}W＝FTPの{RACE_FTP_RATIO:.0%}で一定ペース）",
    ]
    for target in targets_min:
        need_now = fuji_power_for(target, weight)
        need_final = fuji_power_for(target, final_kg)
        lines.append(
            f"- {target}分に必要なFTP：今の体重なら{need_now / RACE_FTP_RATIO:.0f}W ／ {final_kg:g}kgなら{need_final / RACE_FTP_RATIO:.0f}W"
        )
    lines.append("- 前提：24km・獲得1,255m、機材と装備8kg、単独・無風。集団走行や当日の条件で数分変わります。")
    return lines


# --- Same-menu comparison ------------------------------------------------------
def _is_ride(item: dict[str, Any]) -> bool:
    kind = str(item.get("type") or "").lower()
    return "ride" in kind or "cycling" in kind


def _name_key(name: Any) -> str | None:
    text = re.sub(r"\s+", " ", str(name or "")).strip()
    if not text or GENERIC_NAME.search(text):
        return None
    return text.lower()


def _ef(item: dict[str, Any]) -> float | None:
    if item.get("efficiency_factor"):
        return float(item["efficiency_factor"])
    np_w, hr = item.get("weighted_average_watts"), item.get("average_heartrate")
    return float(np_w) / float(hr) if np_w and hr else None


def _similar_effort(a: dict[str, Any], b: dict[str, Any]) -> bool:
    """Same kind of session: intensity (IF, else NP) and moving time close enough to compare EF / decoupling."""
    ia, ib = a.get("intensity"), b.get("intensity")
    if ia and ib:
        ia, ib = (ia / 100 if ia > 3 else ia), (ib / 100 if ib > 3 else ib)
        if abs(ia - ib) > 0.05:
            return False
    else:
        na, nb = a.get("weighted_average_watts") or a.get("average_watts"), b.get("weighted_average_watts") or b.get("average_watts")
        if not na or not nb or abs(na - nb) / na > 0.07:
            return False
    da, db = a.get("moving_time"), b.get("moving_time")
    return bool(da and db and abs(da - db) / da <= 0.25)


def find_previous_same_menu(latest: dict[str, Any] | None, activities: list[dict[str, Any]]) -> tuple[dict[str, Any] | None, str]:
    """Most recent earlier ride of the same kind. A shared workout name only counts when the effort also matches
    (Zwift reuses names like "#2 Z2 inter" for different workouts)."""
    if not latest or not _is_ride(latest):
        return None, ""
    latest_id = str(latest.get("id"))
    latest_date = str(latest.get("date") or "")
    older = [
        item
        for item in activities
        if _is_ride(item) and str(item.get("id")) != latest_id and str(item.get("date") or "") < latest_date
    ]
    older.sort(key=lambda item: str(item.get("start_time") or item.get("date") or ""), reverse=True)
    key = _name_key(latest.get("name"))
    if key:
        for item in older:
            if _name_key(item.get("name")) == key and _similar_effort(latest, item):
                return item, "同じ名前で強度と時間も近いメニュー"
    for item in older:
        if _similar_effort(latest, item):
            return item, "強度（IF±0.05、なければNP±7%）と時間（±25%）が近いライド"
    return None, ""


def markdown_same_menu(latest: dict[str, Any] | None, activities: list[dict[str, Any]]) -> list[str]:
    previous, reason = find_previous_same_menu(latest, activities)
    if not previous:
        return []

    def fmt(item: dict[str, Any]) -> list[str]:
        ef = _ef(item)
        dec = item.get("decoupling")
        return [
            str(item.get("date") or "-"),
            f"{(item.get('moving_time') or 0) / 60:.0f}分",
            f"{item['weighted_average_watts']:.0f}W" if item.get("weighted_average_watts") else "-",
            f"{item['average_heartrate']:.0f}" if item.get("average_heartrate") else "-",
            f"{ef:.2f}" if ef else "-",
            f"{dec:+.1f}%" if dec is not None else "-",
        ]

    now, before = fmt(latest), fmt(previous)
    labels = ["日付", "時間", "NP", "平均HR", "EF", "Dec"]
    lines = [
        f"## 前回の同じメニューとの比較（{reason}：{previous.get('name') or '-'}）",
        "|項目|前回|今回|",
        "|---|---:|---:|",
    ]
    lines += [f"|{label}|{b}|{n}|" for label, b, n in zip(labels, before, now)]
    lines.append("- EFは高いほど、Dec（デカップリング）は低いほど有酸素の質が良い。")
    return lines


# --- Chart data for Claude ---------------------------------------------------
# Zwift power zones (% of FTP) and their colors.
ZWIFT_ZONES = [
    (0.60, "Z1", "#7F7F7F"),
    (0.76, "Z2", "#338CFF"),
    (0.90, "Z3", "#59BF59"),
    (1.05, "Z4", "#FFCC3F"),
    (1.19, "Z5", "#FF6639"),
    (99.0, "Z6", "#FF330C"),
]


def zwift_zone(power: float | None, ftp: float | None) -> str:
    if power is None or not ftp:
        return ""
    ratio = power / ftp
    return next(name for limit, name, _ in ZWIFT_ZONES if ratio < limit)


def markdown_chart_data(chart: dict[str, Any] | None, ftp: float | None = None) -> list[str]:
    points = (chart or {}).get("points") or []
    if not points:
        return []
    minutes: dict[int, dict[str, list[float]]] = {}
    for point in points:
        bucket = minutes.setdefault(int(point["min"]), {"power": [], "hr": [], "wbal": []})
        for key in ("power", "hr", "wbal"):
            if point.get(key) is not None:
                bucket[key].append(point[key])
    has_wbal = bool(chart.get("has_wbal"))
    header = "分,W,ゾーン,bpm" + (",Wbal%" if has_wbal else "")
    rows = [header]
    for minute in sorted(minutes):
        b = minutes[minute]
        power = sum(b["power"]) / len(b["power"]) if b["power"] else None
        row = [
            str(minute),
            f"{power:.0f}" if power is not None else "",
            zwift_zone(power, ftp),
            f"{sum(b['hr']) / len(b['hr']):.0f}" if b["hr"] else "",
        ]
        if has_wbal:
            row.append(f"{min(b['wbal']):.0f}" if b["wbal"] else "")
        rows.append(",".join(row))
    segs = "、".join(
        f"{seg['id']} {seg['start']:.0f}〜{seg['end']:.0f}分" for seg in (chart.get("segments") or []) if seg.get("id")
    )
    colors = "、".join(f"{name}={color}" for _, name, color in ZWIFT_ZONES)
    return [
        "## グラフ用データ（FIT・1分平均）",
        f"- 主要区間：{segs or '-'}",
        f"- ゾーンはFTP{ftp:.0f}W基準のZwiftパワーゾーン。色：{colors}" if ftp else "- ゾーン：FTP不明",
        "```csv",
        *rows,
        "```",
    ]
