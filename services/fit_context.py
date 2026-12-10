from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from statistics import mean
from typing import Any

from fitparse import FitFile


CYCLING_DYNAMICS_FIELD_GROUPS = {
    "power_phase": ("power_phase",),
    "peak_power_phase": ("peak_power_phase", "power_phase_peak"),
    "platform_center_offset": ("platform_center_offset", "pco"),
    "left_right_balance": ("left_right_balance", "left_balance", "right_balance", "power_balance"),
    "torque_effectiveness": ("torque_effectiveness",),
    "pedal_smoothness": ("pedal_smoothness",),
}


@dataclass
class AthleteInputs:
    critical_power_w: float | None = None
    body_mass_kg: float | None = None
    max_heart_rate_bpm: float | None = None
    w_prime_kj: float | None = None


class FitActivityContextBuilder:
    def __init__(self, athlete: AthleteInputs) -> None:
        self.athlete = athlete

    def build(self, fit_path: str | Path) -> dict[str, Any]:
        records, laps, field_inventory = self._read_fit(fit_path)
        if not records:
            raise ValueError("No record messages found in FIT file.")

        cycling_dynamics_inventory = cycling_dynamics_field_inventory(field_inventory)
        summary = self._summary(records)
        load = self._load(records, summary)
        auto_segments = self._auto_segments(records, load)
        user_laps = self._user_lap_segments(records, laps, load)
        interval_lap_comparison = self._interval_lap_comparison(auto_segments, user_laps)
        w_prime_series = self._w_prime_balance_series(records)
        wbal_kj = w_prime_series.pop("kj_by_record", None)
        if wbal_kj:
            for seg in [*auto_segments, *user_laps]:
                annotate_segment_wbal(seg, records, wbal_kj, float(self.athlete.w_prime_kj))
        duration_curves = self._duration_curves(records)
        distributions = self._distributions(records)
        metric_presence = self._metric_presence(records, auto_segments, user_laps, duration_curves)

        selected = [seg for seg in auto_segments if seg.get("selected")]
        chart = chart_series(records, w_prime_series.pop("pct_series", None), selected or auto_segments)
        llm_summary = {
            "session_summary": {
                "duration_s": summary["duration_s"],
                "distance_m": summary["distance_m"],
                "total_work_kj": summary["total_work_kj"],
                "mean_power_w": summary["mean_power_w"],
                "max_power_w": summary["max_power_w"],
                "mean_heart_rate_bpm": summary["mean_heart_rate_bpm"],
                "mean_cadence_rpm": summary["mean_cadence_rpm"],
                "weighted_power_w": load["weighted_power_w"],
                "intensity_ratio": load["intensity_ratio"],
                "session_load_score": load["session_load_score"],
            },
            "key_intervals": [self._llm_segment(seg) for seg in selected[:4]],
            "key_laps": [self._llm_lap(seg) for seg in user_laps[:4]],
            "key_intervals_pedaling_summary": [
                {
                    "segment_id": seg["segment_id"],
                    "has_pedaling_dynamics": seg["has_pedaling_dynamics"],
                    "estimated_crank_torque_mean_nm": seg["pedaling_dynamics"]["estimated_crank_torque"]["mean_nm"],
                }
                for seg in selected[:4]
            ],
            "metric_presence": metric_presence,
            "data_presence_matrix": self._data_presence_matrix(auto_segments, user_laps),
            "interval_lap_comparison": interval_lap_comparison,
            "available_metrics": {
                "activity_summary": {
                    "power": available(summary["mean_power_w"]),
                    "heart_rate": available(summary["mean_heart_rate_bpm"]),
                    "cadence": available(summary["mean_cadence_rpm"]),
                    "distance": available(summary["distance_m"]),
                },
                "duration_curves": {
                    "mode": "standard",
                    "power": available(duration_curves["power"]["representative_points"]),
                    "heart_rate": available(duration_curves["heart_rate"]["representative_points"]),
                    "cadence": available(duration_curves["cadence"]["representative_points"]),
                    "velocity": available(duration_curves["velocity"]["representative_points"]),
                },
                "segments": {
                    "auto_interval_count": len(auto_segments),
                    "user_lap_count": len(user_laps),
                    "auto_intervals_with_pedaling_dynamics": sum(1 for seg in auto_segments if seg["has_pedaling_dynamics"]),
                    "user_laps_with_pedaling_dynamics": sum(1 for seg in user_laps if seg["has_pedaling_dynamics"]),
                },
                "cycling_dynamics_inventory": cycling_dynamics_inventory,
            },
        }

        return {
            "schema_version": "fit_activity_context.v2",
            "llm_summary": llm_summary,
            "meta": {
                "generated_at": datetime.now(timezone.utc).isoformat(),
                "source": "uploaded_fit_file",
                "scope": "single_activity",
                "privacy": {
                    "file_name_included": False,
                    "raw_records_included": False,
                    "location_fields_included": False,
                },
                "density": {
                    "profile": "ai_compact",
                    "duration_curve_mode": "standard",
                    "dense_1hz_series_included": False,
                    "detailed_duration_curves_included": False,
                    "duration_curve_detail": {
                        "mode": "standard",
                        "included": False,
                        "point_count": sum(len(v["representative_points"]) for v in duration_curves.values()),
                    },
                    "removed_series": [
                        "w_prime_balance.points",
                        "interval_detection.w_prime_balance_points",
                        "duration_curves.*.points",
                    ],
                },
            },
            "athlete_inputs": {
                "critical_power_w": self.athlete.critical_power_w,
                "body_mass_kg": self.athlete.body_mass_kg,
                "max_heart_rate_bpm": self.athlete.max_heart_rate_bpm,
            },
            "activity": {
                "summary": summary,
                "load": load,
                "data_quality": self._data_quality(records),
                "fit_field_inventory": cycling_dynamics_inventory,
            },
            "physiology": self._physiology(records, w_prime_series),
            "signals": {
                "distributions": distributions,
                "duration_curves": duration_curves,
            },
            "segments": {
                "auto_interval_segments": auto_segments,
                "user_lap_segments": user_laps,
            },
            "chart_series": chart,
            "coach_context": self._coach_context(load, auto_segments),
            "method_notes": [
                {"module": "stream_processing"},
                {"module": "duration_curves"},
                {"module": "distributions"},
                {
                    "module": "user_laps",
                    "basis": "fit_lap_messages",
                    "method": "fit_lap_bounds_on_elapsed_stream",
                },
                {
                    "module": "interval_detection",
                    "basis": "power_above_reference_power",
                    "method": "threshold_segments_with_short_gap_merge",
                },
                {
                    "module": "w_prime_balance",
                    "method": "critical_power_summary_only",
                    "notes": ["w_prime balance points are intentionally removed from compact context"],
                },
            ],
            "coach_prompt": {
                "language": "ja",
                "prompt": "このFIT解析JSONだけを根拠に、日本語でライドレビューを作成してください。availableの指標だけを評価し、missing/null/sample_count=0は推測で補わないでください。",
            },
        }

    def _read_fit(self, fit_path: str | Path) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, list[str]]]:
        fit = FitFile(str(fit_path))
        records = []
        laps = []
        field_inventory: dict[str, set[str]] = {"record": set(), "lap": set()}
        first_ts = None

        for message in fit.get_messages():
            if message.name not in {"record", "lap"}:
                continue
            row = {field.name: field.value for field in message}
            field_inventory[message.name].update(row.keys())
            if message.name == "record":
                ts = row.get("timestamp")
                if ts and first_ts is None:
                    first_ts = ts
                row["elapsed_s"] = int((ts - first_ts).total_seconds()) if ts and first_ts else len(records)
                records.append(normalize_record(row))
            elif message.name == "lap":
                laps.append(normalize_lap(row, first_ts))
        return records, laps, {name: sorted(fields) for name, fields in field_inventory.items()}

    def _summary(self, records: list[dict[str, Any]]) -> dict[str, Any]:
        powers = values(records, "power")
        hrs = values(records, "heart_rate")
        cadences = values(records, "cadence")
        speeds = values(records, "speed")
        distances = values(records, "distance")
        altitudes = values(records, "altitude")
        temperatures = values(records, "temperature")
        duration = int(max(row["elapsed_s"] for row in records) - min(row["elapsed_s"] for row in records) + 1)
        distance = max(distances) - min(distances) if len(distances) >= 2 else None
        ascent = total_ascent(altitudes)
        work_kj = sum(powers) / 1000 if powers else None
        return {
            "duration_s": duration,
            "distance_m": round_or_none(distance, 1),
            "total_work_kj": round_or_none(work_kj, 1),
            "total_ascent_m": round_or_none(ascent, 1),
            "mean_power_w": round_or_none(mean(powers), 1) if powers else None,
            "max_power_w": round_or_none(max(powers), 1) if powers else None,
            "mean_heart_rate_bpm": round_or_none(mean(hrs), 1) if hrs else None,
            "max_heart_rate_bpm": round_or_none(max(hrs), 1) if hrs else None,
            "mean_cadence_rpm": round_or_none(mean(cadences), 1) if cadences else None,
            "max_cadence_rpm": round_or_none(max(cadences), 1) if cadences else None,
            "mean_speed_mps": round_or_none(mean(speeds), 1) if speeds else None,
            "max_speed_mps": round_or_none(max(speeds), 1) if speeds else None,
            "mean_temperature_c": round_or_none(mean(temperatures), 1) if temperatures else None,
            "record_count": len(records),
        }

    def _load(self, records: list[dict[str, Any]], summary: dict[str, Any]) -> dict[str, Any]:
        powers = values(records, "power")
        cp = self.athlete.critical_power_w
        wp = normalized_power(powers)
        best_20 = best_average(powers, 1200)
        intensity = wp / cp if wp and cp else None
        load = ((summary["duration_s"] * wp * (intensity or 0)) / (cp * 3600) * 100) if wp and cp else None
        return {
            "weighted_power_w": round_or_none(wp, 0),
            "intensity_ratio": round_or_none(intensity, 3),
            "session_load_score": round_or_none(load, 1),
            "best_20min_power_w": round_or_none(best_20, 0),
            "best_20min_power_to_mass_wkg": round_or_none(best_20 / self.athlete.body_mass_kg, 2) if best_20 and self.athlete.body_mass_kg else None,
            "critical_power_w": cp,
            "reference_power": {"model": "critical_power", "critical_power_w": cp},
            "notes": [] if cp else ["critical_power_w not provided; load metrics are limited"],
        }

    def _auto_segments(self, records: list[dict[str, Any]], load: dict[str, Any]) -> list[dict[str, Any]]:
        cp = self.athlete.critical_power_w or load.get("weighted_power_w") or 0
        powers = values(records, "power")
        if not powers or not cp:
            return []
        threshold = cp * 0.88
        ranges = []
        start = None
        last = None
        for idx, row in enumerate(records):
            power = row.get("power")
            if power is not None and power >= threshold:
                if start is None:
                    start = idx
                last = idx
            elif start is not None:
                if last is not None and records[last]["elapsed_s"] - records[start]["elapsed_s"] >= 45:
                    ranges.append((start, last))
                start = None
                last = None
        if start is not None and last is not None and records[last]["elapsed_s"] - records[start]["elapsed_s"] >= 45:
            ranges.append((start, last))
        ranges = merge_short_gaps(ranges, records, max_gap_s=20)
        segments = [self._segment(records, start, end, f"seg_{i + 1:02d}", "auto_interval_detection", cp) for i, (start, end) in enumerate(ranges[:12])]
        segments.sort(key=lambda seg: seg["power"]["load_score"] or 0, reverse=True)
        selected_ids = {seg["segment_id"] for seg in segments[:4]}
        # A set of repeats (same power and length as the top picks) is selected whole, e.g. VO2 5 min x 5.
        top = segments[:4]
        if top:
            ref_p = sum(seg["power"].get("mean_w") or 0 for seg in top) / len(top)
            ref_d = sorted(seg["duration_s"] for seg in top)[len(top) // 2]
            for seg in segments[4:]:
                p = seg["power"].get("mean_w") or 0
                if ref_p and abs(p - ref_p) / ref_p <= 0.05 and ref_d and abs(seg["duration_s"] - ref_d) / ref_d <= 0.2:
                    selected_ids.add(seg["segment_id"])
        segments.sort(key=lambda seg: seg["start_s"])
        for seg in segments:
            seg["selected"] = seg["segment_id"] in selected_ids
            seg["segment_role"] = "work" if seg["selected"] else "tempo_unselected"
        return segments

    def _user_lap_segments(self, records: list[dict[str, Any]], laps: list[dict[str, Any]], load: dict[str, Any]) -> list[dict[str, Any]]:
        cp = self.athlete.critical_power_w or load.get("weighted_power_w") or 0
        if not laps:
            return [self._segment(records, 0, len(records) - 1, "lap_01", "synthetic_full_activity", cp, role="user_lap")]
        output = []
        for idx, lap in enumerate(laps[:20]):
            start_s = lap.get("start_s")
            duration_s = lap.get("duration_s")
            if start_s is None or duration_s is None:
                continue
            end_s = start_s + duration_s
            start_i = nearest_index(records, start_s)
            end_i = nearest_index(records, end_s)
            seg = self._segment(records, start_i, end_i, f"lap_{idx + 1:02d}", "fit_lap_message", cp, role="user_lap")
            seg["source_lap"] = lap
            output.append(seg)
        return output

    def _segment(
        self,
        records: list[dict[str, Any]],
        start_i: int,
        end_i: int,
        segment_id: str,
        source: str,
        cp: float | int | None,
        role: str = "work",
    ) -> dict[str, Any]:
        rows = records[start_i : end_i + 1]
        powers = values(rows, "power")
        hrs = values(rows, "heart_rate")
        cadences = values(rows, "cadence")
        speeds = values(rows, "speed")
        distances = values(rows, "distance")
        temps = values(rows, "temperature")
        duration = rows[-1]["elapsed_s"] - rows[0]["elapsed_s"] + 1
        mean_power = mean(powers) if powers else None
        wp = normalized_power(powers)
        cp_ratio = mean_power / cp if mean_power and cp else None
        work_kj = sum(powers) / 1000 if powers else None
        distance = max(distances) - min(distances) if len(distances) >= 2 else None
        torque = estimated_torque(rows)
        pedaling = pedaling_dynamics(rows, torque)
        hr_mean = mean(hrs) if hrs else None
        return {
            "segment_id": segment_id,
            "segment_source": source,
            "segment_role": role,
            "has_pedaling_dynamics": pedaling["sample_count"] > 0,
            "start_s": rows[0]["elapsed_s"],
            "end_s": rows[-1]["elapsed_s"],
            "duration_s": duration,
            "power": {
                "mean_w": round_or_none(mean_power, 1),
                "weighted_w": round_or_none(wp, 0),
                "max_w": round_or_none(max(powers), 1) if powers else None,
                "work_kj": round_or_none(work_kj, 1),
                "cp_ratio": round_or_none(cp_ratio, 3),
                "intensity_ratio": round_or_none(wp / cp, 3) if wp and cp else None,
                "variability_ratio": round_or_none(wp / mean_power, 3) if wp and mean_power else None,
                "load_score": round_or_none(((duration * wp * (wp / cp)) / (cp * 3600) * 100), 1) if wp and cp else None,
                "mean_wkg": round_or_none(mean_power / self.athlete.body_mass_kg, 2) if mean_power and self.athlete.body_mass_kg else None,
                "weighted_wkg": round_or_none(wp / self.athlete.body_mass_kg, 2) if wp and self.athlete.body_mass_kg else None,
            },
            "heart_rate": {
                "mean_bpm": round_or_none(hr_mean, 1),
                "efficiency_factor_w_per_bpm": round_or_none(wp / hr_mean, 3) if wp and hr_mean else None,
                "decoupling_pct": decoupling(rows),
            },
            "movement": {
                "distance_m": round_or_none(distance, 1),
                "mean_cadence_rpm": round_or_none(mean(cadences), 1) if cadences else None,
                "mean_speed_kmh": round_or_none(mean(speeds) * 3.6, 1) if speeds else None,
                "mean_temperature_c": round_or_none(mean(temps), 1) if temps else None,
            },
            "pedaling_dynamics": pedaling,
            "classification": {
                "effort_type": effort_type(cp_ratio),
                "execution_pattern": execution_pattern(duration, cp_ratio),
            },
            "metric_presence": segment_metric_presence(powers, hrs, cadences, speeds, distance, pedaling["cycling_dynamics_sample_count"], role),
        }

    def _interval_lap_comparison(self, intervals: list[dict[str, Any]], laps: list[dict[str, Any]]) -> list[dict[str, Any]]:
        rows = []
        for interval in intervals:
            if not interval.get("selected"):
                continue
            for lap in laps:
                overlap = max(0, min(interval["end_s"], lap["end_s"]) - max(interval["start_s"], lap["start_s"]) + 1)
                if overlap <= 0:
                    continue
                i_power = interval["power"]["mean_w"]
                l_power = lap["power"]["mean_w"]
                rows.append(
                    {
                        "interval_id": interval["segment_id"],
                        "lap_id": lap["segment_id"],
                        "overlap_s": overlap,
                        "interval_start_s": interval["start_s"],
                        "interval_duration_s": interval["duration_s"],
                        "lap_start_s": lap["start_s"],
                        "lap_duration_s": lap["duration_s"],
                        "interval_mean_power_w": i_power,
                        "lap_mean_power_w": l_power,
                        "mean_power_delta_w": round_or_none(i_power - l_power, 1) if i_power and l_power else None,
                        "interval_has_pedaling_dynamics": interval["has_pedaling_dynamics"],
                        "lap_has_pedaling_dynamics": lap["has_pedaling_dynamics"],
                    }
                )
        return rows

    def _duration_curves(self, records: list[dict[str, Any]]) -> dict[str, Any]:
        durations = [1, 5, 10, 15, 30, 45, 60, 120, 180, 300, 600, 1200, 1800, 2700, 3600, 5400]
        return {
            "power": curve(records, "power", durations),
            "heart_rate": curve(records, "heart_rate", durations),
            "cadence": curve(records, "cadence", durations),
            "velocity": curve(records, "speed", durations),
        }

    def _distributions(self, records: list[dict[str, Any]]) -> dict[str, Any]:
        return {
            "power_w": histogram(values(records, "power"), bucket_size=25),
            "heart_rate_bpm": histogram(values(records, "heart_rate"), bucket_size=5),
            "cadence_rpm": histogram(values(records, "cadence"), bucket_size=5),
            "speed_kmh": histogram([v * 3.6 for v in values(records, "speed")], bucket_size=2),
        }

    def _metric_presence(self, records: list[dict[str, Any]], intervals: list[dict[str, Any]], laps: list[dict[str, Any]], duration_curves: dict[str, Any]) -> dict[str, Any]:
        has_power = bool(values(records, "power"))
        has_hr = bool(values(records, "heart_rate"))
        has_cadence = bool(values(records, "cadence"))
        has_speed = bool(values(records, "speed"))
        has_alt = bool(values(records, "altitude"))
        has_pd = any(seg["has_pedaling_dynamics"] for seg in intervals + laps)
        return {
            "power": {
                "activity_mean": status(has_power),
                "activity_max": status(has_power),
                "weighted_power": status(has_power),
                "distribution": status(has_power),
                "duration_curve": status(duration_curves["power"]["representative_points"]),
                "auto_segments": status(intervals),
                "user_laps": status(laps),
            },
            "heart_rate": {
                "activity_mean": status(has_hr),
                "distribution": status(has_hr),
                "duration_curve": status(duration_curves["heart_rate"]["representative_points"]),
                "auto_segments": status(intervals),
                "user_laps": status(laps),
            },
            "cadence": {
                "activity_mean": status(has_cadence),
                "duration_curve": status(duration_curves["cadence"]["representative_points"]),
                "auto_segments": status(intervals),
                "user_laps": status(laps),
            },
            "speed": {
                "activity_distance": status(has_speed),
                "duration_curve": status(duration_curves["velocity"]["representative_points"]),
                "auto_segments": status(intervals),
                "user_laps": status(laps),
            },
            "altitude": {
                "activity_total_ascent": status(has_alt),
                "auto_segments": status(has_alt and intervals),
                "user_laps": status(has_alt and laps),
            },
            "terrain": {
                "activity_total_ascent": status(has_alt),
                "auto_segments": status(has_alt and intervals),
                "user_laps": status(has_alt and laps),
            },
            "w_prime": {
                "w_prime_balance": "available" if self.athlete.critical_power_w else "missing",
                "auto_segments": "available" if self.athlete.critical_power_w and self.athlete.w_prime_kj else "not_applicable",
                "user_laps": "available" if self.athlete.critical_power_w and self.athlete.w_prime_kj else "not_applicable",
            },
            "laps": {"user_lap_segments": status(laps), "count": len(laps)},
            "duration_curves": {
                "mode": "standard",
                "power": status(duration_curves["power"]["representative_points"]),
                "heart_rate": status(duration_curves["heart_rate"]["representative_points"]),
                "cadence": status(duration_curves["cadence"]["representative_points"]),
                "velocity": status(duration_curves["velocity"]["representative_points"]),
                "representative_points": "available",
                "full_power_points": "removed",
                "heart_rate_full_points": "removed",
                "cadence_full_points": "removed",
                "velocity_full_points": "removed",
            },
            "pedaling_dynamics": {
                "session": status(has_pd),
                "auto_segments": status(any(seg["has_pedaling_dynamics"] for seg in intervals)),
                "user_laps": status(any(seg["has_pedaling_dynamics"] for seg in laps)),
            },
        }

    def _data_presence_matrix(self, intervals: list[dict[str, Any]], laps: list[dict[str, Any]]) -> dict[str, Any]:
        def compact(seg: dict[str, Any]) -> dict[str, Any]:
            return {
                "segment_id": seg["segment_id"],
                "power": seg["metric_presence"]["power"]["overall"],
                "heart_rate": seg["metric_presence"]["heart_rate"]["overall"],
                "movement": "available" if seg["movement"]["distance_m"] is not None else "missing",
                "terrain": seg["metric_presence"]["terrain"]["overall"],
                "w_prime": "missing" if self.athlete.critical_power_w else "not_applicable",
                "pedaling_dynamics": seg["metric_presence"]["pedaling_dynamics"]["overall"],
                "has_pedaling_dynamics": seg["has_pedaling_dynamics"],
                "metric_presence": seg["metric_presence"],
            }

        return {
            "metric_status_values": ["available", "missing", "removed", "not_applicable"],
            "duration_curves": {
                "mode": "standard",
                "representative_points": "available",
                "full_power_points": "removed",
                "heart_rate_cadence_velocity_full_points": "removed",
            },
            "signals": {
                "power_distribution": "available",
                "heart_rate_distribution": "available",
                "session_pedaling_dynamics": "available" if any(seg["has_pedaling_dynamics"] for seg in intervals + laps) else "missing",
                "stream_processing": "available",
            },
            "auto_interval_segments": [compact(seg) for seg in intervals],
            "user_lap_segments": [compact(seg) for seg in laps],
        }

    def _physiology(self, records: list[dict[str, Any]], w_prime_series: dict[str, Any]) -> dict[str, Any]:
        cp = self.athlete.critical_power_w
        powers = values(records, "power")
        above = [p for p in powers if cp and p > cp]
        w_prime_summary = w_prime_series.get("summary") if isinstance(w_prime_series, dict) else {}
        return {
            "critical_power": {
                "critical_power_w": cp,
                "w_prime_kj": self.athlete.w_prime_kj,
                "time_above_cp_s": len(above) if cp else None,
                "work_above_cp_kj": round_or_none(sum(p - cp for p in above) / 1000, 1) if cp else None,
                "severe_domain_bout_count": count_bouts([p > cp for p in powers]) if cp else None,
                "estimated_min_reserve_balance_kj": w_prime_summary.get("min_balance_kj"),
                "notes": [] if self.athlete.w_prime_kj else ["w_prime_kj not provided"],
            },
            "w_prime_balance": {
                "schema_version": "w_prime_balance.v1",
                "method": w_prime_series.get("method", "critical_power_summary_only") if isinstance(w_prime_series, dict) else "critical_power_summary_only",
                "inputs": {"critical_power_w": cp, "w_prime_kj": self.athlete.w_prime_kj, "point_step_s": 1},
                "summary": {
                    "min_balance_kj": w_prime_summary.get("min_balance_kj"),
                    "min_balance_pct": w_prime_summary.get("min_balance_pct"),
                    "end_balance_kj": w_prime_summary.get("end_balance_kj"),
                    "end_balance_pct": w_prime_summary.get("end_balance_pct"),
                    "total_depletion_kj": w_prime_summary.get("total_depletion_kj"),
                    "total_recovery_kj": w_prime_summary.get("total_recovery_kj"),
                    "time_below_20pct_s": w_prime_summary.get("time_below_20pct_s"),
                },
                "points": "removed",
            },
        }

    def _w_prime_balance_series(self, records: list[dict[str, Any]]) -> dict[str, Any]:
        """W′bal with Skiba's differential model (2015), the fast-recovery model that matches Intervals.icu's chart.

        Above CP:  W′ -= (P - CP) * dt
        Below CP:  W′ += (CP - P) * (W′0 - W′) / W′0 * dt
        Missing power counts as 0 W (recovery). One value per record, so segments can read their own W′bal.
        """
        cp = self.athlete.critical_power_w
        w_prime_kj = self.athlete.w_prime_kj
        if not cp or not w_prime_kj or not values(records, "power"):
            return {
                "method": "critical_power_w_prime_balance_preliminary",
                "summary": {},
                "notes": ["critical_power_w or w_prime_kj not provided"],
            }

        capacity_j = float(w_prime_kj) * 1000.0
        balance = capacity_j
        min_balance = balance
        total_depletion = 0.0
        total_recovery = 0.0
        below_20 = 0
        series: list[float] = []
        by_record: list[float] = []
        prev_t = None
        for row in records:
            t = row.get("elapsed_s")
            dt = 1.0 if prev_t is None or t is None else max(0.0, min(float(t) - float(prev_t), 10.0)) or 1.0
            prev_t = t if t is not None else prev_t
            power = float(row["power"]) if row.get("power") is not None else 0.0
            if power > cp:
                delta = (power - cp) * dt
                balance = max(0.0, balance - delta)
                total_depletion += delta
            else:
                recovery = (cp - power) * (capacity_j - balance) / capacity_j * dt
                balance = min(capacity_j, balance + recovery)
                total_recovery += recovery
            min_balance = min(min_balance, balance)
            if balance <= capacity_j * 0.2:
                below_20 += int(round(dt))
            by_record.append(balance / 1000.0)
            if row.get("power") is not None:
                series.append(balance / capacity_j * 100)

        return {
            "pct_series": series,
            "kj_by_record": by_record,
            "method": "skiba_2015_differential",
            "method_label": "Skiba 2015 differential（Intervals.icuのW′bal表示と同じ考え方の回復が速いモデル）",
            "summary": {
                "capacity_kj": round_or_none(w_prime_kj, 1),
                "min_balance_kj": round_or_none(min_balance / 1000.0, 1),
                "min_balance_pct": round_or_none(min_balance / capacity_j * 100, 1),
                "end_balance_kj": round_or_none(balance / 1000.0, 1),
                "end_balance_pct": round_or_none(balance / capacity_j * 100, 1),
                "total_depletion_kj": round_or_none(total_depletion / 1000.0, 1),
                "total_recovery_kj": round_or_none(total_recovery / 1000.0, 1),
                "time_below_20pct_s": below_20,
            },
            "points": "removed",
        }

    def _coach_context(self, load: dict[str, Any], intervals: list[dict[str, Any]]) -> dict[str, Any]:
        intense = any((seg["power"]["cp_ratio"] or 0) >= 1 for seg in intervals)
        long_work = sum(seg["duration_s"] for seg in intervals if seg.get("selected", False))
        return {
            "session_type_guess": "high_intensity_or_race_like" if intense else "endurance_or_tempo",
            "main_stimulus": "severe_domain_power" if intense else "aerobic_power",
            "fatigue_signal": "substantial_work_above_cp" if intense or (load.get("session_load_score") or 0) > 80 else "moderate_session_load",
            "data_quality_notes": [],
            "scope_note": "single FIT file only; long-term fatigue, adaptation, and peaking decisions require history",
            "selected_work_duration_s": long_work,
        }

    def _data_quality(self, records: list[dict[str, Any]]) -> list[str]:
        notes = []
        if not values(records, "power"):
            notes.append("power missing")
        if not values(records, "heart_rate"):
            notes.append("heart_rate missing")
        if not values(records, "cadence"):
            notes.append("cadence missing")
        return notes

    def _llm_segment(self, seg: dict[str, Any]) -> dict[str, Any]:
        return {
            "segment_id": seg["segment_id"],
            "segment_role": seg["segment_role"],
            "has_pedaling_dynamics": seg["has_pedaling_dynamics"],
            "selected": seg.get("selected", False),
            "start_s": seg["start_s"],
            "end_s": seg["end_s"],
            "duration_s": seg["duration_s"],
            "mean_power_w": seg["power"]["mean_w"],
            "weighted_power_w": seg["power"]["weighted_w"],
            "cp_ratio": seg["power"]["cp_ratio"],
            "mean_heart_rate_bpm": seg["heart_rate"]["mean_bpm"],
            "effort_type": seg["classification"]["effort_type"],
            "execution_pattern": seg["classification"].get("execution_pattern"),
            "metric_presence": simple_presence(seg),
        }

    def _llm_lap(self, seg: dict[str, Any]) -> dict[str, Any]:
        data = self._llm_segment(seg)
        data.pop("selected", None)
        data.pop("execution_pattern", None)
        return data


def normalize_record(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "elapsed_s": row.get("elapsed_s"),
        "power": as_float(row.get("power")),
        "heart_rate": as_float(row.get("heart_rate")),
        "cadence": as_float(row.get("cadence")),
        "speed": as_float(row.get("enhanced_speed") or row.get("speed")),
        "distance": as_float(row.get("distance")),
        "altitude": as_float(row.get("enhanced_altitude") or row.get("altitude")),
        "temperature": as_float(row.get("temperature")),
        "left_right_balance_pct": as_float(first_present(row, "left_right_balance", "left_balance", "left_power_balance", "power_balance", "left_right_balance_left")),
        "left_platform_center_offset_mm": as_float(first_present(row, "left_platform_center_offset", "left_pco", "left_platform_center_offset_mm", "left_platform_center_offset_value")),
        "right_platform_center_offset_mm": as_float(first_present(row, "right_platform_center_offset", "right_pco", "right_platform_center_offset_mm", "right_platform_center_offset_value")),
        "left_torque_effectiveness_pct": as_float(first_present(row, "left_torque_effectiveness", "left_torque_effectiveness_pct", "left_torque_effectiveness_percent")),
        "right_torque_effectiveness_pct": as_float(first_present(row, "right_torque_effectiveness", "right_torque_effectiveness_pct", "right_torque_effectiveness_percent")),
        "left_pedal_smoothness_pct": as_float(first_present(row, "left_pedal_smoothness", "left_pedal_smoothness_pct", "left_pedal_smoothness_percent", "pedal_smoothness")),
        "right_pedal_smoothness_pct": as_float(first_present(row, "right_pedal_smoothness", "right_pedal_smoothness_pct", "right_pedal_smoothness_percent", "pedal_smoothness")),
        "left_power_phase_start_deg": as_float(first_present(row, "left_power_phase_start", "left_power_phase_start_angle", "left_power_phase_start_deg")) or as_float_index(row.get("left_power_phase"), 0),
        "left_power_phase_end_deg": as_float(first_present(row, "left_power_phase_end", "left_power_phase_end_angle", "left_power_phase_end_deg")) or as_float_index(row.get("left_power_phase"), 1),
        "right_power_phase_start_deg": as_float(first_present(row, "right_power_phase_start", "right_power_phase_start_angle", "right_power_phase_start_deg")) or as_float_index(row.get("right_power_phase"), 0),
        "right_power_phase_end_deg": as_float(first_present(row, "right_power_phase_end", "right_power_phase_end_angle", "right_power_phase_end_deg")) or as_float_index(row.get("right_power_phase"), 1),
        "left_peak_power_phase_start_deg": as_float(first_present(row, "left_peak_power_phase_start", "left_peak_power_phase_start_angle", "left_peak_power_phase_start_deg", "left_power_phase_peak_start", "left_power_phase_peak_start_angle")) or as_float_index(first_present(row, "left_peak_power_phase", "left_power_phase_peak"), 0),
        "left_peak_power_phase_end_deg": as_float(first_present(row, "left_peak_power_phase_end", "left_peak_power_phase_end_angle", "left_peak_power_phase_end_deg", "left_power_phase_peak_end", "left_power_phase_peak_end_angle")) or as_float_index(first_present(row, "left_peak_power_phase", "left_power_phase_peak"), 1),
        "right_peak_power_phase_start_deg": as_float(first_present(row, "right_peak_power_phase_start", "right_peak_power_phase_start_angle", "right_peak_power_phase_start_deg", "right_power_phase_peak_start", "right_power_phase_peak_start_angle")) or as_float_index(first_present(row, "right_peak_power_phase", "right_power_phase_peak"), 0),
        "right_peak_power_phase_end_deg": as_float(first_present(row, "right_peak_power_phase_end", "right_peak_power_phase_end_angle", "right_peak_power_phase_end_deg", "right_power_phase_peak_end", "right_power_phase_peak_end_angle")) or as_float_index(first_present(row, "right_peak_power_phase", "right_power_phase_peak"), 1),
    }


def cycling_dynamics_field_inventory(field_inventory: dict[str, list[str]]) -> dict[str, Any]:
    record_fields = field_inventory.get("record") or []
    lap_fields = field_inventory.get("lap") or []
    matched_record_fields = sorted(
        field
        for field in record_fields
        if any(alias in field.lower() for aliases in CYCLING_DYNAMICS_FIELD_GROUPS.values() for alias in aliases)
    )
    groups = {}
    for group, aliases in CYCLING_DYNAMICS_FIELD_GROUPS.items():
        matched = sorted(field for field in record_fields if any(alias in field.lower() for alias in aliases))
        groups[group] = {
            "status": "available" if matched else "missing",
            "record_fields": matched,
        }
    return {
        "record_field_count": len(record_fields),
        "lap_field_count": len(lap_fields),
        "matched_record_fields": matched_record_fields,
        "groups": groups,
        "note": "missing means the FIT file did not expose that field name to fitparse; Intervals-generated FIT files may omit Garmin cycling dynamics.",
    }


def normalize_lap(row: dict[str, Any], first_ts: Any = None) -> dict[str, Any]:
    start = row.get("start_time")
    timestamp = row.get("timestamp")
    duration = as_float(row.get("total_timer_time") or row.get("total_elapsed_time"))
    start_s = 0
    if first_ts and start:
        start_s = max(0, int((start - first_ts).total_seconds()))
    elif start and timestamp and duration:
        start_s = max(0, int((timestamp - start).total_seconds() - duration))
    return {
        "start_s": start_s,
        "duration_s": int(duration) if duration else None,
        "total_elapsed_time_s": as_float(row.get("total_elapsed_time")),
        "total_timer_time_s": as_float(row.get("total_timer_time")),
        "total_distance_m": as_float(row.get("total_distance")),
        "avg_power_w": as_float(row.get("avg_power")),
        "max_power_w": as_float(row.get("max_power")),
        "normalized_power_w": as_float(row.get("normalized_power")),
        "avg_heart_rate_bpm": as_float(row.get("avg_heart_rate")),
        "max_heart_rate_bpm": as_float(row.get("max_heart_rate")),
        "source_message": "lap",
    }


def values(records: list[dict[str, Any]], key: str) -> list[float]:
    return [row[key] for row in records if row.get(key) is not None]


def normalized_power(powers: list[float]) -> float | None:
    if not powers:
        return None
    if len(powers) < 30:
        return mean(powers)
    rolling = []
    window = sum(powers[:30])
    rolling.append(window / 30)
    for idx in range(30, len(powers)):
        window += powers[idx] - powers[idx - 30]
        rolling.append(window / 30)
    return sum(v**4 for v in rolling) ** 0.25 / (len(rolling) ** 0.25)


def best_average(values_: list[float], duration_s: int) -> float | None:
    if not values_:
        return None
    if len(values_) <= duration_s:
        return mean(values_)
    window = sum(values_[:duration_s])
    best = window
    for idx in range(duration_s, len(values_)):
        window += values_[idx] - values_[idx - duration_s]
        best = max(best, window)
    return best / duration_s


def curve(records: list[dict[str, Any]], key: str, durations: list[int]) -> dict[str, Any]:
    vals = values(records, key)
    points = []
    for duration in durations:
        best = best_average(vals, duration)
        if best is not None:
            points.append({"duration_s": duration, "best_average": round_or_none(best, 1)})
    return {"mode": "standard", "representative_points": points, "points": "removed"}


def histogram(vals: list[float], bucket_size: int) -> list[dict[str, Any]]:
    if not vals:
        return []
    buckets: dict[int, int] = {}
    for value in vals:
        bucket = int(value // bucket_size) * bucket_size
        buckets[bucket] = buckets.get(bucket, 0) + 1
    return [{"from": key, "to": key + bucket_size, "seconds": buckets[key]} for key in sorted(buckets)]


def total_ascent(altitudes: list[float]) -> float | None:
    if len(altitudes) < 2:
        return None
    gain = 0.0
    for prev, cur in zip(altitudes, altitudes[1:]):
        if cur > prev:
            gain += cur - prev
    return gain


def estimated_torque(records: list[dict[str, Any]]) -> dict[str, Any]:
    vals = []
    for row in records:
        power = row.get("power")
        cadence = row.get("cadence")
        if power is None or not cadence:
            continue
        omega = cadence * 2 * math.pi / 60
        if omega > 0:
            vals.append(power / omega)
    return {
        "mean_nm": round_or_none(mean(vals), 1) if vals else None,
        "max_nm": round_or_none(max(vals), 1) if vals else None,
        "sample_count": len(vals),
    }


def pedaling_dynamics(records: list[dict[str, Any]], torque: dict[str, Any]) -> dict[str, Any]:
    left_balance = values(records, "left_right_balance_pct")
    left_pco = values(records, "left_platform_center_offset_mm")
    right_pco = values(records, "right_platform_center_offset_mm")
    left_te = values(records, "left_torque_effectiveness_pct")
    right_te = values(records, "right_torque_effectiveness_pct")
    left_ps = values(records, "left_pedal_smoothness_pct")
    right_ps = values(records, "right_pedal_smoothness_pct")
    pp = phase_summary(records, "power_phase")
    peak_pp = phase_summary(records, "peak_power_phase")
    cycling_dynamics_sample_count = max(
        len(left_balance),
        len(left_pco),
        len(right_pco),
        len(left_te),
        len(right_te),
        len(left_ps),
        len(right_ps),
        pp.get("sample_count", 0),
        peak_pp.get("sample_count", 0),
    )
    sample_count = max(
        cycling_dynamics_sample_count,
        torque.get("sample_count", 0),
    )
    return {
        "sample_count": sample_count,
        "cycling_dynamics_sample_count": cycling_dynamics_sample_count,
        "has_cycling_dynamics": cycling_dynamics_sample_count > 0,
        "left_right_balance": {
            "mean_left_pct": round_or_none(mean(left_balance), 1) if left_balance else None,
            "min_left_pct": round_or_none(min(left_balance), 1) if left_balance else None,
            "max_left_pct": round_or_none(max(left_balance), 1) if left_balance else None,
            "sample_count": len(left_balance),
        },
        "platform_center_offset": {
            "left_mean_mm": round_or_none(mean(left_pco), 1) if left_pco else None,
            "right_mean_mm": round_or_none(mean(right_pco), 1) if right_pco else None,
            "left_sample_count": len(left_pco),
            "right_sample_count": len(right_pco),
        },
        "power_phase": pp,
        "peak_power_phase": peak_pp,
        "torque_effectiveness": {
            "left_mean_pct": round_or_none(mean(left_te), 1) if left_te else None,
            "right_mean_pct": round_or_none(mean(right_te), 1) if right_te else None,
            "left_sample_count": len(left_te),
            "right_sample_count": len(right_te),
        },
        "pedal_smoothness": {
            "left_mean_pct": round_or_none(mean(left_ps), 1) if left_ps else None,
            "right_mean_pct": round_or_none(mean(right_ps), 1) if right_ps else None,
            "left_sample_count": len(left_ps),
            "right_sample_count": len(right_ps),
        },
        "estimated_crank_torque": torque,
    }


def phase_summary(records: list[dict[str, Any]], prefix: str) -> dict[str, Any]:
    left_start = values(records, f"left_{prefix}_start_deg")
    left_end = values(records, f"left_{prefix}_end_deg")
    right_start = values(records, f"right_{prefix}_start_deg")
    right_end = values(records, f"right_{prefix}_end_deg")
    left_widths = [phase_width(start, end) for start, end in zip(left_start, left_end)]
    right_widths = [phase_width(start, end) for start, end in zip(right_start, right_end)]
    left_widths = [value for value in left_widths if value is not None]
    right_widths = [value for value in right_widths if value is not None]
    all_starts = left_start + right_start
    all_ends = left_end + right_end
    all_widths = left_widths + right_widths
    return {
        "average_start_mean_deg": round_or_none(mean(all_starts), 1) if all_starts else None,
        "average_end_mean_deg": round_or_none(mean(all_ends), 1) if all_ends else None,
        "average_width_mean_deg": round_or_none(mean(all_widths), 1) if all_widths else None,
        "left_start_mean_deg": round_or_none(mean(left_start), 1) if left_start else None,
        "left_end_mean_deg": round_or_none(mean(left_end), 1) if left_end else None,
        "left_width_mean_deg": round_or_none(mean(left_widths), 1) if left_widths else None,
        "right_start_mean_deg": round_or_none(mean(right_start), 1) if right_start else None,
        "right_end_mean_deg": round_or_none(mean(right_end), 1) if right_end else None,
        "right_width_mean_deg": round_or_none(mean(right_widths), 1) if right_widths else None,
        "sample_count": max(len(left_start), len(left_end), len(right_start), len(right_end)),
    }


def phase_width(start: float | None, end: float | None) -> float | None:
    if start is None or end is None:
        return None
    width = end - start
    if width < 0:
        width += 360
    return width


def segment_metric_presence(powers, hrs, cadences, speeds, distance, torque_count, role) -> dict[str, Any]:
    return {
        "power": {
            "overall": status(powers),
            "mean_w": status(powers),
            "weighted_w": status(powers),
            "max_w": status(powers),
            "work_kj": status(powers),
            "cp_ratio": status(powers),
        },
        "heart_rate": {
            "overall": status(hrs),
            "mean_bpm": status(hrs),
            "efficiency_factor_w_per_bpm": status(powers and hrs),
            "decoupling_pct": status(powers and hrs),
        },
        "cadence": {"overall": status(cadences), "mean_rpm": status(cadences)},
        "speed": {"overall": status(speeds), "mean_kmh": status(speeds), "distance_m": status(distance)},
        "altitude": {"overall": "missing", "mean_m": "missing"},
        "terrain": {
            "overall": "missing",
            "ascent_m": "missing",
            "descent_m": "missing",
            "mean_grade_pct": "missing",
            "vam_m_per_h": "missing",
        },
        "w_prime": {"overall": "not_applicable", "start_pct": "not_applicable", "end_pct": "not_applicable", "min_pct": "not_applicable"},
        "laps": {"overall": "available" if role == "user_lap" else "not_applicable"},
        "pedaling_dynamics": {"overall": "available" if torque_count else "missing"},
    }


def simple_presence(seg: dict[str, Any]) -> dict[str, str]:
    mp = seg["metric_presence"]
    return {
        "power": mp["power"]["overall"],
        "heart_rate": mp["heart_rate"]["overall"],
        "cadence": mp["cadence"]["overall"],
        "speed": mp["speed"]["overall"],
        "altitude": mp["altitude"]["overall"],
        "terrain": mp["terrain"]["overall"],
        "w_prime": mp["w_prime"]["overall"],
        "laps": mp["laps"]["overall"],
        "pedaling_dynamics": mp["pedaling_dynamics"]["overall"],
    }


def merge_short_gaps(ranges, records, max_gap_s):
    if not ranges:
        return []
    merged = [ranges[0]]
    for start, end in ranges[1:]:
        prev_start, prev_end = merged[-1]
        gap = records[start]["elapsed_s"] - records[prev_end]["elapsed_s"]
        if gap <= max_gap_s:
            merged[-1] = (prev_start, end)
        else:
            merged.append((start, end))
    return merged


def nearest_index(records: list[dict[str, Any]], elapsed_s: float | int) -> int:
    return min(range(len(records)), key=lambda i: abs(records[i]["elapsed_s"] - elapsed_s))


def decoupling(records: list[dict[str, Any]]) -> float | None:
    if len(records) < 120:
        return None
    mid = len(records) // 2
    first = efficiency(records[:mid])
    second = efficiency(records[mid:])
    if not first or not second:
        return None
    # Pa:HR decoupling: positive = heart rate drifted up relative to power in the second half (worse).
    return round_or_none((first - second) / first * 100, 2)


def efficiency(records: list[dict[str, Any]]) -> float | None:
    powers = values(records, "power")
    hrs = values(records, "heart_rate")
    if not powers or not hrs:
        return None
    return mean(powers) / mean(hrs)


def effort_type(cp_ratio: float | None) -> str:
    if cp_ratio is None:
        return "unknown"
    if cp_ratio >= 1.05:
        return "vo2_or_severe"
    if cp_ratio >= 0.95:
        return "threshold"
    if cp_ratio >= 0.82:
        return "sst_or_tempo"
    if cp_ratio >= 0.6:
        return "endurance"
    return "very_easy_recovery"


def execution_pattern(duration: int, cp_ratio: float | None) -> str | None:
    if cp_ratio is None:
        return None
    if duration >= 600 and cp_ratio >= 0.85:
        return "race_like_long_press"
    if duration < 180 and cp_ratio >= 1:
        return "short_high_power_bout"
    return "steady_segment"


def count_bouts(flags: list[bool]) -> int:
    count = 0
    in_bout = False
    for flag in flags:
        if flag and not in_bout:
            count += 1
            in_bout = True
        elif not flag:
            in_bout = False
    return count


def available(value: Any) -> str:
    return status(value)


def status(value: Any) -> str:
    return "available" if value else "missing"


def as_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def as_float_index(value: Any, index: int) -> float | None:
    if not isinstance(value, (list, tuple)):
        return None
    if index >= len(value):
        return None
    return as_float(value[index])


def first_present(data: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in data and data[key] not in (None, ""):
            return data[key]
    return None


def round_or_none(value: Any, digits: int) -> Any:
    if value is None:
        return None
    rounded = round(float(value), digits)
    return int(rounded) if digits == 0 else rounded


def chart_series(
    records: list[dict[str, Any]],
    wbal_pct: list[float] | None,
    segments: list[dict[str, Any]],
    bin_s: int = 30,
) -> dict[str, Any]:
    """30-second averages of power / HR (and W'bal %) for the app's ride chart."""
    bins: dict[int, dict[str, list[float]]] = {}
    power_index = 0
    for row in records:
        key = int(row["elapsed_s"] // bin_s)
        bucket = bins.setdefault(key, {"power": [], "hr": [], "wbal": []})
        if row.get("power") is not None:
            bucket["power"].append(float(row["power"]))
            if wbal_pct and power_index < len(wbal_pct):
                bucket["wbal"].append(wbal_pct[power_index])
            power_index += 1
        if row.get("heart_rate") is not None:
            bucket["hr"].append(float(row["heart_rate"]))
    points = []
    for key in sorted(bins):
        bucket = bins[key]
        points.append(
            {
                "min": round(key * bin_s / 60, 2),
                "power": round(mean(bucket["power"]), 0) if bucket["power"] else None,
                "hr": round(mean(bucket["hr"]), 0) if bucket["hr"] else None,
                "wbal": round(min(bucket["wbal"]), 1) if bucket["wbal"] else None,
            }
        )
    marks = []
    for seg in segments[:8]:
        if seg.get("start_s") is None or seg.get("end_s") is None:
            continue
        marks.append(
            {
                "id": seg.get("segment_id"),
                "start": round(seg["start_s"] / 60, 2),
                "end": round(seg["end_s"] / 60, 2),
                "decoupling": (seg.get("heart_rate") or {}).get("decoupling_pct"),
            }
        )
    return {
        "points": points,
        "segments": marks,
        "decoupling_pct": decoupling(records),
        "has_wbal": any(p["wbal"] is not None for p in points),
    }


def annotate_segment_wbal(seg: dict[str, Any], records: list[dict[str, Any]], wbal_kj: list[float], capacity_kj: float) -> None:
    """Add start / min / end W′bal (kJ and %) to a segment from the per-record W′bal series."""
    start_s, end_s = seg.get("start_s"), seg.get("end_s")
    if start_s is None or end_s is None or not capacity_kj:
        return
    idx = [i for i, row in enumerate(records) if row.get("elapsed_s") is not None and start_s <= row["elapsed_s"] <= end_s]
    if not idx:
        return
    window = [wbal_kj[i] for i in idx]
    start_kj, min_kj, end_kj = window[0], min(window), window[-1]
    seg["w_prime"] = {
        "start_kj": round(start_kj, 1),
        "min_kj": round(min_kj, 1),
        "end_kj": round(end_kj, 1),
        "min_pct": round(min_kj / capacity_kj * 100, 1),
        "end_pct": round(end_kj / capacity_kj * 100, 1),
    }
    presence = (seg.get("metric_presence") or {}).get("w_prime")
    if isinstance(presence, dict):
        for key in presence:
            presence[key] = "available"
