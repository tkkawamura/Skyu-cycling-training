from __future__ import annotations

import base64
import json
import os
import gzip
import re
import tempfile
from html import escape
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import streamlit as st
import streamlit.components.v1 as components
from dotenv import load_dotenv

from services.fit_context import AthleteInputs, FitActivityContextBuilder
from services.intervals import IntervalsClient, IntervalsConfig, IntervalsError
from services.nutrition import compute_day_plan
from services.goal_phase import GOAL_STAGES_KG, condition_baselines, decide_mode
from services import weekly_review
from services import strava
from services import insights
from services import github_log


load_dotenv()

APP_VERSION = "2026-12-11-claude-wbal-fixes-v79"

FUELING_SETS = {
    "高強度": (
        "起床直後練習前: プロテイン50%+水200ml+コーヒー100ml+ベータアラニン1.65g+塩1g+MD20g、バナナ1本 / "
        "練習中: 1Lボトル（水+MD60g+EAA5g+塩0.5g）、650mlボトル（水+パラチノース20g+EAA5g+塩0.5g）"
    ),
    "2時間のZ2またはZ2上側": (
        "起床直後練習前: プロテイン50%+水200ml+コーヒー100ml+ベータアラニン1.65g+塩1g+MD10g、バナナ1本 / "
        "練習中: 1Lボトル（水+MD40g+EAA5g+塩0.5g）、650mlボトル（水+パラチノース20g+EAA5g）"
    ),
    "1時間半以内低強度": (
        "起床直後練習前: プロテイン50%+水100ml+コーヒー100ml+ベータアラニン1.65g+塩0.5g / "
        "練習中: 650mlボトル（水+パラチノース20g+EAA5g）"
    ),
}
DAY_TYPES = {
    "デスクワーク": "デスクワーク日（約3,000歩、生活分1,750kcal）",
    "外出": "外出日（約10,000歩、生活分1,950kcal、炭水化物+50g）",
}
GOAL_LABEL = "富士ヒル70分 → 最終65分（54.6kg時）"
TARGET_FTP_W = 280
FUJI_TARGET_MINUTES = (70, 65)
TARGET_BODY_MASS_KG = GOAL_STAGES_KG[-1]  # final goal (BMI of 175cm/60kg at 167cm)
CLAUDE_OPEN_URL = "https://claude.ai/project/01a1be12-a82b-7506-88ba-98ac98b62d43"
FUELING_TOTALS = {
    "高強度": {"kcal": 525, "p": 12.1, "f": 0.6, "c": 119.6},
    "2時間のZ2またはZ2上側": {"kcal": 411, "p": 12.1, "f": 0.6, "c": 91.0},
    "1時間半以内低強度": {"kcal": 147, "p": 11.2, "f": 0.4, "c": 25.2},
}


def fueling_totals_text(name: str | None, carb_adjust_g: float = 0) -> str | None:
    totals = FUELING_TOTALS.get(name or "")
    if not totals:
        return None
    kcal = totals["kcal"] + carb_adjust_g * 4
    carbs = totals["c"] + carb_adjust_g
    return f"{kcal:.0f}kcal / P{totals['p']}g / F{totals['f']}g / C{carbs:.1f}g"


FUELING_MEMO_MD = """
**■ 高強度**：525kcal / P12.1g / F0.6g / C119.6g
- 起床直後・練習前：プロテイン50%＋水200ml＋コーヒー100ml＋ベータアラニン1.65g＋塩1g＋MD20g、バナナ1本
- 練習中：1Lボトル（水＋MD60g＋EAA5g＋塩0.5g）、650mlボトル（水＋パラチノース20g＋EAA5g＋塩0.5g）

**■ Z2 2時間（2時間のZ2またはZ2上側）**：411kcal / P12.1g / F0.6g / C91.0g
- 起床直後・練習前：プロテイン50%＋水200ml＋コーヒー100ml＋ベータアラニン1.65g＋塩1g＋MD10g、バナナ1本
- 練習中：1Lボトル（水＋MD40g＋EAA5g＋塩0.5g）、650mlボトル（水＋パラチノース20g＋EAA5g）

**■ 低強度（1時間半以内低強度）**：147kcal / P11.2g / F0.4g / C25.2g
- 起床直後・練習前：プロテイン50%＋水100ml＋コーヒー100ml＋ベータアラニン1.65g＋塩0.5g
- 練習中：650mlボトル（水＋パラチノース20g＋EAA5g）
"""

FUELING_PHOTO = "カロミル写真"
FUELING_NONE = "補給なし"
SHORT_LABELS = {
    "高強度": "高強度",
    "2時間のZ2またはZ2上側": "Z2 2時間",
    "1時間半以内低強度": "低強度",
    "カロミル写真": "写真",
    "補給なし": "補給なし",
    "低強度もしくはレスト": "低強度・レスト",
    "低強度（90分以内）": "低強度",
    "レスト": "レスト",
    "未定（低強度かレスト）": "未定",
}
TOMORROW_OPTIONS = ["高強度", "2時間のZ2またはZ2上側", "低強度もしくはレスト"]
DETAILED_HISTORY_DAYS = 14
LONG_HISTORY_DAYS = 42


def main() -> None:
    st.set_page_config(page_title="S級コーチ", layout="wide")
    inject_styles()
    st.markdown(f'<h1 class="app-title">{icon_img_tag()}<span>S級コーチ</span></h1>', unsafe_allow_html=True)
    st.caption(f"アプリ版: {APP_VERSION}")

    render_strava_setup()
    if st.query_params.get("check") == "github":
        token = str(secret_or_env("GITHUB_TOKEN", "") or "")
        repo = str(secret_or_env("GITHUB_REPO", "tkkawamura/Skyu-cycling-training") or "tkkawamura/Skyu-cycling-training")
        st.code("\n".join(github_log.diagnose(token, repo)))

    lookback_days = max(LONG_HISTORY_DAYS, int_setting("LOOKBACK_DAYS", LONG_HISTORY_DAYS))
    intervals_snapshot = load_intervals_snapshot(lookback_days)
    render_startup_intervals_snapshot(intervals_snapshot)
    metrics = (intervals_snapshot.get("payload") or {}).get("metrics") or {}

    cp = int(to_float(metrics.get("ftp")) or int_setting("ATHLETE_CRITICAL_POWER_W", 250))
    body_mass = float(to_float(metrics.get("weight")) or float_setting("ATHLETE_BODY_MASS_KG", 63.0))
    max_hr = int(to_float(metrics.get("max_heart_rate")) or int_setting("ATHLETE_MAX_HEART_RATE_BPM", 178))
    w_prime = float(to_float(metrics.get("w_prime_capacity")) or float_setting("ATHLETE_W_PRIME_KJ", 0.0))

    with st.form("coach_inputs", border=False):
        subjective_note = st.text_area("自己分析（Xに投稿した文章をそのまま）", value="", placeholder="脚の感覚、きつかった区間、睡眠、疲労感など", height=68)
        with st.popover("トレーニング前・中の補給（メニュー内訳はこちら）"):
            st.markdown(FUELING_MEMO_MD)
        fueling_set = st.segmented_control(
            "トレーニング前・中の補給",
            [*FUELING_SETS, FUELING_PHOTO, FUELING_NONE],
            format_func=lambda option: SHORT_LABELS.get(option, option),
            label_visibility="collapsed",
        )
        carb_adjust_g = st.number_input("糖質調整（g）", min_value=-200, max_value=200, value=0, step=5, format="%d")
        tomorrow_plan = st.segmented_control(
            "明日のトレーニング（FTPテスト・レースは「高強度」）",
            TOMORROW_OPTIONS,
            format_func=lambda option: SHORT_LABELS.get(option, option),
        )
        day_type = st.segmented_control("今日の活動", list(DAY_TYPES), default="デスクワーク")
        manual_maintain = st.toggle("今日は維持（体調のサインがある日）", value=False)

        uploaded_file = None
        uploaded_file = st.file_uploader("FIT / JSON（自動取得できない場合のみ）")
        submitted = st.form_submit_button("Claude貼り付け用テキストを生成", type="primary", use_container_width=True)

    if submitted and not fueling_set:
        st.error("トレーニング前・中の補給を選んでください（カロミルの写真を添付する日は「写真」、補給していない日は「なし」）。")
    elif submitted and not tomorrow_plan:
        st.error("明日のトレーニングを選んでください（赤字と炭水化物の配分が変わります）。")
    elif submitted:
        with st.spinner("Intervals.icu情報とFITを解析しています..."):
            context = generate_context(
                lookback_days=int(lookback_days),
                athlete=AthleteInputs(
                    critical_power_w=float(cp) if cp else None,
                    body_mass_kg=float(body_mass) if body_mass else None,
                    max_heart_rate_bpm=float(max_hr) if max_hr else None,
                    w_prime_kj=float(w_prime) if w_prime else None,
                ),
                uploaded_file=uploaded_file,
                manual_inputs={
                    "subjective_note": subjective_note.strip() or None,
                    "fueling_set": fueling_set,
                    "fueling_set_detail": FUELING_SETS.get(fueling_set) if fueling_set else None,
                    "fueling_set_totals": fueling_totals_text(fueling_set),
                    "carb_adjust_g": int(carb_adjust_g) if carb_adjust_g else 0,
                    "fueling_set_totals_adjusted": fueling_totals_text(fueling_set, carb_adjust_g) if carb_adjust_g else None,
                    "tomorrow_plan": tomorrow_plan,
                    "day_type": DAY_TYPES.get(day_type or "デスクワーク"),
                    "day_type_key": day_type or "デスクワーク",
                    "manual_maintain": bool(manual_maintain),
                },
                intervals_snapshot=intervals_snapshot,
                include_prompt=True,
            )
        context["strava_log"] = dict(zip(("ok", "text"), write_strava_note(context)))
        context["daily_log"] = dict(zip(("ok", "text"), write_daily_log(context)))
        context["github_log"] = dict(zip(("ok", "text"), save_github_report(context)))
        render_context(context)


def icon_img_tag() -> str:
    icon_path = Path(__file__).parent / "static" / "coach_icon.png"
    try:
        encoded = base64.b64encode(icon_path.read_bytes()).decode("ascii")
    except OSError:
        return ""
    return f'<img class="app-icon" src="data:image/png;base64,{encoded}" alt="">'


def load_intervals_snapshot(lookback_days: int) -> dict[str, Any]:
    today = datetime.now(ZoneInfo("Asia/Tokyo")).date()
    oldest = today - timedelta(days=lookback_days)
    newest = today + timedelta(days=1)
    data_dir = "data"
    intervals_client = IntervalsClient(
        IntervalsConfig(
            api_key=secret_or_env("INTERVALS_API_KEY", ""),
            athlete_id=str(secret_or_env("INTERVALS_ATHLETE_ID", "0")),
            base_url=secret_or_env("INTERVALS_BASE_URL", "https://intervals.icu"),
            data_dir=data_dir,
            download_fit=False,
            request_timeout_s=int_setting("INTERVALS_REQUEST_TIMEOUT_S", 8),
            max_fit_attempts=int_setting("FIT_MAX_ATTEMPTS", 24),
        )
    )
    warnings = []
    try:
        payload = intervals_client.collect_dashboard(oldest=oldest, newest=newest)
        source = "intervals"
    except Exception as exc:
        payload = intervals_client.sample_dashboard(oldest=oldest, newest=today)
        source = "sample"
        warnings.append(f"{type(exc).__name__}: {exc}")
    payload = apply_metric_defaults(payload)
    return {
        "payload": payload,
        "source": source,
        "warnings": warnings,
        "fetched_at": datetime.now(timezone.utc).isoformat(),
        "fetch_timing": "streamlit_app_session_start_or_rerun_before_json_generation",
        "fetch_window": {
            "timezone": "Asia/Tokyo",
            "today_jst": today.isoformat(),
            "oldest": oldest.isoformat(),
            "newest": newest.isoformat(),
        },
    }


def apply_metric_defaults(payload: dict[str, Any]) -> dict[str, Any]:
    metrics = dict(payload.get("metrics") or {})
    if metrics.get("ftp") is None:
        metrics["ftp"] = int_setting("ATHLETE_CRITICAL_POWER_W", 250)
    if metrics.get("max_heart_rate") is None:
        metrics["max_heart_rate"] = int_setting("ATHLETE_MAX_HEART_RATE_BPM", 178)
    payload = dict(payload)
    payload["metrics"] = metrics
    return payload


def render_startup_intervals_snapshot(snapshot: dict[str, Any]) -> None:
    if snapshot.get("source") == "sample":
        st.warning("Intervals.icuの取得に失敗したため、サンプル値を表示しています。")


def generate_context(
    lookback_days: int,
    athlete: AthleteInputs,
    uploaded_file: Any,
    manual_inputs: dict[str, Any],
    intervals_snapshot: dict[str, Any],
    include_prompt: bool,
) -> dict[str, Any]:
    builder = FitActivityContextBuilder(athlete)

    intervals_payload = intervals_snapshot.get("payload") or {}
    intervals_source = intervals_snapshot.get("source")
    warnings = list(intervals_snapshot.get("warnings") or [])

    fit_context = None
    fit_source = None
    uploaded_json_context = None
    fit_path = None
    fit_download_info = None
    if uploaded_file is None and intervals_source == "intervals":
        fit_path, fit_download_info = download_fit_on_demand(intervals_payload)
    if fit_path:
        try:
            fit_context = builder.build(fit_path)
            fit_source = "intervals_auto_download"
        except Exception as exc:
            warnings.append(f"FIT auto analysis failed: {exc}")

    if uploaded_file is not None:
        if str(uploaded_file.name).lower().endswith(".json"):
            uploaded_json_context = load_uploaded_json(uploaded_file)
            fit_context = extract_fit_context(uploaded_json_context)
            fit_source = "manual_json_upload"
        else:
            fit_context = analyze_uploaded_fit(builder, uploaded_file)
            fit_source = "manual_fit_upload"

    metrics = dict(intervals_payload.get("metrics") or {})
    if metrics.get("max_heart_rate") is None and athlete.max_heart_rate_bpm:
        metrics["max_heart_rate"] = athlete.max_heart_rate_bpm
    if metrics.get("ftp") is None and athlete.critical_power_w:
        metrics["ftp"] = athlete.critical_power_w
    if athlete.w_prime_kj:
        metrics["w_prime_capacity"] = athlete.w_prime_kj
    history_context = build_history_context(intervals_payload, metrics)

    intervals_context = {
        "source": intervals_source,
        "fetched_at": intervals_snapshot.get("fetched_at"),
        "fetch_timing": intervals_snapshot.get("fetch_timing"),
        "fetch_window": intervals_snapshot.get("fetch_window"),
        "condition_metrics_purpose": "These Intervals.icu values are fetched automatically at app load/rerun and should be used as the condition baseline for the ride review.",
        "metrics": metrics,
        "latest_ride": sanitize_latest_ride(intervals_payload.get("latest_ride")),
        "recent_activities": [sanitize_latest_ride(item) for item in (intervals_payload.get("recent_activities") or [])[:14]],
        "history": history_context,
        "ride_history_14d": history_context.get("ride_history_14d"),
        "weekly_summary_42d": history_context.get("weekly_summary_42d"),
        "fit_auto_downloaded": bool(fit_path),
        "fit_auto_download": compact_download_info(fit_download_info or intervals_payload.get("fit_download_info")),
        "fit_analysis_source": fit_source,
    }
    compact_fit_context = build_compact_fit_context(fit_context)
    same_day_rides = build_same_day_rides(intervals_payload, compact_fit_context, (manual_inputs or {}).get("day_type_key"))
    nutrition_plan = build_nutrition_plan(manual_inputs, same_day_rides, intervals_payload.get("trend"), metrics.get("weight"))
    output = {
        "schema_version": "cycling_training_review_context.v2",
        "meta": {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "app_version": APP_VERSION,
            "source": "streamlit_community_cloud",
            "base_context": "compact_fit_activity_context.v1",
            "privacy": {
                "raw_fit_records_included": False,
                "location_fields_included": False,
                "api_keys_included": False,
            },
            "openai_api_called": False,
            "warnings": warnings,
        },
        "review_prompt": f"{build_chatgpt_prompt()}\n\n{build_history_prompt_addendum()}",
        "athlete_inputs": {
            "critical_power_w": athlete.critical_power_w,
            "body_mass_kg": athlete.body_mass_kg,
            "max_heart_rate_bpm": athlete.max_heart_rate_bpm,
            "w_prime_kj": athlete.w_prime_kj,
        },
        "manual_inputs": manual_inputs,
        "intervals_icu": intervals_context,
        "same_day_rides": same_day_rides,
        "nutrition_plan": nutrition_plan,
        "weekly_review": build_weekly_review(intervals_payload, nutrition_plan),
        "same_menu_lines": insights.markdown_same_menu(
            intervals_payload.get("latest_ride"), intervals_payload.get("recent_activities") or []
        ),
        "today_wellness_comment": next(
            (row.get("comments") for row in (intervals_payload.get("trend") or []) if str(row.get("date"))[:10] == (nutrition_plan or {}).get("today_jst")),
            None,
        ),
        "llm_review_summary": build_review_summary(intervals_context, compact_fit_context, manual_inputs),
        "fit_activity_context": compact_fit_context,
        "uploaded_json_context": uploaded_json_context if uploaded_json_context and fit_context is None else None,
        "chatgpt_usage": {
            "instruction": "Copy the Markdown text generated by this app to Claude.",
            "recommended_prompt_included_in_copy_text": bool(include_prompt),
        },
    }
    return output


def build_weekly_review(intervals_payload: dict[str, Any], plan: dict[str, Any] | None) -> dict[str, Any] | None:
    today = datetime.now(ZoneInfo("Asia/Tokyo")).date()
    mode = (plan or {}).get("mode") or {}
    phase = mode.get("phase") or {}
    try:
        return weekly_review.build_review(
            intervals_payload.get("trend"),
            intervals_payload.get("recent_activities"),
            today,
            phase.get("weight_avg") or to_float((intervals_payload.get("metrics") or {}).get("weight")),
            phase,
            force=bool(secret_or_env("WEEKLY_REVIEW_ALWAYS", "")),
        )
    except Exception:
        return None


def write_daily_log(context: dict[str, Any]) -> tuple[bool, str]:
    """Save today's inputs and balance to the Intervals.icu wellness comment."""
    plan = context.get("nutrition_plan")
    manual = context.get("manual_inputs") or {}
    if not plan or not secret_or_env("INTERVALS_API_KEY", ""):
        return False, "記録なし（APIキー未設定）"
    today = datetime.now(ZoneInfo("Asia/Tokyo")).date()
    existing = context.get("today_wellness_comment")
    if not weekly_review.can_overwrite(existing):
        return False, "Intervals.icuのコメント欄に別の内容があるため、記録しませんでした"
    strava_done = weekly_review.strava_ids(existing) | set(context.get("strava_written_ids") or [])
    line = weekly_review.daily_log_line(
        plan, manual.get("day_type_key") or "デスクワーク", manual.get("tomorrow_plan"), strava_done
    )
    client = IntervalsClient(
        IntervalsConfig(
            api_key=secret_or_env("INTERVALS_API_KEY", ""),
            athlete_id=str(secret_or_env("INTERVALS_ATHLETE_ID", "0")),
            base_url=secret_or_env("INTERVALS_BASE_URL", "https://intervals.icu"),
            data_dir="data",
            download_fit=False,
            request_timeout_s=int_setting("INTERVALS_REQUEST_TIMEOUT_S", 8),
        )
    )
    try:
        client.update_wellness(today, {"comments": line})
    except Exception as exc:
        return False, f"Intervals.icuへの記録に失敗：{exc}"
    return True, line


STRAVA_REDIRECT_URI = "https://skyu-cycling-training.streamlit.app"


def strava_keys() -> tuple[str, str, str]:
    return (
        str(secret_or_env("STRAVA_CLIENT_ID", "") or ""),
        str(secret_or_env("STRAVA_CLIENT_SECRET", "") or ""),
        str(secret_or_env("STRAVA_REFRESH_TOKEN", "") or ""),
    )


def render_strava_setup() -> None:
    """One-time Strava connection: show the approve link, then the refresh token to paste into secrets."""
    client_id, client_secret, refresh_token = strava_keys()
    if not client_id or not client_secret:
        return
    code = st.query_params.get("code")
    if code and "activity:write" in str(st.query_params.get("scope", "")):
        try:
            token = strava.exchange_code(client_id, client_secret, str(code))
        except Exception as exc:
            st.error(str(exc))
            return
        st.success("Stravaと連携できました。下の1行をStreamlitのSecretsに貼って、Reboot appしてください。")
        st.code(f'STRAVA_REFRESH_TOKEN = "{token.get("refresh_token")}"', language="toml")
        st.stop()
    elif code:
        st.error("「アクティビティの書き込み」にチェックを入れて、もう一度連携してください。")
    if not refresh_token:
        st.link_button("Stravaと連携（最初の1回だけ）", strava.authorize_url(client_id, STRAVA_REDIRECT_URI), use_container_width=True)


def write_strava_note(context: dict[str, Any]) -> tuple[bool, str]:
    client_id, client_secret, refresh_token = strava_keys()
    note = (context.get("manual_inputs") or {}).get("subjective_note")
    if not (client_id and client_secret and refresh_token) or not note:
        return False, ""
    today = datetime.now(ZoneInfo("Asia/Tokyo")).date()
    done = weekly_review.strava_ids(context.get("today_wellness_comment"))
    session_key = f"strava_done_{today.isoformat()}"
    done |= set(st.session_state.get(session_key, []))
    try:
        written, ids = strava.write_note(client_id, client_secret, refresh_token, note, today, done)
    except Exception as exc:
        return False, str(exc)
    context["strava_written_ids"] = ids
    st.session_state[session_key] = sorted(done | set(ids))
    if written:
        return True, "、".join(written)
    if done or ids:
        return True, "今日の分は書き込み済みのため、スキップしました"
    return False, "今日のStravaのアクティビティが見つからなかったため、書き込みませんでした"


def save_github_report(context: dict[str, Any]) -> tuple[bool, str]:
    token = str(secret_or_env("GITHUB_TOKEN", "") or "")
    if not token:
        return False, ""
    repo = str(secret_or_env("GITHUB_REPO", "tkkawamura/Skyu-cycling-training") or "tkkawamura/Skyu-cycling-training")
    today = datetime.now(ZoneInfo("Asia/Tokyo")).date()
    text = f"# {build_paste_title(context)}\n\n{build_review_markdown(context)}\n"
    try:
        path = github_log.save_report(token, repo, today, text)
    except Exception as exc:
        return False, str(exc)
    return True, path


def confirmed_supply(manual: dict[str, Any]) -> dict[str, float] | None:
    option = manual.get("fueling_set")
    if option == FUELING_PHOTO:
        return None
    adjust = float(manual.get("carb_adjust_g") or 0)
    base = FUELING_TOTALS.get(option or "", {"kcal": 0, "p": 0, "f": 0, "c": 0})
    return {"kcal": base["kcal"] + adjust * 4, "p": base["p"], "f": base["f"], "c": base["c"] + adjust}


def build_nutrition_plan(
    manual: dict[str, Any],
    same_day: dict[str, Any] | None,
    trend: list[dict[str, Any]] | None = None,
    current_weight: Any = None,
) -> dict[str, Any]:
    today = datetime.now(ZoneInfo("Asia/Tokyo")).date()
    today_jst = today.isoformat()
    mode = decide_mode(trend, today, manual.get("tomorrow_plan"), to_float(current_weight), bool(manual.get("manual_maintain")))
    ride_kj = 0.0
    if same_day and same_day.get("date") == today_jst:
        ride_kj = to_float(same_day.get("total_work_kj")) or 0.0
    plan = compute_day_plan(
        day_type=manual.get("day_type_key") or "デスクワーク",
        ride_kj=ride_kj,
        fueling_option=None if manual.get("fueling_set") == FUELING_PHOTO else manual.get("fueling_set"),
        supply=confirmed_supply(manual),
        tomorrow_option=manual.get("tomorrow_plan"),
        maintain=mode["maintain"],
        body_mass_kg=(mode.get("phase") or {}).get("weight_avg") or to_float(current_weight),
    )
    plan["today_jst"] = today_jst
    plan["mode"] = mode
    plan["baselines"] = condition_baselines(trend, today)
    return plan


def fmt_num(value: Any) -> str:
    number = to_float(value)
    if number is None:
        return "-"
    return f"{round(number):,}"


def markdown_baselines(metrics: dict[str, Any], baselines: dict[str, Any] | None) -> list[str]:
    if not baselines:
        return []
    rows = [
        "## 直近28日平均との比較（今日を除く・ツール計算）",
        "|項目|今日|28日平均|差|平均の元データ|",
        "|---|---:|---:|---:|---:|",
    ]
    for key, label, unit in (("resting_heart_rate", "安静時心拍", "bpm"), ("hrv", "HRV", "ms"), ("sleep_score", "睡眠スコア", "")):
        info = baselines.get(key) or {}
        avg = info.get("avg")
        today_value = to_float(metrics.get(key))
        if avg is None:
            rows.append(f"|{label}|{display(today_value, unit)}|-|-|0日|")
            continue
        diff = today_value - avg if today_value is not None else None
        diff_text = "-"
        if diff is not None:
            diff_text = f"{diff:+.1f}{unit}"
            if key == "hrv" and avg:
                diff_text += f"（{diff / avg * 100:+.0f}%）"
        rows.append(f"|{label}|{display(today_value, unit)}|{avg:.1f}{unit}|{diff_text}|{info.get('days')}日|")
    rows.append("")
    return rows


def markdown_goal_mode(plan: dict[str, Any]) -> list[str]:
    mode = plan.get("mode") or {}
    phase = mode.get("phase") or {}
    t = plan["targets"]
    stages = " → ".join(f"{kg:g}kg" for kg in GOAL_STAGES_KG)
    weight = phase.get("weight_avg")
    weight_text = f"{weight:.1f}kg" if weight is not None else "不明"
    status = phase.get("status")
    if status == "cutting":
        phase_text = f"段階{phase['stage']}/{phase['total']}：{phase['target']:g}kgまで減量中（あと{weight - phase['target']:.1f}kg）"
    elif status == "stage_maintain":
        phase_text = f"段階{phase['stage']}/{phase['total']}：{phase['target']:g}kg到達、維持期間{phase['held_days']}日目（次は{phase['next_target']:g}kg）"
    elif status == "final_maintain":
        phase_text = f"最終目標{phase['final']:g}kgに到達（維持）"
    else:
        phase_text = "体重データなし（減量として計算）"
    if mode.get("maintain"):
        deficit_text = "赤字0（維持）：" + "、".join(mode.get("reasons") or [])
    elif t["deficit"] == 0 and plan.get("tomorrow_category") == "高強度":
        deficit_text = "赤字0（明日が高強度・FTPテスト・レースのため）"
    else:
        deficit_text = f"赤字{t['deficit']}kcal（減量）"
    balance_line = actual_balance_line(t)
    return [
        "### 今日の目標設定",
        f"- 体重目標：{stages}（最終は175cm・60kgと同じBMI19.6）",
        f"- 現在：7日平均{weight_text} ／ {phase_text}",
        f"- 今日の方針：{policy_badge(mode, t, plan)}{deficit_text}",
        *([balance_line] if balance_line else []),
        f"- 今日のターゲット：{fmt_num(t['kcal'])}kcal / P{t['p']}g / F{t['f']}g / C{t['c']}g（トレーニング補給込み）",
    ]


def policy_badge(mode: dict[str, Any], t: dict[str, Any], plan: dict[str, Any]) -> str:
    """🔵 cutting / 🟢 maintenance / 🟠 eating up for tomorrow."""
    used = (t.get("life_kcal") or 0) + (t.get("ride_kj") or 0)
    if t["kcal"] - used >= 10:
        return "🟠"
    if mode.get("maintain") or t["deficit"] == 0:
        return "🟢"
    return "🔵"


def actual_balance_line(t: dict[str, Any]) -> str | None:
    """Show the real balance when the carb floor pushes the target above the planned deficit."""
    used = (t.get("life_kcal") or 0) + (t.get("ride_kj") or 0)
    balance = round(t["kcal"] - used)
    planned = -int(t.get("deficit") or 0)
    if abs(balance - planned) < 10:
        return None
    if t.get("pre_hard_floor") and t["c"] == t["pre_hard_floor"]:
        reason = f"明日に向けてC {t['pre_hard_floor']}g（5.5g/kg）で食べ増し"
    elif t.get("c_floor_applied"):
        reason = f"C下限{t['c']}gで食べ増し"
    else:
        reason = "脂質・炭水化物の下限で調整"
    sign = "黒字" if balance > 0 else "赤字"
    return f"  - → 実際の収支：{sign}{balance:+,d}kcal（{reason}・計画どおり）"


def fueling_basis_line(manual: dict[str, Any]) -> str:
    option = manual.get("fueling_set")
    if option == FUELING_PHOTO:
        text = "カロミル写真の値"
    else:
        base = FUELING_TOTALS.get(option or "")
        adjust = int(manual.get("carb_adjust_g") or 0)
        label = SHORT_LABELS.get(option or "", option or "-")
        if base and adjust:
            text = f"「{label}」パターン（カロミル登録値 {base['kcal']}kcal・C{base['c']}g）から、アプリで糖質{adjust:+d}g調整済み"
        elif base:
            text = f"「{label}」パターン（カロミル登録値 {base['kcal']}kcal・C{base['c']}g）のまま（調整なし）"
        elif adjust:
            text = f"補給なし、アプリで糖質{adjust:+d}g"
        else:
            text = "補給なし"
    return f"※トレーニング補給：{text}"


MEAL_ICONS = {"朝（ライド後）": "🌅", "朝": "🌅", "昼": "☀️", "夕": "🌙"}


def markdown_nutrition_plan(plan: dict[str, Any] | None, manual: dict[str, Any]) -> list[str]:
    if not plan:
        return []
    t = plan["targets"]
    supply = plan.get("supply")
    share = plan.get("carb_share") or (0, 0, 0)
    share_text = "/".join(f"{round(x * 100)}%" for x in share)
    lines = [*markdown_goal_mode(plan), ""]
    lines += [
        "### 今日の目標とトレーニング補給",
        "|区分|P(g)|F(g)|C(g)|kcal|",
        "|---|---:|---:|---:|---:|",
        f"|🎯**今日の目標**|**{t['p']}**|**{t['f']}**|**{t['c']}**|**{fmt_num(t['kcal'])}**|",
    ]
    if supply is None:
        lines.append("|⚡補給（済）|（画像の値）|（画像の値）|（画像の値）|（画像の値）|")
    else:
        lines.append(f"|⚡補給（済）|{fmt_num(supply['p'])}|{fmt_num(supply['f'])}|{fmt_num(supply['c'])}|{fmt_num(supply['kcal'])}|")
    lines += [
        "",
        fueling_basis_line(manual),
        "※計算：生活分{life} + ライド{kj}kJ − {deficit} ／ 今日の区分={cat} ／ 明日={tom} → C配分 朝/昼/夕 {share}{floor}".format(
            life=fmt_num(t["life_kcal"]),
            kj=fmt_num(t["ride_kj"]),
            deficit=t["deficit"],
            cat=plan["today_category"],
            tom=manual.get("tomorrow_plan") or "未選択（中強度の配分）",
            share=share_text,
            floor=(
                f"（高強度前日のC下限 5.5g/kg{'＋外出50g' if t.get('life_kcal') == 1950 else ''}＝{t['pre_hard_floor']}gを適用）"
                if t.get("pre_hard_floor") and t["c"] == t["pre_hard_floor"]
                else "（Cは下限値を適用）" if t.get("c_floor_applied") else ""
            ),
        ),
        "",
    ]
    for warning in plan.get("warnings") or []:
        lines += [warning, ""]
    if supply is None:
        x_lines = [
            "X用の食事ブロック（4行。P/F/Cの順。画像から計算した朝昼夕の値で◯を埋める）：",
            "```",
            "食事◯kcal",
            "朝◯/◯/◯",
            "昼◯/◯/◯",
            "夜◯/◯/◯",
            "```",
        ]
    else:
        r = plan["remaining"]
        meals = list(plan["meals"].values())
        x_lines = [
            "X用の食事ブロック（4行。P/F/Cの順。このまま書き写す）：",
            "```",
            f"食事{fmt_num(r['kcal'])}kcal",
            *(f"{label}{m['p']}/{m['f']}/{m['c']}" for label, m in zip(("朝", "昼", "夜"), meals)),
            "```",
        ]
    lines += [
        *x_lines,
        "",
        "### 朝昼夕（カロミル入力用）",
        "|区分|P(g)|F(g)|C(g)|kcal|",
        "|---|---:|---:|---:|---:|",
    ]
    if supply is None:
        lines += [
            "|🌅朝|画像から計算|-|-|-|",
            "|☀️昼|画像から計算|-|-|-|",
            "|🌙夕|画像から計算|-|-|-|",
            "|🍽**合計**|-|-|-|-|",
        ]
    else:
        for name, meal in plan["meals"].items():
            lines.append(f"|{MEAL_ICONS.get(name, '')}{name.replace('（ライド後）', '')}|{meal['p']}|{meal['f']}|{meal['c']}|{fmt_num(meal['kcal'])}|")
        r = plan["remaining"]
        lines.append(f"|🍽**合計**|**{r['p']}**|**{r['f']}**|**{r['c']}**|**{fmt_num(r['kcal'])}**|")
    return lines


def is_ride(activity: dict[str, Any]) -> bool:
    sport = str(activity.get("type", "")).lower()
    return "ride" in sport or "cycling" in sport or "bike" in sport


def is_run(activity: dict[str, Any]) -> bool:
    return "run" in str(activity.get("type", "")).lower()


RESTING_KCAL_PER_MIN = 1.0  # roughly BMR/1440; removed from walk/other calories so daily life kcal isn't double counted
WALK_NET_KCAL_PER_KG_KM = 0.5


def is_walk(activity: dict[str, Any]) -> bool:
    sport = str(activity.get("type", "")).lower()
    return "walk" in sport or "hike" in sport


def build_same_day_rides(
    intervals_payload: dict[str, Any], fit_context: dict[str, Any] | None, day_type: str | None = None
) -> dict[str, Any] | None:
    latest = intervals_payload.get("latest_ride") or {}
    latest_date = parse_app_date(latest.get("date") or latest.get("start_time"))
    today = datetime.now(ZoneInfo("Asia/Tokyo")).date()
    all_activities = [item for item in (intervals_payload.get("recent_activities") or []) if isinstance(item, dict)]
    if any(parse_app_date(item.get("date") or item.get("start_time")) == today for item in all_activities):
        latest_date = today  # count everything done today, even if the analyzed ride is from an earlier day
    if not latest_date:
        return None
    fit_work_kj = to_float((((fit_context or {}).get("llm_summary") or {}).get("session_summary") or {}).get("total_work_kj"))
    body_mass_kg = to_float((intervals_payload.get("metrics") or {}).get("weight"))
    rides = []
    activities = [item for item in (intervals_payload.get("recent_activities") or []) if isinstance(item, dict)]
    if not any(str(item.get("id")) == str(latest.get("id")) for item in activities):
        activities.append({**latest, "type": latest.get("type") or "Ride"})
    skipped_walks = 0
    for activity in activities:
        if not isinstance(activity, dict):
            continue
        if parse_app_date(activity.get("date") or activity.get("start_time")) != latest_date:
            continue
        analyzed = str(activity.get("id")) == str(latest.get("id"))
        work_kj = to_float(activity.get("work_kj"))
        work_source = "intervals"
        if not (is_ride(activity) or is_run(activity)):
            # Walks and other sessions: net calories (minus resting burn). On 外出 days walking is already in life kcal.
            if is_walk(activity) and day_type == "外出":
                skipped_walks += 1
                continue
            calories = to_float(activity.get("calories"))
            minutes = (to_float(activity.get("moving_time")) or 0) / 60
            distance_km = (to_float(activity.get("distance")) or 0) / 1000
            if calories:
                work_kj, work_source = round(max(0.0, calories - minutes * RESTING_KCAL_PER_MIN), 1), "net_calories"
            elif is_walk(activity) and distance_km and body_mass_kg:
                work_kj, work_source = round(distance_km * body_mass_kg * WALK_NET_KCAL_PER_KG_KM, 1), "walk_estimate"
            else:
                continue
        elif is_run(activity):
            # Running power kJ is not comparable to cycling kJ: use burned kcal instead.
            calories = to_float(activity.get("calories"))
            distance_km = (to_float(activity.get("distance")) or 0) / 1000
            if calories:
                work_kj, work_source = round(calories, 1), "calories"
            elif distance_km and body_mass_kg:
                work_kj, work_source = round(distance_km * body_mass_kg, 1), "run_estimate"
            else:
                work_kj, work_source = None, "unknown"
        elif analyzed and fit_work_kj is not None:
            work_kj, work_source = fit_work_kj, "fit"
        elif work_kj is None:
            avg_w = to_float(activity.get("average_watts"))
            secs = to_float(activity.get("moving_time"))
            calories = to_float(activity.get("calories"))
            if avg_w is not None and secs is not None:
                work_kj, work_source = round(avg_w * secs / 1000, 1), "estimated_avg_power_x_time"
            elif calories is not None:
                work_kj, work_source = round(calories, 1), "calories"
            else:
                work_source = "unknown"
        rides.append(
            {
                "id": activity.get("id"),
                "start_time": activity.get("start_time"),
                "name": activity.get("name"),
                "moving_time_s": to_float(activity.get("moving_time")),
                "training_load": to_float(activity.get("training_load")),
                "average_watts": to_float(activity.get("average_watts")),
                "weighted_average_watts": to_float(activity.get("weighted_average_watts")),
                "work_kj": work_kj,
                "work_kj_source": work_source,
                "detailed_fit_analysis": analyzed,
            }
        )
    rides.sort(key=lambda item: str(item.get("start_time") or ""))
    total = sum(value for item in rides if (value := to_float(item.get("work_kj"))) is not None)
    return {
        "date": latest_date.isoformat(),
        "ride_count": len(rides),
        "total_work_kj": round(total, 1) if rides else None,
        "rides": rides,
        "skipped_walks": skipped_walks,
    }


def markdown_same_day_rides(same_day: dict[str, Any] | None) -> list[str]:
    if same_day and not same_day.get("rides") and same_day.get("skipped_walks"):
        return [f"- 外出の日なので、ウォーキング{same_day.get('skipped_walks')}本は生活分に含めて数えていません。", ""]
    if not same_day or not same_day.get("rides"):
        return []
    rows = [
        f"- 対象日: {same_day.get('date')} / 運動数: {same_day.get('ride_count')}本 / 合計仕事量: {format_int_unit(same_day.get('total_work_kj'), 'kJ') or '-'}",
        "- 詳細なFIT解析は「詳細解析=○」の1本のみ。栄養計算の運動分は合計仕事量を使う。ランは消費kcal、ウォーキングなどは消費kcalから安静分（1分1kcal）を引いた値で数える（外出の日のウォーキングは生活分に含むので数えない）。",
        *([f"- 外出の日なので、ウォーキング{same_day.get('skipped_walks')}本は生活分に含めて数えていません。"] if same_day.get("skipped_walks") else []),
        "|開始|名前|時間|TSS|平均P|加重P|仕事量|詳細解析|",
        "|---|---|---:|---:|---:|---:|---:|---|",
    ]
    for ride in same_day["rides"]:
        work = format_int_unit(ride.get("work_kj"), "kJ") or "-"
        if ride.get("work_kj_source") == "estimated_avg_power_x_time":
            work += "（推定）"
        elif ride.get("work_kj_source") == "calories":
            work = (format_int_unit(ride.get("work_kj"), "kcal") or "-") + "（消費kcal）"
        elif ride.get("work_kj_source") == "net_calories":
            work = (format_int_unit(ride.get("work_kj"), "kcal") or "-") + "（消費kcal−安静分）"
        elif ride.get("work_kj_source") == "walk_estimate":
            work = (format_int_unit(ride.get("work_kj"), "kcal") or "-") + "（距離×体重の推定）"
        elif ride.get("work_kj_source") == "run_estimate":
            work = (format_int_unit(ride.get("work_kj"), "kcal") or "-") + "（距離×体重の推定）"
        start = str(ride.get("start_time") or "-").replace("T", " ")[:16]
        rows.append(
            "|{start}|{name}|{time}|{tss}|{avgp}|{wp}|{work}|{flag}|".format(
                start=start,
                name=display(ride.get("name")),
                time=format_minutes(ride.get("moving_time_s")) or "-",
                tss=format_int(ride.get("training_load")) or "-",
                avgp=format_int_unit(ride.get("average_watts"), "W") or "-",
                wp=format_int_unit(ride.get("weighted_average_watts"), "W") or "-",
                work=work,
                flag="○" if ride.get("detailed_fit_analysis") else "-",
            )
        )
    return rows


def download_fit_on_demand(intervals_payload: dict[str, Any]) -> tuple[str | None, dict[str, Any] | None]:
    latest_ride = intervals_payload.get("latest_ride") or {}
    activity_id = latest_ride.get("id")
    if not activity_id:
        return None, {"source": "skipped", "reason": "latest_ride_id_missing"}

    client = IntervalsClient(
        IntervalsConfig(
            api_key=secret_or_env("INTERVALS_API_KEY", ""),
            athlete_id=str(secret_or_env("INTERVALS_ATHLETE_ID", "0")),
            base_url=secret_or_env("INTERVALS_BASE_URL", "https://intervals.icu"),
            data_dir="data",
            download_fit=True,
            request_timeout_s=int_setting("FIT_REQUEST_TIMEOUT_S", 6),
            max_fit_attempts=int_setting("FIT_MAX_ATTEMPTS", 24),
        )
    )
    try:
        detail = client.get_activity_detail(str(activity_id))
        merged_ride = {**latest_ride, **client._summarize_activity_detail(detail)}
        return client.download_fit(merged_ride, detail)
    except Exception as exc:
        return None, {"source": "error", "error": str(exc)}


def analyze_uploaded_fit(builder: FitActivityContextBuilder, uploaded_fit: Any) -> dict[str, Any]:
    with tempfile.NamedTemporaryFile(delete=False, suffix=".fit") as tmp:
        content = uploaded_fit.getbuffer()
        if str(uploaded_fit.name).lower().endswith(".gz"):
            content = gzip.decompress(bytes(content))
        tmp.write(content)
        path = tmp.name
    try:
        return builder.build(path)
    finally:
        Path(path).unlink(missing_ok=True)


def load_uploaded_json(uploaded_file: Any) -> dict[str, Any]:
    return json.loads(uploaded_file.getvalue().decode("utf-8"))


def extract_fit_context(uploaded_json: dict[str, Any]) -> dict[str, Any]:
    if uploaded_json.get("schema_version") == "fit_activity_context.v2":
        return uploaded_json
    nested = uploaded_json.get("fit_activity_context")
    if isinstance(nested, dict):
        return nested
    return uploaded_json


def build_compact_fit_context(fit_context: dict[str, Any] | None) -> dict[str, Any] | None:
    if not fit_context:
        return None
    llm = fit_context.get("llm_summary") or {}
    segments = fit_context.get("segments") or {}
    return {
        "schema_version": "compact_fit_activity_context.v1",
        "activity": pick_nested(
            fit_context.get("activity") or {},
            {
                "summary": None,
                "load": None,
                "data_quality": None,
                "fit_field_inventory": None,
            },
        ),
        "physiology": pick_nested(
            fit_context.get("physiology") or {},
            {
                "critical_power": None,
                "w_prime_balance": None,
            },
        ),
        "signals": pick_nested(
            fit_context.get("signals") or {},
            {
                "duration_curves": None,
                "distributions": None,
            },
        ),
        "llm_summary": {
            "session_summary": llm.get("session_summary"),
            "key_intervals": limit_list(llm.get("key_intervals"), 8),
            "key_laps": limit_list(llm.get("key_laps"), 8),
            "metric_presence": llm.get("metric_presence"),
            "data_presence_matrix": llm.get("data_presence_matrix"),
            "interval_lap_comparison": limit_list(llm.get("interval_lap_comparison"), 8),
            "available_metrics": llm.get("available_metrics"),
        },
        "segments": {
            "auto_interval_segments": compact_segments(segments.get("auto_interval_segments"), 12),
            "user_lap_segments": compact_segments(segments.get("user_lap_segments"), 20),
        },
        "coach_context": fit_context.get("coach_context"),
        "method_notes": limit_list(fit_context.get("method_notes"), 8),
    }


def compact_download_info(info: Any) -> dict[str, Any] | None:
    if not isinstance(info, dict):
        return None
    compact = {key: value for key, value in info.items() if key != "attempted"}
    attempted = info.get("attempted")
    if isinstance(attempted, list):
        compact["attempted_count"] = len(attempted)
        compact["attempted_sample"] = attempted[:6]
    return compact


def compact_segments(items: Any, limit: int) -> list[dict[str, Any]]:
    output = []
    for item in limit_list(items, limit):
        if not isinstance(item, dict):
            continue
        output.append(
            {
                "id": item.get("segment_id"),
                "role": item.get("segment_role"),
                "source": item.get("segment_source"),
                "selected": item.get("selected"),
                "start_s": item.get("start_s"),
                "end_s": item.get("end_s"),
                "duration_s": item.get("duration_s"),
                "has_pedaling_dynamics": item.get("has_pedaling_dynamics"),
                "power": item.get("power"),
                "heart_rate": item.get("heart_rate"),
                "movement": item.get("movement"),
                "w_prime": item.get("w_prime"),
                "w_prime_balance": item.get("w_prime_balance"),
                "wbal": item.get("wbal"),
                "pedaling_dynamics": item.get("pedaling_dynamics"),
                "classification": item.get("classification"),
                "metric_presence": item.get("metric_presence"),
            }
        )
    return output


def pick_nested(data: dict[str, Any], keys: dict[str, Any]) -> dict[str, Any]:
    picked = {}
    for key in keys:
        value = data.get(key)
        if value not in (None, "", [], {}):
            picked[key] = value
    return picked


def limit_list(value: Any, limit: int) -> list[Any]:
    if not isinstance(value, list):
        return []
    return value[:limit]


def build_history_context(intervals_payload: dict[str, Any], metrics: dict[str, Any]) -> dict[str, Any]:
    activities = [
        sanitize_latest_ride(item)
        for item in (intervals_payload.get("recent_activities") or [])
        if isinstance(item, dict)
    ]
    activities = [item for item in activities if item]
    trend = [item for item in (intervals_payload.get("trend") or []) if isinstance(item, dict)]
    latest_ride = intervals_payload.get("latest_ride") or {}
    anchor = (
        parse_app_date(latest_ride.get("date"))
        or parse_app_date(metrics.get("date"))
        or datetime.now(ZoneInfo("Asia/Tokyo")).date()
    )
    ftp = to_float(metrics.get("ftp"))
    detailed_start = anchor - timedelta(days=DETAILED_HISTORY_DAYS - 1)
    long_start = anchor - timedelta(days=LONG_HISTORY_DAYS - 1)

    dated_activities = []
    for activity in activities:
        activity_date = parse_app_date(activity.get("date") or activity.get("start_time"))
        if activity_date and long_start <= activity_date <= anchor:
            dated_activities.append((activity_date, activity))
    dated_activities.sort(key=lambda item: (item[0], str(item[1].get("start_time") or "")))

    ride_history_14d = [
        compact_history_ride(activity, activity_date, ftp)
        for activity_date, activity in dated_activities
        if detailed_start <= activity_date <= anchor
    ]
    weekly_summary_42d = build_weekly_summary(dated_activities, trend, anchor, ftp)
    summary = summarize_training_history(ride_history_14d, weekly_summary_42d, anchor)
    return {
        "anchor_date": anchor.isoformat(),
        "detailed_days": DETAILED_HISTORY_DAYS,
        "summary_days": LONG_HISTORY_DAYS,
        "ride_history_14d": ride_history_14d,
        "weekly_summary_42d": weekly_summary_42d,
        "summary": summary,
        "source_note": "Latest ride uses detailed FIT when available. History uses Intervals.icu activity summaries and wellness trend values.",
    }


def compact_history_ride(activity: dict[str, Any], activity_date: date, ftp: float | None) -> dict[str, Any]:
    weighted_power = first_existing(activity, "weighted_average_watts", "weighted_power", "icu_weighted_avg_watts")
    intensity_ratio = None
    weighted_value = to_float(weighted_power)
    if weighted_value is not None and ftp:
        intensity_ratio = round(weighted_value / ftp, 2)
    return {
        "date": activity_date.isoformat(),
        "name": activity.get("name"),
        "moving_time_s": to_float(first_existing(activity, "moving_time", "elapsed_time")),
        "distance_m": to_float(activity.get("distance")),
        "training_load": to_float(activity.get("training_load")),
        "average_watts": to_float(activity.get("average_watts")),
        "weighted_average_watts": weighted_value,
        "intensity_ratio": intensity_ratio,
        "average_heartrate": to_float(activity.get("average_heartrate")),
        "max_heartrate": to_float(activity.get("max_heartrate")),
        "fitness": to_float(activity.get("fitness")),
        "fatigue": to_float(activity.get("fatigue")),
        "form": to_float(activity.get("form")),
    }


def build_weekly_summary(
    dated_activities: list[tuple[date, dict[str, Any]]],
    trend: list[dict[str, Any]],
    anchor: date,
    ftp: float | None,
) -> list[dict[str, Any]]:
    long_start = anchor - timedelta(days=LONG_HISTORY_DAYS - 1)
    rows = []
    for index in range((LONG_HISTORY_DAYS + 6) // 7):
        start = long_start + timedelta(days=index * 7)
        end = min(start + timedelta(days=6), anchor)
        activities = [
            compact_history_ride(activity, activity_date, ftp)
            for activity_date, activity in dated_activities
            if start <= activity_date <= end
        ]
        trend_items = [
            item
            for item in trend
            if (trend_date := parse_app_date(item.get("date"))) is not None and start <= trend_date <= end
        ]
        total_time_s = sum(value for row in activities if (value := to_float(row.get("moving_time_s"))) is not None)
        total_distance_m = sum(value for row in activities if (value := to_float(row.get("distance_m"))) is not None)
        total_tss = sum(value for row in activities if (value := to_float(row.get("training_load"))) is not None)
        hard_count = sum(
            1
            for row in activities
            if (to_float(row.get("training_load")) or 0) >= 80
            or (to_float(row.get("intensity_ratio")) or 0) >= 0.85
        )
        rows.append(
            {
                "start_date": start.isoformat(),
                "end_date": end.isoformat(),
                "ride_count": len(activities),
                "total_time_s": round(total_time_s),
                "total_distance_m": round(total_distance_m, 1),
                "total_training_load": round(total_tss, 1),
                "avg_training_load": round(total_tss / len(activities), 1) if activities else None,
                "hard_ride_count": hard_count,
                "rest_days": max(0, (end - start).days + 1 - len({row.get("date") for row in activities})),
                "fitness_start": first_trend_value(trend_items, "fitness"),
                "fitness_end": last_trend_value(trend_items, "fitness"),
                "fatigue_start": first_trend_value(trend_items, "fatigue"),
                "fatigue_end": last_trend_value(trend_items, "fatigue"),
                "form_start": first_trend_value(trend_items, "form"),
                "form_end": last_trend_value(trend_items, "form"),
            }
        )
    return rows


def summarize_training_history(
    ride_history_14d: list[dict[str, Any]],
    weekly_summary_42d: list[dict[str, Any]],
    anchor: date,
) -> dict[str, Any]:
    last_7_start = anchor - timedelta(days=6)
    previous_7_start = anchor - timedelta(days=13)
    previous_7_end = last_7_start - timedelta(days=1)
    last_7 = [row for row in ride_history_14d if (row_date := parse_app_date(row.get("date"))) and last_7_start <= row_date <= anchor]
    previous_7 = [
        row
        for row in ride_history_14d
        if (row_date := parse_app_date(row.get("date"))) and previous_7_start <= row_date <= previous_7_end
    ]
    last_14_tss = sum(value for row in ride_history_14d if (value := to_float(row.get("training_load"))) is not None)
    last_7_tss = sum(value for row in last_7 if (value := to_float(row.get("training_load"))) is not None)
    previous_7_tss = sum(value for row in previous_7 if (value := to_float(row.get("training_load"))) is not None)
    last_14_time_s = sum(value for row in ride_history_14d if (value := to_float(row.get("moving_time_s"))) is not None)
    return {
        "anchor_date": anchor.isoformat(),
        "last_14d_ride_count": len(ride_history_14d),
        "last_14d_total_time_s": round(last_14_time_s),
        "last_14d_total_training_load": round(last_14_tss, 1),
        "last_14d_high_load_ride_count": sum(1 for row in ride_history_14d if (to_float(row.get("training_load")) or 0) >= 80),
        "last_7d_training_load": round(last_7_tss, 1),
        "previous_7d_training_load": round(previous_7_tss, 1),
        "last_7d_vs_previous_7d_training_load_delta": round(last_7_tss - previous_7_tss, 1),
        "weekly_blocks": len(weekly_summary_42d),
    }


def first_trend_value(items: list[dict[str, Any]], key: str) -> float | None:
    for item in items:
        value = to_float(item.get(key))
        if value is not None:
            return value
    return None


def last_trend_value(items: list[dict[str, Any]], key: str) -> float | None:
    for item in reversed(items):
        value = to_float(item.get(key))
        if value is not None:
            return value
    return None


def parse_app_date(value: Any) -> date | None:
    if value in (None, ""):
        return None
    text = str(value).replace("/", "-").replace("T", " ").split(" ")[0]
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def build_review_summary(
    intervals_context: dict[str, Any],
    fit_context: dict[str, Any] | None,
    manual_inputs: dict[str, Any],
) -> dict[str, Any]:
    metrics = intervals_context.get("metrics") or {}
    latest_ride = intervals_context.get("latest_ride") or {}
    fit_llm = (fit_context or {}).get("llm_summary") or {}
    return {
        "purpose": "Claude cycling ride review and nutrition context",
        "manual_inputs": manual_inputs,
        "intervals_today": {
            "date": metrics.get("date"),
            "fitness": metrics.get("fitness"),
            "fatigue": metrics.get("fatigue"),
            "form": metrics.get("form"),
            "condition_baseline": metrics.get("condition_baseline"),
            "condition_baseline_date": metrics.get("condition_baseline_date"),
            "weight": metrics.get("weight"),
            "resting_heart_rate": metrics.get("resting_heart_rate"),
            "sleep_score": metrics.get("sleep_score"),
            "hrv": metrics.get("hrv"),
            "ftp": metrics.get("ftp"),
            "max_heart_rate": metrics.get("max_heart_rate"),
            "w_prime_capacity": metrics.get("w_prime_capacity"),
            "w_prime_balance": metrics.get("w_prime_balance"),
            "w_prime_balance_drop": metrics.get("w_prime_balance_drop"),
            "training_load": metrics.get("training_load"),
        },
        "training_history": intervals_context.get("history"),
        "latest_ride": latest_ride,
        "fit_session_summary": fit_llm.get("session_summary"),
        "fit_key_intervals": fit_llm.get("key_intervals"),
        "fit_key_laps": fit_llm.get("key_laps"),
        "fit_metric_presence": fit_llm.get("metric_presence"),
        "fit_data_presence_matrix": fit_llm.get("data_presence_matrix"),
        "fit_available_metrics": fit_llm.get("available_metrics"),
    }


def render_context(context: dict[str, Any]) -> None:
    metrics = context["intervals_icu"].get("metrics") or {}
    latest = context["intervals_icu"].get("latest_ride") or {}
    paste_text = build_paste_text(context)

    render_copy_box(paste_text)
    meal_link = meal_app_link(context.get("nutrition_plan"))
    if meal_link:
        st.link_button("🍚 ごはん記録に目標を送る（自動で入らなかったとき用）", meal_link, use_container_width=True)
    log = context.get("daily_log") or {}
    if log.get("ok"):
        st.caption("Intervals.icuのコメント欄に記録しました：" + str(log.get("text")).removeprefix(weekly_review.LOG_PREFIX).strip())
    elif log:
        st.warning(str(log.get("text")))
    github_log_result = context.get("github_log") or {}
    if github_log_result.get("ok"):
        st.caption("日報をGitHubに保存しました：" + str(github_log_result.get("text")))
    elif github_log_result.get("text"):
        st.warning(str(github_log_result.get("text")))
    strava_log = context.get("strava_log") or {}
    if strava_log.get("ok"):
        text = str(strava_log.get("text"))
        st.caption(text if "スキップ" in text else "Stravaに自己分析を書き込みました：" + text)
    elif strava_log.get("text"):
        st.warning(str(strava_log.get("text")))
    review_lines = weekly_review.markdown_review(context.get("weekly_review"))
    if review_lines:
        st.markdown("\n".join(review_lines).replace("## ", "#### ", 1))

    render_metrics(metrics)

    st.subheader("最新ライド")
    st.dataframe(compact_latest_ride(latest), hide_index=True, use_container_width=True)
    render_history_preview(context["intervals_icu"])
    render_fetch_diagnostics(context["intervals_icu"])

    fit_context = context.get("fit_activity_context")
    if fit_context:
        st.subheader("FIT解析")
        st.success("詳細なFIT解析情報をClaude貼り付け用テキストに含めました。")
        st.dataframe(compact_fit_summary(fit_context), hide_index=True, use_container_width=True)
    else:
        st.warning("詳細なFIT解析情報は含まれていません。自動取得に失敗した場合は、FITファイルをアップロードしてください。")

    json_text = json.dumps(context, ensure_ascii=False, indent=2)
    st.subheader("Claudeへ送るテキスト（確認用）")
    st.caption(f"貼り付け文字数: 約{len(paste_text):,}文字")
    st.text_area("Claudeへ送るテキスト", value=paste_text, height=280, label_visibility="collapsed")
    st.download_button(
        "JSONをダウンロード",
        data=json_text,
        file_name=f"cycling_training_context_{date.today().isoformat()}.json",
        mime="application/json",
        use_container_width=True,
    )

    with st.expander("詳細JSONを確認する"):
        st.json(context, expanded=False)


def render_metrics(metrics: dict[str, Any]) -> None:
    items = [
        ("フィットネス", display(metrics.get("fitness"))),
        ("ファティーグ", display(metrics.get("fatigue"))),
        ("フォーム", display(metrics.get("form"))),
        ("体重", display(metrics.get("weight"), "kg")),
        ("安静時心拍", display(metrics.get("resting_heart_rate"), "bpm")),
        ("睡眠スコア", display(metrics.get("sleep_score"))),
        ("HRV", display(metrics.get("hrv"), "ms")),
        ("FTP", display(metrics.get("ftp"), "W")),
        ("W′設定最大", display(metrics.get("w_prime_capacity"), "kJ")),
        ("W′bal", display_wbal(metrics)),
        ("最大心拍", display(metrics.get("max_heart_rate"), "bpm")),
    ]
    html = ['<div class="metric-grid">']
    for label, value in items:
        html.append(
            '<div class="metric-item">'
            f'<div class="metric-label">{escape(str(label))}</div>'
            f'<div class="metric-value">{escape(str(value))}</div>'
            '</div>'
        )
    html.append("</div>")
    st.markdown("".join(html), unsafe_allow_html=True)
    if metrics.get("condition_baseline_date"):
        st.caption(f"コンディション基準日: {metrics.get('condition_baseline_date')} / {metrics.get('condition_baseline')}")


def render_history_preview(intervals_context: dict[str, Any]) -> None:
    history = intervals_context.get("history") or {}
    rides = history.get("ride_history_14d") or []
    weekly = history.get("weekly_summary_42d") or []
    if not rides and not weekly:
        return
    with st.expander("過去トレーニング履歴"):
        summary = history.get("summary") or {}
        if summary:
            st.write(summary)
        if rides:
            st.caption("過去14日ライド")
            st.dataframe(history_ride_rows_for_ui(rides), hide_index=True, use_container_width=True)
        if weekly:
            st.caption("過去42日週次サマリー")
            st.dataframe(history_weekly_rows_for_ui(weekly), hide_index=True, use_container_width=True)


def render_fetch_diagnostics(intervals_context: dict[str, Any]) -> None:
    rows = []
    for activity in (intervals_context.get("recent_activities") or [])[:5]:
        rows.append(
            {
                "日付": activity.get("date"),
                "開始時刻": activity.get("start_time"),
                "名前": activity.get("name"),
                "ID": activity.get("id"),
            }
        )
    with st.expander("取得診断"):
        st.write(
            {
                "app_version": APP_VERSION,
                "fetch_window": intervals_context.get("fetch_window"),
                "metrics": intervals_context.get("metrics"),
                "wellness_debug": intervals_context.get("wellness_debug"),
                "fit_auto_download": intervals_context.get("fit_auto_download"),
            }
        )
        if rows:
            st.dataframe(rows, hide_index=True, use_container_width=True)
        else:
            st.info("Intervals.icu APIからアクティビティ候補を取得できていません。")


def inject_styles() -> None:
    st.markdown(
        """
        <style>
        :root {
            --coach-bg: #14161A;
            --coach-panel: #24272E;
            --coach-text: #F2F3F5;
            --coach-muted: #A7ADB8;
            --coach-orange: #FC6719;
        }
        .stApp *:not([data-testid="stIconMaterial"]), .app-title {
            font-family: "Meiryo", "メイリオ", "Hiragino Kaku Gothic ProN", "Hiragino Sans", "Noto Sans JP", sans-serif !important;
        }
        .stApp, [data-testid="stAppViewContainer"], [data-testid="stMain"] {
            background-color: var(--coach-bg) !important;
            color: var(--coach-text) !important;
        }
        .stApp label, .stApp label p, .stApp p, .stApp li, .stApp h2, .stApp h3,
        [data-testid="stCaptionContainer"], [data-testid="stCaptionContainer"] p {
            color: var(--coach-text) !important;
        }
        [data-testid="stCaptionContainer"], [data-testid="stCaptionContainer"] p {
            color: var(--coach-muted) !important;
        }
        .stApp textarea, .stApp input, [data-baseweb="textarea"], [data-baseweb="input"],
        [data-baseweb="base-input"], [data-baseweb="select"] > div,
        [data-testid="stFileUploaderDropzone"] {
            background-color: var(--coach-panel) !important;
            color: var(--coach-text) !important;
            border-color: #3A3F48 !important;
        }
        [data-baseweb="select"] div, [data-baseweb="select"] svg {
            color: var(--coach-text) !important;
            fill: var(--coach-text) !important;
        }
        .stApp textarea::placeholder, .stApp input::placeholder {
            color: #7D8490 !important;
        }
        [data-baseweb="popover"] ul, [data-baseweb="popover"] li {
            background-color: var(--coach-panel) !important;
            color: var(--coach-text) !important;
        }
        [data-testid="stFileUploaderDropzone"] button,
        [data-testid="stBaseButton-secondary"] {
            background-color: var(--coach-bg) !important;
            color: var(--coach-text) !important;
            border: 1px solid #4A505B !important;
        }
        [data-testid="stBaseButton-segmented_control"],
        [data-testid="stBaseButton-segmented_controlActive"] {
            padding-left: 0.7rem !important;
            padding-right: 0.7rem !important;
        }
        [data-testid="stBaseButton-segmented_control"],
        [data-testid="stBaseButton-segmented_control"] p {
            background-color: var(--coach-panel) !important;
            color: var(--coach-text) !important;
            border-color: #4A505B !important;
        }
        [data-testid="stBaseButton-segmented_controlActive"],
        [data-testid="stBaseButton-segmented_controlActive"] p {
            background-color: var(--coach-orange) !important;
            color: #FFFFFF !important;
            border-color: var(--coach-orange) !important;
            font-weight: 700 !important;
        }
        [data-testid="stBaseButton-primary"], [data-testid="stBaseButton-primaryFormSubmit"],
        button[kind="primary"], button[kind="primaryFormSubmit"] {
            background-color: var(--coach-orange) !important;
            border-color: var(--coach-orange) !important;
            color: #FFFFFF !important;
            font-weight: 700 !important;
        }
        header[data-testid="stHeader"] {
            display: none;
        }
        .block-container, [data-testid="stMainBlockContainer"] {
            padding-top: 1.25rem !important;
            padding-bottom: 2rem !important;
        }
        h1.app-title {
            display: flex;
            align-items: center;
            gap: 0.6rem;
            font-size: 2.4rem !important;
            line-height: 1.15 !important;
            font-weight: 800;
            letter-spacing: 0.02em;
            padding: 0 !important;
            margin: 0 0 0.45rem !important;
        }
        h1.app-title span {
            color: #FC6719;
        }
        .app-icon {
            width: 3.2rem;
            height: 3.2rem;
            border-radius: 50%;
            border: 2px solid #FC6719;
            flex: none;
        }
        [data-testid="stFileUploaderDropzoneInstructions"] {
            display: none !important;
        }
        [data-testid="stExpander"] details, [data-testid="stExpander"] summary {
            background-color: var(--coach-panel) !important;
            color: var(--coach-text) !important;
            border-color: #3A3F48 !important;
        }
        [data-testid="stPopover"] button, [data-testid="stPopoverButton"] {
            background: transparent !important;
            border: none !important;
            padding: 0 !important;
            min-height: 0 !important;
            color: var(--coach-text) !important;
            justify-content: flex-start !important;
        }
        [data-testid="stPopover"] button p {
            font-size: 0.875rem !important;
            color: var(--coach-orange) !important;
            text-decoration: underline !important;
            text-align: left !important;
        }
        [data-testid="stPopover"] button svg {
            display: none !important;
        }
        [data-testid="stPopoverBody"] {
            background-color: var(--coach-panel) !important;
            color: var(--coach-text) !important;
        }
        [data-testid="stPopoverBody"] * {
            background-color: transparent !important;
        }
        [data-testid="stPopoverBody"] p, [data-testid="stPopoverBody"] li, [data-testid="stPopoverBody"] strong {
            color: var(--coach-text) !important;
            font-size: 0.9rem !important;
        }
        [data-testid="stForm"] [data-testid="stHorizontalBlock"] {
            flex-wrap: nowrap !important;
            gap: 0.5rem !important;
        }
        [data-testid="stForm"] [data-testid="stHorizontalBlock"] > [data-testid="stColumn"] {
            min-width: 0 !important;
        }
        [data-testid^="stBaseLinkButton"], [data-testid="stLinkButton"] a {
            background: transparent !important;
            border: 1px solid #FC6719 !important;
            color: #FC6719 !important;
        }
        [data-testid^="stBaseLinkButton"] p, [data-testid="stLinkButton"] a p {
            color: #FC6719 !important;
            font-weight: 700;
        }
        [data-testid="stButtonGroup"], [data-testid="stButtonGroup"] > div {
            width: 100% !important;
            max-width: none !important;
        }
        [data-testid="stButtonGroup"] button [data-testid="stMarkdownContainer"] {
            flex: none !important;
        }
        [data-testid="stButtonGroup"] button p {
            white-space: nowrap !important;
        }
        [data-testid="stButtonGroup"] > div {
            display: grid !important;
            grid-auto-flow: column !important;
            grid-auto-columns: 1fr !important;
        }
        [data-testid="stButtonGroup"] > div::before,
        [data-testid="stButtonGroup"] > div::after {
            display: none !important;
            content: none !important;
        }
        [data-testid="stButtonGroup"] button {
            width: 100% !important;
            min-width: 0 !important;
            white-space: nowrap !important;
        }
        [data-testid="stNumberInputContainer"] {
            display: flex !important;
            width: 100% !important;
        }
        [data-testid="stNumberInputContainer"] > div:has(> [data-testid="stNumberInputStepDown"]) {
            display: contents !important;
        }
        [data-testid="stNumberInputContainer"] > [data-baseweb="input"] {
            order: 0 !important;
            flex: 2 1 0 !important;
            min-width: 0 !important;
        }
        [data-testid="stNumberInputContainer"] input {
            text-align: center !important;
        }
        [data-testid="stNumberInputContainer"] button[data-testid="stNumberInputStepDown"],
        [data-testid="stNumberInputContainer"] button[data-testid="stNumberInputStepUp"] {
            flex: 1 1 0 !important;
            width: auto !important;
            min-width: 0 !important;
            height: auto !important;
            align-self: stretch !important;
            background-color: #3A3F48 !important;
            color: #FFFFFF !important;
            font-size: 1.2rem !important;
            border-left: 1px solid #5A616D !important;
        }
        [data-testid="stNumberInputContainer"] button[data-testid="stNumberInputStepDown"] {
            order: 1 !important;
            border-radius: 0 !important;
        }
        [data-testid="stNumberInputContainer"] button[data-testid="stNumberInputStepUp"] {
            order: 2 !important;
            border-radius: 0 0.5rem 0.5rem 0 !important;
        }
        [data-testid="InputInstructions"] {
            display: none !important;
        }
        [data-testid="stNumberInputContainer"], [data-testid="stNumberInputContainer"] button {
            background-color: var(--coach-panel) !important;
            color: var(--coach-text) !important;
        }
        [data-testid="stCheckbox"] label > div:first-child[aria-checked="true"],
        [data-testid="stCheckbox"] label input:checked + div {
            background-color: var(--coach-orange) !important;
        }
        [data-testid="stCheckbox"] label p, [data-testid="stToggle"] label p {
            color: var(--coach-text) !important;
        }
        [data-testid="stVerticalBlock"] {
            gap: 0.5rem !important;
        }
        [data-testid="stFileUploaderDropzone"] {
            padding: 0 !important;
            background-color: transparent !important;
            border: none !important;
        }
        .metric-grid {
            display: grid;
            grid-template-columns: repeat(5, minmax(0, 1fr));
            gap: 0.65rem;
            margin: 0.4rem 0 1.15rem;
        }
        .metric-item {
            min-width: 0;
        }
        .metric-label {
            color: #A7ADB8;
            font-size: 0.72rem;
            line-height: 1.2;
            margin-bottom: 0.18rem;
            white-space: nowrap;
            overflow: hidden;
            text-overflow: ellipsis;
        }
        .metric-value {
            color: #F2F3F5;
            font-size: 1.08rem;
            line-height: 1.2;
            font-weight: 650;
            white-space: nowrap;
        }
        @media (max-width: 640px) {
            .block-container, [data-testid="stMainBlockContainer"] {
                padding-left: 0.85rem !important;
                padding-right: 0.85rem !important;
                padding-top: 0.8rem !important;
            }
            h1.app-title {
                font-size: 2.1rem !important;
            }
            .metric-grid {
                grid-template-columns: repeat(3, minmax(0, 1fr));
                gap: 0.55rem 0.7rem;
            }
            .metric-label {
                font-size: 0.64rem;
            }
            .metric-value {
                font-size: 0.86rem;
            }
        }
        </style>
        """,
        unsafe_allow_html=True,
    )


def compact_latest_ride(latest: dict[str, Any]) -> list[dict[str, Any]]:
    if not latest:
        return [{"項目": "状態", "値": "最新ライド情報なし"}]
    rows = [
        ("日付", format_date(latest.get("date"))),
        ("名前", latest.get("name")),
        ("移動時間", format_minutes(latest.get("moving_time"))),
        ("距離", format_km(latest.get("distance"))),
        ("トレーニング負荷", format_tss(latest.get("training_load"))),
        ("平均パワー", format_int_unit(latest.get("average_watts"), "W")),
        ("正規化/加重パワー", format_int_unit(latest.get("weighted_average_watts"), "W")),
        ("平均心拍", format_int_unit(latest.get("average_heartrate"), "bpm")),
    ]
    return [{"項目": label, "値": value} for label, value in rows if value not in (None, "")]


def compact_fit_summary(fit_context: dict[str, Any]) -> list[dict[str, Any]]:
    summary = ((fit_context or {}).get("llm_summary") or {}).get("session_summary") or {}
    activity = (fit_context or {}).get("activity") or {}
    load = activity.get("load") or {}
    activity_summary = activity.get("summary") or {}
    if not summary:
        return [{"項目": "状態", "値": "FIT解析サマリーなし"}]
    rows = [
        ("時間", format_minutes(summary.get("duration_s"))),
        ("距離", format_km(summary.get("distance_m"))),
        ("獲得標高", format_int_unit(activity_summary.get("total_ascent_m"), "m")),
        ("仕事量", format_int_unit(summary.get("total_work_kj"), "kJ")),
        ("平均パワー", format_int_unit(summary.get("mean_power_w"), "W")),
        ("最大パワー", format_int_unit(summary.get("max_power_w"), "W")),
        ("加重パワー", format_int_unit(summary.get("weighted_power_w"), "W")),
        ("強度比", format_decimal(summary.get("intensity_ratio"), 2)),
        ("負荷スコア", format_int(summary.get("session_load_score"))),
        ("20分パワー", format_int_unit(load.get("best_20min_power_w"), "W")),
        ("20分W/kg", format_decimal(load.get("best_20min_power_to_mass_wkg"), 2)),
        ("平均心拍", format_int_unit(summary.get("mean_heart_rate_bpm"), "bpm")),
        ("最大心拍", format_int_unit(activity_summary.get("max_heart_rate_bpm"), "bpm")),
        ("平均ケイデンス", format_int_unit(summary.get("mean_cadence_rpm"), "rpm")),
    ]
    return [{"項目": label, "値": value} for label, value in rows if value not in (None, "")]


def history_ride_rows_for_ui(rides: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rows = []
    for ride in rides:
        rows.append(
            {
                "date": format_date(ride.get("date")),
                "name": display(ride.get("name")),
                "time": format_minutes(ride.get("moving_time_s")) or "-",
                "distance": format_km(ride.get("distance_m")) or "-",
                "TSS": format_int(ride.get("training_load")) or "-",
                "IF": format_decimal(ride.get("intensity_ratio"), 2) or "-",
                "avg_power": format_int_unit(ride.get("average_watts"), "W") or "-",
                "weighted_power": format_int_unit(ride.get("weighted_average_watts"), "W") or "-",
                "avg_hr": format_int_unit(ride.get("average_heartrate"), "bpm") or "-",
            }
        )
    return rows


def history_weekly_rows_for_ui(weekly: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rows = []
    for item in weekly:
        rows.append(
            {
                "period": f"{format_date(item.get('start_date'))}-{format_date(item.get('end_date'))}",
                "rides": display(item.get("ride_count")),
                "time": format_minutes(item.get("total_time_s")) or "-",
                "distance": format_km(item.get("total_distance_m")) or "-",
                "TSS": format_int(item.get("total_training_load")) or "-",
                "hard_rides": display(item.get("hard_ride_count")),
                "rest_days": display(item.get("rest_days")),
                "Fitness": format_trend_pair(item.get("fitness_start"), item.get("fitness_end")),
                "Fatigue": format_trend_pair(item.get("fatigue_start"), item.get("fatigue_end")),
                "Form": format_trend_pair(item.get("form_start"), item.get("form_end")),
            }
        )
    return rows


def markdown_history_summary(history: dict[str, Any]) -> list[str]:
    summary = history.get("summary") or {}
    if not summary:
        return []
    return [
        "|項目|値|",
        "|---|---:|",
        f"|基準日|{display(summary.get('anchor_date'))}|",
        f"|14日ライド数|{display(summary.get('last_14d_ride_count'))}|",
        f"|14日合計時間|{format_minutes(summary.get('last_14d_total_time_s')) or '-'}|",
        f"|14日合計TSS|{format_int(summary.get('last_14d_total_training_load')) or '-'}|",
        f"|14日高負荷ライド数|{display(summary.get('last_14d_high_load_ride_count'))}|",
        f"|直近7日TSS|{format_int(summary.get('last_7d_training_load')) or '-'}|",
        f"|前7日TSS|{format_int(summary.get('previous_7d_training_load')) or '-'}|",
        f"|直近7日TSS差分|{format_int(summary.get('last_7d_vs_previous_7d_training_load_delta')) or '-'}|",
    ]


def markdown_history_ride_table(rides: list[dict[str, Any]]) -> list[str]:
    rows = ["|日付|名前|時間|距離|TSS|IF|平均P|加重P|平均HR|Fitness|Fatigue|Form|", "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|"]
    if not rides:
        rows.append("|-|-|-|-|-|-|-|-|-|-|-|-|")
        return rows
    for ride in rides:
        rows.append(
            "|{date}|{name}|{time}|{distance}|{tss}|{ir}|{avgp}|{wp}|{hr}|{fitness}|{fatigue}|{form}|".format(
                date=format_date(ride.get("date")) or "-",
                name=display(ride.get("name")),
                time=format_minutes(ride.get("moving_time_s")) or "-",
                distance=format_km(ride.get("distance_m")) or "-",
                tss=format_int(ride.get("training_load")) or "-",
                ir=format_decimal(ride.get("intensity_ratio"), 2) or "-",
                avgp=format_int_unit(ride.get("average_watts"), "W") or "-",
                wp=format_int_unit(ride.get("weighted_average_watts"), "W") or "-",
                hr=format_int_unit(ride.get("average_heartrate"), "bpm") or "-",
                fitness=format_decimal(ride.get("fitness"), 1) or "-",
                fatigue=format_decimal(ride.get("fatigue"), 1) or "-",
                form=format_decimal(ride.get("form"), 1) or "-",
            )
        )
    return rows


def markdown_weekly_history_table(weekly: list[dict[str, Any]]) -> list[str]:
    rows = ["|期間|ライド|時間|距離|TSS|平均TSS|高負荷|休養日|Fitness|Fatigue|Form|", "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|"]
    if not weekly:
        rows.append("|-|-|-|-|-|-|-|-|-|-|-|")
        return rows
    for item in weekly:
        rows.append(
            "|{period}|{rides}|{time}|{distance}|{tss}|{avg_tss}|{hard}|{rest}|{fitness}|{fatigue}|{form}|".format(
                period=f"{format_date(item.get('start_date'))}-{format_date(item.get('end_date'))}",
                rides=display(item.get("ride_count")),
                time=format_minutes(item.get("total_time_s")) or "-",
                distance=format_km(item.get("total_distance_m")) or "-",
                tss=format_int(item.get("total_training_load")) or "-",
                avg_tss=format_int(item.get("avg_training_load")) or "-",
                hard=display(item.get("hard_ride_count")),
                rest=display(item.get("rest_days")),
                fitness=format_trend_pair(item.get("fitness_start"), item.get("fitness_end")),
                fatigue=format_trend_pair(item.get("fatigue_start"), item.get("fatigue_end")),
                form=format_trend_pair(item.get("form_start"), item.get("form_end")),
            )
        )
    return rows


def format_trend_pair(start: Any, end: Any) -> str:
    start_text = format_decimal(start, 1)
    end_text = format_decimal(end, 1)
    if start_text and end_text:
        return f"{start_text}->{end_text}"
    return start_text or end_text or "-"


def format_date(value: Any) -> str | None:
    if not value:
        return None
    text = str(value).split("T")[0]
    try:
        return datetime.fromisoformat(text).strftime("%Y/%m/%d")
    except ValueError:
        return text.replace("-", "/")


def format_minutes(value: Any) -> str | None:
    number_value = to_float(value)
    if number_value is None:
        return None
    return f"{round(number_value / 60):.0f}分"


def format_duration_label(seconds: int | float) -> str:
    if seconds < 60:
        return f"{int(seconds)}s"
    if seconds < 3600:
        return f"{int(round(seconds / 60))}分"
    return f"{seconds / 3600:.1f}h"


def format_time_range(start_s: Any, end_s: Any) -> str:
    start = to_float(start_s)
    end = to_float(end_s)
    if start is None or end is None:
        return "-"
    return f"{format_duration_label(start)}-{format_duration_label(end)}"


def format_km(value: Any) -> str | None:
    number_value = to_float(value)
    if number_value is None:
        return None
    return f"{number_value / 1000:.1f}km"


def format_tss(value: Any) -> str | None:
    number_value = to_float(value)
    if number_value is None:
        return None
    return f"{round(number_value):.0f} TSS"


def format_int_unit(value: Any, unit: str) -> str | None:
    number_value = to_float(value)
    if number_value is None:
        return None
    return f"{round(number_value):.0f}{unit}"


def format_int(value: Any) -> str | None:
    number_value = to_float(value)
    if number_value is None:
        return None
    return f"{round(number_value):.0f}"


def format_decimal(value: Any, digits: int) -> str | None:
    number_value = to_float(value)
    if number_value is None:
        return None
    return f"{number_value:.{digits}f}"


def to_float(value: Any) -> float | None:
    if value in (None, ""):
        return None
    if isinstance(value, (dict, list, tuple, set)):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        match = re.search(r"-?\d+(?:\.\d+)?", str(value))
        return float(match.group(0)) if match else None


def to_kmh_value(value: Any) -> float | None:
    number_value = to_float(value)
    if number_value is None:
        return None
    if number_value < 20:
        return number_value * 3.6
    return number_value


def summarize_histogram(rows: Any, unit: str, limit: int = 12) -> str | None:
    if not isinstance(rows, list) or not rows:
        return None
    total = sum(to_float(row.get("seconds")) or 0 for row in rows if isinstance(row, dict))
    parts = []
    for row in rows[:limit]:
        if not isinstance(row, dict):
            continue
        seconds = to_float(row.get("seconds"))
        if seconds is None:
            continue
        pct = seconds / total * 100 if total else None
        label = f"{format_int(row.get('from'))}-{format_int(row.get('to'))}{unit}"
        value = f"{round(seconds / 60):.0f}分"
        if pct is not None:
            value += f"/{pct:.0f}%"
        parts.append(f"{label}: {value}")
    if len(rows) > limit:
        parts.append(f"他{len(rows) - limit}区間")
    return ", ".join(parts) if parts else None


MEAL_APP_URL = "https://claude.ai/artifact/WwiL47ijjv9zxcPHvLht4H"
MEAL_APP_SLUG = "f27ca781-8b0b-45f6-b180-9670128c3f7a"


def meal_app_link(plan: dict[str, Any] | None) -> str | None:
    """Link to the S級ごはん記録 page carrying today's targets in its #hash (letters, digits and hyphens only)."""
    if not plan or not plan.get("targets") or not plan.get("meals"):
        return None
    day = str(plan.get("today_jst") or datetime.now(ZoneInfo("Asia/Tokyo")).date().isoformat()).replace("-", "")

    def pack(m: dict[str, Any]) -> list[str]:
        return [str(round(float(m["kcal"]))), *(str(round(float(m[k]) * 10)) for k in ("p", "f", "c"))]

    meals = list(plan["meals"].values())[:3]
    total = {k: sum(float(m[k]) for m in meals) for k in ("kcal", "p", "f", "c")}
    parts = ["sk", day, *pack(total)]
    for meal in list(plan["meals"].values())[:3]:
        parts += pack(meal)
    return f"{MEAL_APP_URL}#{'-'.join(parts)}"


def markdown_meal_app_write(plan: dict[str, Any] | None) -> list[str]:
    """Data for Claude to write today's targets into the S級ごはん記録 app (artifact db)."""
    if not plan or not plan.get("targets") or not plan.get("meals"):
        return []
    t = plan["targets"]
    names = {"朝（ライド後）": "朝", "昼": "昼", "夕": "夕"}
    meals = {names.get(n, n): {k: m[k] for k in ("kcal", "p", "f", "c")} for n, m in plan["meals"].items()}
    # The meal app's target is the three meals only (training fueling is excluded, as in カロミル).
    data = {
        "target": {k: round(sum(m[k] for m in meals.values()), 1 if k != "kcal" else None) for k in ("kcal", "p", "f", "c")},
        "mealTargets": meals,
    }
    payload = {"slug": MEAL_APP_SLUG, "path": f"days/{plan.get('today_jst')}", "data": data}
    return [
        "## ごはん記録への書き込み用（ツールが使えるときだけ）",
        "```json",
        json.dumps(payload, ensure_ascii=False),
        "```",
        "",
    ]


def render_copy_box(text: str) -> None:
    escaped_text = escape(text)
    components.html(
        f"""
        <style>html, body {{ margin: 0; padding: 0; background: transparent; }}</style>
        <div style="font-family: sans-serif;">
          <div style="display:flex;gap:8px;">
            <button id="copyButton" style="flex:1;padding:12px 8px;border:0;border-radius:6px;background:#FC6719;color:white;font-weight:700;font-size:16px;">
              ワンタップでコピー
            </button>
            <a href="{CLAUDE_OPEN_URL}" target="_blank" rel="noopener" style="flex:1;display:flex;align-items:center;justify-content:center;box-sizing:border-box;padding:12px 8px;border:1px solid #FC6719;border-radius:6px;color:#FC6719;font-weight:700;font-size:16px;text-decoration:none;">
              Claudeを開く
            </a>
          </div>
          <div id="copyStatus" style="margin:8px 0 0;color:#5BD08A;font-size:14px;min-height:18px;"></div>
          <div style="margin:4px 0 0;color:#A7ADB8;font-size:13px;">カロミルのスクリーンショットがあれば、Claudeに貼るときに一緒に添付してください。</div>
          <textarea id="copyText" readonly aria-hidden="true" style="position:absolute;left:-9999px;top:0;width:1px;height:1px;opacity:0;">{escaped_text}</textarea>
        </div>
        <script>
        try {{
          if (window.frameElement) {{
            window.frameElement.scrollIntoView({{ block: "center", behavior: "smooth" }});
          }}
        }} catch (err) {{}}
        const button = document.getElementById("copyButton");
        const status = document.getElementById("copyStatus");
        const textArea = document.getElementById("copyText");
        button.addEventListener("click", async () => {{
          try {{
            await navigator.clipboard.writeText(textArea.value);
          }} catch (err) {{
            textArea.focus();
            textArea.select();
            document.execCommand("copy");
          }}
          status.textContent = "コピーしました。Claudeを開いて貼り付けてください。";
        }});
        </script>
        """,
        height=140,
    )


def build_paste_title(context: dict[str, Any]) -> str:
    today = datetime.now(ZoneInfo("Asia/Tokyo")).date()
    weekday = "月火水木金土日"[today.weekday()]
    plan = context.get("nutrition_plan") or {}
    category = plan.get("today_category") or ""
    return f"🐣S級コーチ日報 {today.month}/{today.day}({weekday}) {category}".rstrip()


def build_paste_text(context: dict[str, Any]) -> str:
    prompt = context.get("chatgpt_usage", {}).get("recommended_prompt") or build_chatgpt_prompt()
    title = build_paste_title(context)
    header = (
        f"# {title}\n"
        f"（このチャットのタイトルは「{title}」にしてください。回答の1行目にも同じ見出しを書いてください）"
    )
    return f"{header}\n\n{prompt}\n\n{build_history_prompt_addendum()}\n\n{build_review_markdown(context)}"


def build_history_prompt_addendum() -> str:
    return (
        "追加の読み取りルール:\n"
        "- 直近ライドは単体ではなく、過去14日ライド履歴と過去42日週次サマリーを前提に、直近負荷・回復・Fitness/Fatigue/Form推移を踏まえて評価してください。\n"
        "- 過去14日はライド別の実績、過去42日は週次の負荷推移として扱ってください。\n"
        "- 今日の詳細評価では、最新ライドのFIT解析を最優先し、履歴情報はコンディションと文脈の補助として使ってください。"
    )


def build_review_markdown(context: dict[str, Any]) -> str:
    intervals = context.get("intervals_icu") or {}
    metrics = intervals.get("metrics") or {}
    ride = intervals.get("latest_ride") or {}
    manual = context.get("manual_inputs") or {}
    athlete_inputs = context.get("athlete_inputs") or {}
    fit = context.get("fit_activity_context") or {}
    fit_llm = (fit.get("llm_summary") or {}) if isinstance(fit, dict) else {}
    session = fit_llm.get("session_summary") or {}

    lines = [
        "# 評価対象データ",
        "",
        "## 主観入力",
        "### 自己分析",
        display(manual.get("subjective_note")),
        "",
        "## 補給と翌日予定",
        f"- トレーニング前・中の補給: {display(manual.get('fueling_set'))}",
        f"  - **補給の確定値（栄養計算にはこの値を使う）: {display(manual.get('fueling_set_totals_adjusted') or manual.get('fueling_set_totals'))}**",
        f"  - 内訳: カロミル登録値 {display(manual.get('fueling_set_totals'))} に、糖質調整 {manual.get('carb_adjust_g') or 0:+d}g（1g=4kcalで換算）を反映済み",
        f"  - 内容: {display(manual.get('fueling_set_detail'))}",
        (
            "  - カロミル写真を添付：補給のkcal・PFCは添付画像を参照（このテキストには数値なし）"
            if manual.get("fueling_set") == FUELING_PHOTO
            else "  - カロミルのスクリーンショットが添付されている場合は、そちらを優先（上記パターンは画像がない日の簡易版）"
        ),
        f"- 明日のトレーニング: {display(manual.get('tomorrow_plan'))}",
        f"- 今日の活動: {display(manual.get('day_type'))}",
        "",
        "## 今日の栄養（ツール計算済み・数値も形式もこのまま転記）",
        *weekly_review.markdown_review(context.get("weekly_review")),
        *markdown_nutrition_plan(context.get("nutrition_plan"), manual),
        *markdown_meal_app_write(context.get("nutrition_plan")),
        "",
        "## 目標進捗",
        *markdown_goal_progress(metrics, athlete_inputs),
        *insights.markdown_fuji(
            to_float(metrics.get("ftp")) or to_float(athlete_inputs.get("critical_power_w")),
            to_float(metrics.get("weight")) or to_float(athlete_inputs.get("body_mass_kg")),
            FUJI_TARGET_MINUTES,
            TARGET_BODY_MASS_KG,
        ),
        "",
        *context.get("same_menu_lines", []),
        *([""] if context.get("same_menu_lines") else []),
        "## Intervals.icu コンディション",
        "|項目|値|",
        "|---|---:|",
        f"|フィットネス|{display(metrics.get('fitness'))}|",
        f"|ファティーグ|{display(metrics.get('fatigue'))}|",
        f"|フォーム|{display(metrics.get('form'))}|",
        f"|体重|{display(metrics.get('weight'), 'kg')}|",
        f"|安静時心拍|{display(metrics.get('resting_heart_rate'), 'bpm')}|",
        f"|睡眠スコア|{display(metrics.get('sleep_score'))}|",
        f"|HRV|{display(metrics.get('hrv'), 'ms')}|",
        f"|FTP|{display(metrics.get('ftp'), 'W')}|",
        f"|W′設定最大|{display(athlete_inputs.get('w_prime_kj'), 'kJ')}|",
        f"|W′bal|{display_wbal(metrics)}|",
        f"|最大心拍|{display(metrics.get('max_heart_rate'), 'bpm')}|",
        f"|基準|{display(metrics.get('condition_baseline'))} / {display(metrics.get('condition_baseline_date'))}|",
        *(
            [
                "",
                f"**今日はアクティビティなし（レスト日）**。上のフィットネス・ファティーグ・フォームは今日（{display(metrics.get('condition_baseline_date'))}）の朝のIntervals.icuの値です。",
                f"以下の「最新ライド」「FIT解析」は前回（{display(metrics.get('latest_activity_date'))}）のライドで、今日のセッションではありません。",
            ]
            if metrics.get("rest_day")
            else []
        ),
        "",
        *markdown_baselines(metrics, (context.get("nutrition_plan") or {}).get("baselines")),
        "## コンディション解釈基準",
        "- 安静時心拍: 39 bpm前後はシーズンベスト級、40〜43 bpmは良好な状態として扱う。直近28日平均より5bpm以上高い日は疲労のサイン。",
        "- HRV: 本人の直近28日平均を基準に評価する。平均より15%以上低い日は疲労のサイン（ツールはこの基準で「赤字0（維持）」を自動判定している）。絶対値45ms未満も低下として扱う。",
        "",
        "## 最新ライド",
        "|項目|値|",
        "|---|---:|",
    ]
    for row in compact_latest_ride(ride):
        lines.append(f"|{row['項目']}|{row['値']}|")

    same_day_lines = markdown_same_day_rides(context.get("same_day_rides"))
    if same_day_lines:
        lines.extend(["", "## 同日のライド"])
        lines.extend(same_day_lines)

    lines.extend(
        [
            "",
            "## FIT セッション要約",
            "|項目|値|",
            "|---|---:|",
        ]
    )
    for row in compact_fit_summary(fit):
        lines.append(f"|{row['項目']}|{row['値']}|")

    physiology_lines = markdown_physiology(fit)
    if physiology_lines:
        lines.extend(["", "## CP / W′"])
        lines.extend(physiology_lines)

    curve_lines = markdown_duration_curves(fit)
    if curve_lines:
        lines.extend(["", "## Duration Curve 代表点"])
        lines.extend(curve_lines)

    distribution_lines = markdown_distributions(fit)
    if distribution_lines:
        lines.extend(["", "## 分布"])
        lines.extend(distribution_lines)

    fit_segments = (fit.get("segments") or {}) if isinstance(fit, dict) else {}
    lines.extend(["", "## 主要区間"])
    lines.extend(markdown_interval_table(fit_segments.get("auto_interval_segments") or fit_llm.get("key_intervals")))

    lap_lines = markdown_lap_table(fit_segments.get("user_lap_segments") or fit_llm.get("key_laps"))
    if lap_lines:
        lines.extend(["", "## User Lap"])
        lines.extend(lap_lines)

    pedaling_lines = markdown_pedaling_dynamics(fit_segments)
    if pedaling_lines:
        lines.extend(["", "## サイクリングダイナミクス"])
        lines.extend(pedaling_lines)

    cycling_dynamics_diagnostics = markdown_cycling_dynamics_diagnostics(fit)
    if cycling_dynamics_diagnostics:
        lines.extend(["", "## サイクリングダイナミクス診断"])
        lines.extend(cycling_dynamics_diagnostics)

    comparison = fit_llm.get("interval_lap_comparison") or []
    if comparison:
        lines.extend(["", "## 区間とLapの対応"])
        lines.extend(markdown_interval_lap_comparison(comparison))

    coach_lines = markdown_coach_context(fit.get("coach_context") if isinstance(fit, dict) else None)
    if coach_lines:
        lines.extend(["", "## Coach Context"])
        lines.extend(coach_lines)

    available = fit_llm.get("available_metrics") or []
    if available:
        lines.extend(["", "## 利用可能な指標", ", ".join(format_available_metrics(available)[:40])])

    presence = fit_llm.get("metric_presence")
    if presence:
        lines.extend(["", "## 指標の有無", "```json", json.dumps(presence, ensure_ascii=False, separators=(",", ":")), "```"])

    if session:
        lines.extend(["", "## FIT session_summary JSON", "```json", json.dumps(session, ensure_ascii=False, separators=(",", ":")), "```"])

    history = intervals.get("history") or {}
    history_summary = markdown_history_summary(history)
    if history_summary:
        lines.extend(["", "## Training History Summary"])
        lines.extend(history_summary)
    ride_history = history.get("ride_history_14d") or []
    if ride_history:
        lines.extend(["", "## Past 14 Days Ride History"])
        lines.extend(markdown_history_ride_table(ride_history))
    weekly_history = history.get("weekly_summary_42d") or []
    if weekly_history:
        lines.extend(["", "## Past 42 Days Weekly Summary"])
        lines.extend(markdown_weekly_history_table(weekly_history))
    if history.get("source_note"):
        lines.extend(["", f"- History source note: {history.get('source_note')}"])

    return "\n".join(lines)


def markdown_goal_progress(metrics: dict[str, Any], athlete_inputs: dict[str, Any]) -> list[str]:
    ftp = to_float(metrics.get("ftp")) or to_float(athlete_inputs.get("critical_power_w"))
    weight = to_float(metrics.get("weight")) or to_float(athlete_inputs.get("body_mass_kg"))
    target_wkg = TARGET_FTP_W / TARGET_BODY_MASS_KG
    current_wkg = ftp / weight if ftp and weight else None
    rows = [
        f"- 目標: {GOAL_LABEL}（FTP {TARGET_FTP_W}W・体重{TARGET_BODY_MASS_KG:.1f}kg = {target_wkg:.2f}W/kg、段階目標 {" → ".join(f"{kg:g}kg" for kg in GOAL_STAGES_KG)}）",
        "|項目|現在|目標|差|",
        "|---|---:|---:|---:|",
        "|FTP|{cur}|{tgt}W|{diff}|".format(
            cur=format_int_unit(ftp, "W") or "-",
            tgt=TARGET_FTP_W,
            diff=f"{ftp - TARGET_FTP_W:+.0f}W" if ftp else "-",
        ),
        "|体重|{cur}|{tgt:.1f}kg|{diff}|".format(
            cur=format_unit(format_decimal(weight, 1), "kg") or "-",
            tgt=TARGET_BODY_MASS_KG,
            diff=f"{weight - TARGET_BODY_MASS_KG:+.1f}kg" if weight else "-",
        ),
        "|W/kg|{cur}|{tgt:.2f}|{diff}|".format(
            cur=format_decimal(current_wkg, 2) or "-",
            tgt=target_wkg,
            diff=f"{current_wkg - target_wkg:+.2f}" if current_wkg else "-",
        ),
    ]
    return rows


def markdown_physiology(fit: dict[str, Any] | None) -> list[str]:
    physiology = ((fit or {}).get("physiology") or {}) if isinstance(fit, dict) else {}
    critical = physiology.get("critical_power") or {}
    wbal = (physiology.get("w_prime_balance") or {}).get("summary") or {}
    rows = [
        "|項目|値|",
        "|---|---:|",
        f"|CP|{display(critical.get('critical_power_w'), 'W')}|",
        f"|W′設定最大|{display(critical.get('w_prime_kj'), 'kJ')}|",
        f"|CP超過時間|{display(critical.get('time_above_cp_s'), '秒')}|",
        f"|CP超過仕事量|{display(critical.get('work_above_cp_kj'), 'kJ')}|",
        f"|Severe bout数|{display(critical.get('severe_domain_bout_count'))}|",
        f"|W′balモデル|{display((physiology.get('w_prime_balance') or {}).get('method_label'))}|",
        f"|最低W′bal|{display(wbal.get('min_balance_kj'), 'kJ')} / {display(wbal.get('min_balance_pct'), '%')}|",
        f"|終了時W′bal|{display(wbal.get('end_balance_kj'), 'kJ')} / {display(wbal.get('end_balance_pct'), '%')}|",
        f"|W′消費|{display(wbal.get('total_depletion_kj'), 'kJ')}|",
        f"|W′回復|{display(wbal.get('total_recovery_kj'), 'kJ')}|",
        f"|W′20%以下時間|{display(wbal.get('time_below_20pct_s'), '秒')}|",
    ]
    useful = [row for row in rows[2:] if not row.endswith("|-|") and "|- / -|" not in row]
    return rows[:2] + useful if useful else []


def markdown_duration_curves(fit: dict[str, Any] | None) -> list[str]:
    curves = (((fit or {}).get("signals") or {}).get("duration_curves") or {}) if isinstance(fit, dict) else {}
    if not curves:
        return []
    metric_labels = {
        "power": ("パワー", "W"),
        "heart_rate": ("心拍", "bpm"),
        "cadence": ("ケイデンス", "rpm"),
        "velocity": ("速度", "km/h"),
    }
    durations = [1, 5, 10, 30, 60, 300, 1200, 3600]
    rows = ["|時間|パワー|心拍|ケイデンス|速度|", "|---:|---:|---:|---:|---:|"]
    point_maps = {}
    for key in metric_labels:
        points = (curves.get(key) or {}).get("representative_points") or []
        point_maps[key] = {int(point.get("duration_s")): point.get("best_average") for point in points if point.get("duration_s") is not None}
    for duration in durations:
        if not any(duration in point_maps[key] for key in metric_labels):
            continue
        rows.append(
            "|{duration}|{power}|{hr}|{cadence}|{velocity}|".format(
                duration=format_duration_label(duration),
                power=format_int_unit(point_maps["power"].get(duration), "W") or "-",
                hr=format_int_unit(point_maps["heart_rate"].get(duration), "bpm") or "-",
                cadence=format_int_unit(point_maps["cadence"].get(duration), "rpm") or "-",
                velocity=format_unit(format_decimal(to_kmh_value(point_maps["velocity"].get(duration)), 1), "km/h") or "-",
            )
        )
    return rows if len(rows) > 2 else []


def markdown_distributions(fit: dict[str, Any] | None) -> list[str]:
    distributions = (((fit or {}).get("signals") or {}).get("distributions") or {}) if isinstance(fit, dict) else {}
    if not distributions:
        return []
    lines = []
    power = summarize_histogram(distributions.get("power_w"), "W")
    heart_rate = summarize_histogram(distributions.get("heart_rate_bpm"), "bpm")
    cadence = summarize_histogram(distributions.get("cadence_rpm"), "rpm")
    speed = summarize_histogram(distributions.get("speed_kmh"), "km/h")
    if power:
        lines.extend(["### パワー分布", power])
    if heart_rate:
        lines.extend(["### 心拍分布", heart_rate])
    if cadence:
        lines.extend(["### ケイデンス分布", cadence])
    if speed:
        lines.extend(["### 速度分布", speed])
    return lines


def markdown_lap_table(laps: Any) -> list[str]:
    if not isinstance(laps, list) or not laps:
        return []
    rows = [
        "|ID|区間|時間|平均/加重P|CP比|仕事量|HR|ケイデンス/速度|EF/デカップリング|W'（底/終了）|PD|",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|",
    ]
    for item in laps[:20]:
        if not isinstance(item, dict):
            continue
        power = item.get("power") or {}
        hr = item.get("heart_rate") or {}
        move = item.get("movement") or {}
        rows.append(format_segment_row(item, power, hr, move, include_role=False, include_wbal=True))
    return rows if len(rows) > 2 else []


def markdown_interval_lap_comparison(comparison: Any) -> list[str]:
    if not isinstance(comparison, list) or not comparison:
        return []
    rows = ["|区間|Lap|重複|区間平均P|Lap平均P|差|", "|---|---|---:|---:|---:|---:|"]
    for item in comparison[:8]:
        if not isinstance(item, dict):
            continue
        rows.append(
            "|{interval}|{lap}|{overlap}|{ip}|{lp}|{delta}|".format(
                interval=display(item.get("interval_id")),
                lap=display(item.get("lap_id")),
                overlap=format_minutes(item.get("overlap_s")) or display(item.get("overlap_s")),
                ip=format_int_unit(item.get("interval_mean_power_w"), "W") or "-",
                lp=format_int_unit(item.get("lap_mean_power_w"), "W") or "-",
                delta=format_int_unit(item.get("mean_power_delta_w"), "W") or "-",
            )
        )
    return rows


def markdown_pedaling_dynamics(fit_segments: dict[str, Any]) -> list[str]:
    if not isinstance(fit_segments, dict):
        return []
    segments = []
    for item in (fit_segments.get("auto_interval_segments") or [])[:6]:
        if isinstance(item, dict):
            segments.append(item)
    for item in (fit_segments.get("user_lap_segments") or [])[:4]:
        if isinstance(item, dict):
            segments.append(item)
    rows = [
        "|ID|平均Power Phase|左右Power Phase|平均Peak PP|左右Peak PP|PCO|左右バランス|Torque Effectiveness|Pedal Smoothness|",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for item in segments:
        dynamics = item.get("pedaling_dynamics") or {}
        if not isinstance(dynamics, dict) or not has_pedaling_detail(dynamics):
            continue
        rows.append(
            "|{id}|{pp_avg}|{pp_lr}|{peak_avg}|{peak_lr}|{pco}|{balance}|{te}|{ps}|".format(
                id=display(item.get("segment_id") or item.get("id")),
                pp_avg=format_phase_average(dynamics.get("power_phase")),
                pp_lr=format_phase_lr(dynamics.get("power_phase")),
                peak_avg=format_phase_average(dynamics.get("peak_power_phase")),
                peak_lr=format_phase_lr(dynamics.get("peak_power_phase")),
                pco=format_platform_center_offset(dynamics.get("platform_center_offset")),
                balance=format_left_right_balance(dynamics.get("left_right_balance")),
                te=format_left_right_percent(dynamics.get("torque_effectiveness")),
                ps=format_left_right_percent(dynamics.get("pedal_smoothness")),
            )
        )
    return rows if len(rows) > 2 else []


def markdown_cycling_dynamics_diagnostics(fit: dict[str, Any] | None) -> list[str]:
    if not isinstance(fit, dict):
        return []
    inventory = ((fit.get("activity") or {}).get("fit_field_inventory") or {})
    groups = inventory.get("groups") or {}
    if not isinstance(groups, dict):
        return []
    labels = {
        "power_phase": "Power Phase",
        "peak_power_phase": "Peak Power Phase",
        "platform_center_offset": "Platform Center Offset",
        "left_right_balance": "左右パワーバランス",
        "torque_effectiveness": "Torque Effectiveness",
        "pedal_smoothness": "Pedal Smoothness",
    }
    rows = ["|項目|FIT内の状態|検出したrecordフィールド|", "|---|---|---|"]
    for key, label in labels.items():
        item = groups.get(key) or {}
        fields = item.get("record_fields") or []
        rows.append(f"|{label}|{display(item.get('status'))}|{', '.join(fields[:8]) if fields else '-'}|")
    matched = inventory.get("matched_record_fields") or []
    if matched:
        rows.extend(["", f"- 検出したサイクリングダイナミクス系フィールド: {', '.join(matched[:20])}"])
    else:
        rows.extend(["", "- サイクリングダイナミクス系フィールドはFIT record内で検出できませんでした。"])
    rows.append("- missing の項目は、このFITに未収録、またはIntervals.icu生成FITで削られている可能性があります。")
    rows.append("- 推定クランクトルクはPower/Cadenceから計算した参考値で、Garmin Cycling Dynamicsそのものではありません。")
    return rows


def has_pedaling_detail(dynamics: dict[str, Any]) -> bool:
    text = " ".join(
        [
            format_phase_average(dynamics.get("power_phase")),
            format_phase_lr(dynamics.get("power_phase")),
            format_phase_average(dynamics.get("peak_power_phase")),
            format_phase_lr(dynamics.get("peak_power_phase")),
            format_platform_center_offset(dynamics.get("platform_center_offset")),
            format_left_right_balance(dynamics.get("left_right_balance")),
            format_left_right_percent(dynamics.get("torque_effectiveness")),
            format_left_right_percent(dynamics.get("pedal_smoothness")),
        ]
    )
    return text.replace("-", "").strip() != ""


def format_phase_average(value: Any) -> str:
    if not isinstance(value, dict):
        return "-"
    return format_phase(
        value.get("average_start_mean_deg"),
        value.get("average_end_mean_deg"),
        value.get("average_width_mean_deg"),
    )


def format_phase_lr(value: Any) -> str:
    if not isinstance(value, dict):
        return "-"
    left = format_phase(value.get("left_start_mean_deg"), value.get("left_end_mean_deg"), value.get("left_width_mean_deg"))
    right = format_phase(value.get("right_start_mean_deg"), value.get("right_end_mean_deg"), value.get("right_width_mean_deg"))
    parts = []
    if left != "-":
        parts.append(f"L {left}")
    if right != "-":
        parts.append(f"R {right}")
    return " / ".join(parts) if parts else "-"


def format_phase(start: Any, end: Any, width: Any) -> str:
    start_text = format_decimal(start, 0)
    end_text = format_decimal(end, 0)
    width_text = format_decimal(width, 0)
    if not start_text and not end_text and not width_text:
        return "-"
    range_text = f"{start_text or '?'}-{end_text or '?'}deg"
    return f"{range_text} ({width_text}deg)" if width_text else range_text


def format_platform_center_offset(value: Any) -> str:
    if not isinstance(value, dict):
        return "-"
    left = format_decimal(value.get("left_mean_mm"), 1)
    right = format_decimal(value.get("right_mean_mm"), 1)
    parts = []
    if left:
        parts.append(f"L {left}mm")
    if right:
        parts.append(f"R {right}mm")
    return " / ".join(parts) if parts else "-"


def format_left_right_balance(value: Any) -> str:
    if not isinstance(value, dict):
        return "-"
    left = format_decimal(value.get("mean_left_pct"), 1)
    if not left:
        return "-"
    right_value = 100 - float(left)
    return f"{left}% / {right_value:.1f}%"


def format_left_right_percent(value: Any) -> str:
    if not isinstance(value, dict):
        return "-"
    left = format_decimal(value.get("left_mean_pct"), 1)
    right = format_decimal(value.get("right_mean_pct"), 1)
    parts = []
    if left:
        parts.append(f"L {left}%")
    if right:
        parts.append(f"R {right}%")
    return " / ".join(parts) if parts else "-"


def markdown_coach_context(coach_context: Any) -> list[str]:
    if not isinstance(coach_context, dict) or not coach_context:
        return []
    labels = {
        "session_type_guess": "セッション推定",
        "main_stimulus": "主刺激",
        "fatigue_signal": "疲労シグナル",
        "selected_work_duration_s": "選択work合計",
        "scope_note": "スコープ",
    }
    rows = []
    for key, label in labels.items():
        value = coach_context.get(key)
        if value in (None, "", [], {}):
            continue
        if key.endswith("_s"):
            value = format_minutes(value) or value
        rows.append(f"- {label}: {value}")
    return rows


def markdown_interval_table(intervals: Any) -> list[str]:
    rows = [
        "|ID|役割|区間|時間|平均/加重P|CP比|仕事量|HR|ケイデンス/速度|EF/デカップリング|W'|分類|PD|",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|---|",
    ]
    if not isinstance(intervals, list) or not intervals:
        rows.append("|-|主要区間なし|-|-|-|-|-|-|-|-|-|-|-|")
        return rows
    for item in intervals[:10]:
        if not isinstance(item, dict):
            continue
        power = item.get("power") or {}
        hr = item.get("heart_rate") or {}
        move = item.get("movement") or {}
        rows.append(format_segment_row(item, power, hr, move, include_role=True, include_wbal=True))
    return rows


def format_segment_row(
    item: dict[str, Any],
    power: dict[str, Any],
    heart_rate: dict[str, Any],
    movement: dict[str, Any],
    include_role: bool,
    include_wbal: bool,
) -> str:
    row = {
        "id": display(item.get("segment_id") or item.get("id")),
        "role": display(item.get("segment_role") or item.get("role")),
        "range": format_time_range(item.get("start_s"), item.get("end_s")),
        "dur": format_minutes(item.get("duration_s")) or display(item.get("duration_s")),
        "power": "/".join(
            value
            for value in [
                format_int_unit(first_existing(power, "mean_w", "mean_power_w", "avg_w") or first_existing(item, "mean_power_w", "avg_power_w"), "W"),
                format_int_unit(first_existing(power, "weighted_w", "weighted_power_w", "normalized_w") or first_existing(item, "weighted_power_w", "normalized_power_w"), "W"),
            ]
            if value
        )
        or "-",
        "cp": format_decimal(first_existing(power, "cp_ratio") or first_existing(item, "cp_ratio"), 2) or "-",
        "work": format_int_unit(first_existing(power, "work_kj"), "kJ") or "-",
        "hr": "/".join(
            value
            for value in [
                format_int_unit(first_existing(heart_rate, "mean_bpm", "mean_heart_rate_bpm", "avg_bpm") or first_existing(item, "mean_heart_rate_bpm", "avg_heart_rate_bpm"), "bpm"),
                format_int_unit(first_existing(heart_rate, "max_bpm", "max_heart_rate_bpm") or first_existing(item, "max_heart_rate_bpm"), "bpm"),
            ]
            if value
        )
        or "-",
        "move": "/".join(
            value
            for value in [
                format_int_unit(first_existing(movement, "mean_cadence_rpm", "cadence_rpm") or first_existing(item, "mean_cadence_rpm"), "rpm"),
                format_unit(format_decimal(first_existing(movement, "mean_speed_kmh") or first_existing(item, "mean_speed_kmh"), 1), "km/h"),
            ]
            if value
        )
        or "-",
        "decoupling": format_efficiency_decoupling(item, heart_rate),
        "wbal": display_interval_wbal(item),
        "class": "/".join(
            value
            for value in [
                display(first_existing(item.get("classification") or {}, "effort_type") or item.get("effort_type")),
                display(first_existing(item.get("classification") or {}, "execution_pattern") or item.get("execution_pattern")),
            ]
            if value != "-"
        )
        or "-",
        "pd": "あり" if item.get("has_pedaling_dynamics") else "なし",
    }
    if include_role:
        return "|{id}|{role}|{range}|{dur}|{power}|{cp}|{work}|{hr}|{move}|{decoupling}|{wbal}|{class}|{pd}|".format(**row)
    if include_wbal:
        return "|{id}|{range}|{dur}|{power}|{cp}|{work}|{hr}|{move}|{decoupling}|{wbal}|{pd}|".format(**row)
    return "|{id}|{range}|{dur}|{power}|{cp}|{work}|{hr}|{move}|{decoupling}|{pd}|".format(**row)


def format_available_metrics(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(item) for item in value]
    if isinstance(value, dict):
        output = []
        for key, item in value.items():
            if isinstance(item, list):
                output.extend(f"{key}.{child}" for child in item)
            elif isinstance(item, dict):
                output.extend(f"{key}.{child}" for child, present in item.items() if present)
            elif item:
                output.append(str(key))
        return output
    return [str(value)]


def first_existing(data: Any, *keys: str) -> Any:
    if not isinstance(data, dict):
        return None
    for key in keys:
        value = data.get(key)
        if value not in (None, "", [], {}):
            return value
    return None


def format_unit(value: Any, unit: str) -> str | None:
    if value in (None, ""):
        return None
    return f"{value}{unit}"


def display_wbal(metrics: dict[str, Any]) -> str:
    parts = []
    balance = format_int_unit(metrics.get("w_prime_balance"), "kJ")
    drop = format_int_unit(metrics.get("w_prime_balance_drop"), "kJ")
    if balance:
        parts.append(balance)
    if drop:
        parts.append(f"drop {drop}")
    return " / ".join(parts) if parts else "-"


def display_interval_wbal(item: dict[str, Any]) -> str:
    w_prime = item.get("w_prime") or {}
    if not isinstance(w_prime, dict):
        w_prime = {}
    min_kj, end_kj = w_prime.get("min_kj"), w_prime.get("end_kj")
    if min_kj is not None and end_kj is not None:
        return f"{min_kj:.1f}kJ({w_prime.get('min_pct', 0):.0f}%) / {end_kj:.1f}kJ({w_prime.get('end_pct', 0):.0f}%)"
    values = [
        format_int_unit(first_existing(w_prime, "min_kj", "minimum_kj", "min_balance_kj"), "kJ"),
        format_int_unit(first_existing(w_prime, "end_kj", "ending_kj", "end_balance_kj"), "kJ"),
        format_int_unit(first_existing(item, "w_prime_balance", "wbal", "wbal_kj"), "kJ"),
    ]
    values = [value for value in values if value]
    return "/".join(values) if values else "-"


def format_efficiency_decoupling(item: dict[str, Any], heart_rate: dict[str, Any]) -> str:
    ef = format_decimal(
        first_existing(heart_rate, "efficiency_factor_w_per_bpm", "efficiency_factor", "ef")
        or first_existing(item, "efficiency_factor_w_per_bpm", "efficiency_factor", "ef"),
        2,
    )
    decoupling = format_percent(
        first_existing(heart_rate, "decoupling_pct", "decoupling_percent", "decoupling")
        or first_existing(item, "decoupling_pct", "decoupling_percent", "decoupling"),
        1,
    )
    parts = []
    if ef:
        parts.append(f"EF {ef}")
    if decoupling:
        parts.append(f"Dec {decoupling}")
    return " / ".join(parts) if parts else "-"


def format_percent(value: Any, digits: int) -> str | None:
    number_value = to_float(value)
    if number_value is None:
        return None
    return f"{number_value:.{digits}f}%"


def build_chatgpt_prompt() -> str:
    return (
        "あなたは持久系パフォーマンスコーチです。\n"
        "以下のMarkdownデータを根拠に、アスリート本人向けの日本語レビューと、今日の残りの食事のPFC目安を作成してください。\n"
        "Intervals.icuのフィットネス、ファティーグ、フォームは、アクティビティ値または当日ライド後値とTSSから差し戻したライド直前推定値です。\n"
        "自己分析は本人の主観情報です。データと照らし合わせ、感覚とデータが一致している点・ズレている点を指摘してください。\n\n"
        "読み取りルール:\n"
        "- 「今日はアクティビティなし（レスト日）」と書かれている日は、今日の回復状態の評価を中心にしてください。コンディション値（フィットネス・ファティーグ・フォーム）は今日の朝の値を使い、前回のライドの時点の値と混同しないでください。前回のライドの詳細評価は繰り返さず、必要なら1〜2行の振り返りにとどめてください。\n"
        "- 「明日のトレーニング」が「低強度もしくはレスト」の日は、今日の疲労やコンディションから、明日は低強度（90分以内）で乗るかレストにするかを提案してください。\n"
        "- 当日にライドがなく、ランのアクティビティを評価対象にしている場合（最新ライドの種目がRunなど）は、ランとして評価してください。CP・W′・ケイデンス基準などサイクリング前提の指標は使わず、時間・距離・ペース・心拍・負荷を中心にしてください。\n"
        "- データ内にない事実は推測で補わないでください。\n"
        "- 安静時心拍は39 bpm前後をシーズンベスト級、40〜43 bpmを良好な状態として解釈してください。\n"
        "- HRVと安静時心拍の28日平均は「直近28日平均との比較」の表にあります。この表を使って比較してください。\n"
        "- HRVは本人の直近28日平均を基準に解釈してください。平均より15%以上低い日は疲労のサインです（ツールの維持判定と同じ基準）。「今日の方針」が維持になっている日は、その理由と矛盾する評価をしないでください。\n"
        "- 「📊 週次レビュー」がある日（月曜）は、フィードバックの最後に2〜3行でコメントしてください（体重の推移と収支の予測が合っているか、提案が妥当か）。提案を採用するかは本人が決めるので、赤字の値を自分で変えて計算しないでください。X要約には入れないでください。\n"
        "- 「ごはん記録への書き込み用」がある日は、回答を書き終えたあとで、claude-artifactsのツールでその値をアプリ「S級ごはん記録」に書き込んでください：db_getで同じslug・pathを読み、db_writeのop「merge」でdataを書く（文書があればifVersionに読んだversionを入れる）。entriesには触れない。ツールが使えない・失敗したときは何もせず、回答の最後に「ごはん記録に目標を入れられませんでした」と1行だけ書く。\n"
        "- 「実際の収支」が黒字の日は、炭水化物の下限による計画どおりの食べ増しです。食べ過ぎとは評価しないでください。\n"
        "- 体重、安静時心拍、睡眠スコア、HRV、フィットネス、ファティーグ、フォーム、W′balを評価の前提に利用してください。\n"
        "- サイクリングダイナミクスは、Power Phase、Peak Power Phase、Platform Center Offset、左右バランス、Torque Effectiveness、Pedal Smoothnessの値がある場合だけ評価してください。\n"
        "- サイクリングダイナミクス診断でmissingの項目は、推測せず「FITに未収録または未検出」と扱ってください。\n"
        "- W′の評価は、CP / W′セクションの最低W′bal、終了W′bal、W′消費、20%以下時間と、各区間・各LapのW′（底/終了）を使ってください。W′balはIntervals.icuと同じ回復が速いモデル（Skiba 2015 differential）で計算しています。\n"
        "- W′は設定最大値、最低W′bal、W′ドロップ、残量を比較し、高強度でどこまで掘れたか、どれだけ余ったかを評価してください。\n"
        "- 利用可能な指標と指標の有無を先に確認し、使える値だけで評価してください。\n"
        "- missing / removed / not_applicable / null / sample_count=0 の指標は使わないでください。\n"
        "- W′関連値はモデル推定として扱い、実測値のように断定しないでください。\n"
        "- CPは入力基準値であり、条件やポジションにより実効値が異なる可能性があります。\n"
        "- 医療・診断ではなく、トレーニング上の示唆に限定してください。\n"
        "- 表と短い箇条書きを使い、要点を短く伝えてください。\n"
        "- 読むのは朝の出勤前のiPhoneです。列の多い表は横に詰まって読みにくいので、指定がない限り表は4列以内にしてください。\n"
        "- デカップリング（Pa:HR）は、プラス＝後半に心拍が上がった（悪化）、マイナス＝後半のほうが効率が良い、として評価してください。\n"
        "- 指標別評価は表にせず、1指標1行の箇条書きで「🟢 **指標名** 値 — 評価（20文字以内）」の形にしてください。🟢＝良い、🟡＝普通・要注意、🔴＝悪い。🟢→🟡→🔴の順に並べ、同じ色はまとめてください。\n\n"
        "栄養ルール:\n"
        "- 「今日の栄養」はツールが計算済みです。「今日の目標設定」の4行、2つの表、※の行を、数値・列・行を一切変えずに転記してください。再計算しないでください。\n"
        "- 表の後に「食べ方の例（量は目安）」を、朝・昼・夕1行ずつ、各食の数値に合う内容で書いてください。間食は作らないでください。\n"
        "- 最後に、明日のトレーニングに向けた炭水化物の考え方を1〜2行で書いてください。\n"
        "- カロミルのスクリーンショットが添付された日で、画像の値と表の補給値が違えば、その違いを指摘するだけにしてください。\n"
        "- 補給が「カロミル写真」の日だけは例外です。「⚡補給（済）」の行を画像のkcal・P・F・Cで埋め、残り＝今日の目標−補給（整数に丸め、0未満は0）を、次のルールで朝昼夕に分けてください：Pは朝・昼が残り÷3を5g単位、夕は残り／Fは朝が残り×25%を5g単位、昼が(残り−朝)÷2を5g単位、夕は残り／Cは※計算の行のC配分で朝・昼を5g単位、夕は残り／各食kcal＝P×4+F×9+C×4を10kcal単位、夕kcalは残りkcal−朝−昼。画像がない場合は推定せず、画像を求めてください。\n\n"
        "出力順（朝の出勤前にiPhoneで流し読みする前提。上ほど大事）:\n"
        "1. 結論（2〜3行）\n"
        "2. 今日の栄養（「今日の栄養（ツール計算済み）」の表をそのまま転記し、食べ方の例と明日に向けた炭水化物の考え方を添える）\n"
        "3. 次回提案\n"
        "4. 指標別評価（🟢🟡🔴の箇条書き）\n"
        "5. 良かった点・改善点（各2〜3個の箇条書き）\n"
        "6. セッション構造と主要区間：最初にセッションの流れを1〜2行（例：アップ10分 → SST 55分 → ダウン5分）。続けて主要区間を表にせず、区間ごとに「**A1** 10〜65分（55分）」の見出し行と「232W / NP 235W（CP比0.90）｜HR 152｜EF 1.53｜Dec +6.5%｜W′残 60%」の1〜2行で書く。グラフや図は描かない（文章と短い表だけで答える）。\n"
        "7. 前回の同じメニューとの比較（「前回の同じメニューとの比較」の表がある日だけ。EF・デカップリング・心拍の変化から、有酸素の伸びを1〜2行で）\n"
        "8. 目標進捗（目標進捗の表と「富士ヒル予想タイム」をもとに、目標までの距離と今日のセッションの位置づけを2〜3行で。予想タイムはツールの値をそのまま使い、再計算しない）\n"
        "9. 判断できないこと・追加で必要な情報（1つにまとめ、特になければこの項目ごと省略）\n"
        "10. X投稿用まとめ（回答の最後に置く。コピーしやすいようコードブロックで囲む。構成は必ずこの順番：「1行目：🐣S級フィードバック🐣」「空行」「食事ブロック4行」「空行」「本文」。食事ブロックは「今日の栄養」の「X用の食事ブロック」を改行も含めてそのまま書き写す。改行も含めて全体で135文字以内（Xの140文字上限に対して余裕を持たせるため）。本文は今日のセッションの評価と次回への一言を、本人の自己分析に応える形で短く書く。最後に（◯文字）と文字数をコードブロックの外に書く）\n\n"
    )


def sanitize_latest_ride(ride: dict[str, Any] | None) -> dict[str, Any] | None:
    if not ride:
        return None
    return {key: value for key, value in ride.items() if key not in {"fit_path", "file", "filename"}}


def secret_or_env(name: str, default: Any = None) -> Any:
    try:
        if name in st.secrets:
            return st.secrets[name]
    except FileNotFoundError:
        pass
    return os.getenv(name, default)


def int_setting(name: str, default: int) -> int:
    try:
        return int(secret_or_env(name, default))
    except (TypeError, ValueError):
        return default


def float_setting(name: str, default: float) -> float:
    try:
        return float(secret_or_env(name, default))
    except (TypeError, ValueError):
        return default


def bool_setting(name: str, default: bool) -> bool:
    value = secret_or_env(name, default)
    if isinstance(value, bool):
        return value
    return str(value).lower() in {"1", "true", "yes", "on"}


def display(value: Any, suffix: str = "") -> str:
    if value is None or value == "":
        return "-"
    return f"{value} {suffix}".strip()


def run_app() -> None:
    try:
        main()
    except Exception as exc:
        try:
            st.set_page_config(page_title="S級コーチ", layout="wide")
        except Exception:
            pass
        st.error("アプリ起動時にエラーが発生しました。")
        st.write({"error_type": type(exc).__name__, "message": str(exc)})
        st.info("この画面が出ている場合は、表示された error_type と message を共有してください。")


if __name__ == "__main__":
    run_app()
