from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field
from typing import List, Dict
from datetime import date, timedelta
import calendar
from ortools.sat.python import cp_model

app = FastAPI(
    title="しふと帳 - 最適化バックエンド API",
    description="実カレンダー・日本の祝日連携＆スマホ最適化版",
    version="5.0.0"
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


def nth_weekday_of_month(year: int, month: int, weekday: int, nth: int) -> date:
    """指定年月の第nth指定曜日(0=月..6=日)の日付を返す"""
    first = date(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    day = 1 + offset + (nth - 1) * 7
    return date(year, month, day)


def vernal_equinox_day(year: int) -> int:
    """春分の日（1980〜2099近似式）"""
    return int(20.8431 + 0.242194 * (year - 1980)) - int((year - 1980) / 4)


def autumn_equinox_day(year: int) -> int:
    """秋分の日（1980〜2099近似式）"""
    return int(23.2488 + 0.242194 * (year - 1980)) - int((year - 1980) / 4)


def get_japanese_holidays(year: int) -> Dict[str, str]:
    """指定年の日本の祝日（振替休日含む）を 'YYYY-MM-DD': 祝日名 で返す"""
    holidays: Dict[str, str] = {}

    # 固定祝日
    fixed = {
        (1, 1): "元日",
        (2, 11): "建国記念の日",
        (2, 23): "天皇誕生日",
        (4, 29): "昭和の日",
        (5, 3): "憲法記念日",
        (5, 4): "みどりの日",
        (5, 5): "こどもの日",
        (8, 11): "山の日",
        (11, 3): "文化の日",
        (11, 23): "勤労感謝の日",
    }
    for (m, d), name in fixed.items():
        holidays[date(year, m, d).isoformat()] = name

    # ハッピーマンデー（月曜=0）
    holidays[nth_weekday_of_month(year, 1, 0, 2).isoformat()] = "成人の日"
    holidays[nth_weekday_of_month(year, 7, 0, 3).isoformat()] = "海の日"
    holidays[nth_weekday_of_month(year, 9, 0, 3).isoformat()] = "敬老の日"
    holidays[nth_weekday_of_month(year, 10, 0, 2).isoformat()] = "スポーツの日"

    # 春分・秋分
    holidays[date(year, 3, vernal_equinox_day(year)).isoformat()] = "春分の日"
    holidays[date(year, 9, autumn_equinox_day(year)).isoformat()] = "秋分の日"

    # 振替休日（日曜が祝日の場合、直後の祝日でない平日を振替休日にする）
    cur = date(year, 1, 1)
    end = date(year, 12, 31)
    while cur <= end:
        iso = cur.isoformat()
        if iso in holidays and cur.weekday() == 6:
            sub = cur + timedelta(days=1)
            while sub.isoformat() in holidays:
                sub += timedelta(days=1)
            if sub.year == year:
                holidays[sub.isoformat()] = "振替休日"
        cur += timedelta(days=1)

    return holidays


@app.get("/api/calendar-meta", summary="指定年月のカレンダーと祝日情報を取得")
def get_calendar_meta(year: int = 2026, month: int = 12):
    if month < 1 or month > 12 or year < 1970 or year > 2100:
        raise HTTPException(status_code=400, detail="年または月の指定が不正です。")

    _, days_in_month = calendar.monthrange(year, month)
    first_date = date(year, month, 1)
    # JS/表示用: 0=日, 1=月, ..., 6=土
    start_weekday_sun0 = (first_date.weekday() + 1) % 7

    year_holidays = get_japanese_holidays(year)
    month_holidays: Dict[str, str] = {}
    for d in range(1, days_in_month + 1):
        iso = date(year, month, d).isoformat()
        if iso in year_holidays:
            month_holidays[iso] = year_holidays[iso]

    return {
        "year": year,
        "month": month,
        "days_in_month": days_in_month,
        "start_weekday": start_weekday_sun0,
        "holidays": month_holidays
    }


class JobInfo(BaseModel):
    job_id: str
    name: str
    hourly_wage: int = Field(..., ge=500)
    hours_per_shift: int = Field(5, ge=1, le=16)
    max_days_per_week: int = Field(3, ge=0, le=7)
    priority: int = Field(3, ge=1, le=5)


class OptimizationRequest(BaseModel):
    target_amount: int = Field(..., ge=0)
    year: int = Field(2026, ge=1970, le=2100)
    month: int = Field(12, ge=1, le=12)
    days_in_month: int = Field(31, ge=28, le=31)
    start_weekday: int = Field(2, ge=0, le=6)  # 0=日, 1=月, ..., 6=土
    treat_holidays_as_off: bool = Field(False)
    weekday_hours: Dict[str, int] = Field(default_factory=dict)
    weekday_timeslots: Dict[str, str] = Field(default_factory=dict)
    day_custom_hours: Dict[str, int] = Field(default_factory=dict)
    day_custom_timeslots: Dict[str, str] = Field(default_factory=dict)
    jobs: List[JobInfo]
    unavailable_days: List[int] = []
    max_shifts_per_week_total: int = Field(5, ge=0, le=7)


def save_results_to_supabase(user_id: str, result_data: dict):
    print(f"[Supabase DB] 保存完了: 予想総額={result_data.get('total_earned')}円, 日数={result_data.get('total_shifts')}日")
    return True


def resolve_day_allowed_hours(day_idx: int, req: OptimizationRequest, holiday_isos: set) -> int:
    if day_idx in set(req.unavailable_days):
        return 0

    if req.treat_holidays_as_off:
        try:
            iso = date(req.year, req.month, day_idx + 1).isoformat()
            if iso in holiday_isos:
                return 0
        except ValueError:
            pass

    day_key = str(day_idx)
    if day_key in req.day_custom_hours:
        return max(0, min(16, int(req.day_custom_hours[day_key])))

    weekday_idx = (req.start_weekday + day_idx) % 7
    wd_key = str(weekday_idx)
    if wd_key in req.weekday_hours:
        return max(0, min(16, int(req.weekday_hours[wd_key])))

    return 5


def resolve_day_timeslot(day_idx: int, req: OptimizationRequest) -> str:
    day_key = str(day_idx)
    if day_key in req.day_custom_timeslots and req.day_custom_timeslots[day_key]:
        return req.day_custom_timeslots[day_key]

    weekday_idx = (req.start_weekday + day_idx) % 7
    wd_key = str(weekday_idx)
    if wd_key in req.weekday_timeslots and req.weekday_timeslots[wd_key]:
        return req.weekday_timeslots[wd_key]

    return "any"


@app.post("/api/optimize", summary="シフト最適化計算")
def optimize_shifts(req: OptimizationRequest):
    try:
        if not req.jobs:
            raise HTTPException(status_code=400, detail="バイト先を1つ以上登録してください。")

        _, actual_days = calendar.monthrange(req.year, req.month)
        num_days = actual_days
        first_date = date(req.year, req.month, 1)
        start_wd = (first_date.weekday() + 1) % 7
        holiday_isos = set(get_japanese_holidays(req.year).keys())

        model = cp_model.CpModel()
        num_jobs = len(req.jobs)

        shift = {}
        day_hours_map: Dict[int, int] = {}
        day_slot_map: Dict[int, str] = {}
        for d in range(num_days):
            day_hours_map[d] = resolve_day_allowed_hours(d, req, holiday_isos)
            day_slot_map[d] = resolve_day_timeslot(d, req)
            for j in range(num_jobs):
                shift[d, j] = model.NewBoolVar(f"shift_d{d}_j{j}")

        for d in range(num_days):
            if day_hours_map[d] <= 0:
                for j in range(num_jobs):
                    model.Add(shift[d, j] == 0)

        for d in range(num_days):
            model.Add(sum(shift[d, j] for j in range(num_jobs)) <= 1)

        num_weeks = (num_days + 6) // 7
        for w in range(num_weeks):
            start_day = w * 7
            end_day = min(start_day + 7, num_days)

            week_all = [shift[d, j] for d in range(start_day, end_day) for j in range(num_jobs)]
            model.Add(sum(week_all) <= req.max_shifts_per_week_total)

            for j_idx, job in enumerate(req.jobs):
                week_job = [shift[d, j_idx] for d in range(start_day, end_day)]
                model.Add(sum(week_job) <= job.max_days_per_week)

        shift_incomes = {}
        shift_hours_val = {}
        for d in range(num_days):
            allowed_h = day_hours_map[d]
            for j_idx, job in enumerate(req.jobs):
                actual_h = min(allowed_h, job.hours_per_shift) if allowed_h > 0 else 0
                shift_hours_val[d, j_idx] = actual_h
                shift_incomes[d, j_idx] = actual_h * job.hourly_wage

        total_earned = sum(
            shift[d, j_idx] * shift_incomes[d, j_idx]
            for d in range(num_days)
            for j_idx in range(num_jobs)
        )
        model.Add(total_earned >= req.target_amount)

        objective_terms = []
        for d in range(num_days):
            for j_idx, job in enumerate(req.jobs):
                score = job.priority * 2000 + shift_incomes[d, j_idx] - 1500
                objective_terms.append(shift[d, j_idx] * score)
        model.Maximize(sum(objective_terms))

        solver = cp_model.CpSolver()
        solver.parameters.max_time_in_seconds = 5.0
        status = solver.Solve(model)

        if status in (cp_model.OPTIMAL, cp_model.FEASIBLE):
            schedule_result = []
            actual_earned = 0
            total_shifts = 0
            total_hours = 0
            job_summary = {
                job.job_id: {"name": job.name, "shifts": 0, "hours": 0, "earned": 0}
                for job in req.jobs
            }

            for d in range(num_days):
                for j_idx, job in enumerate(req.jobs):
                    if solver.Value(shift[d, j_idx]) == 1:
                        h = shift_hours_val[d, j_idx]
                        earned_amount = shift_incomes[d, j_idx]
                        actual_earned += earned_amount
                        total_shifts += 1
                        total_hours += h
                        job_summary[job.job_id]["shifts"] += 1
                        job_summary[job.job_id]["hours"] += h
                        job_summary[job.job_id]["earned"] += earned_amount
                        weekday_idx = (start_wd + d) % 7
                        schedule_result.append({
                            "day": d + 1,
                            "weekday": weekday_idx,
                            "timeslot": day_slot_map[d],
                            "job_id": job.job_id,
                            "job_name": job.name,
                            "hours": h,
                            "earned": earned_amount
                        })

            achievement_rate = int((actual_earned / req.target_amount) * 100) if req.target_amount > 0 else 100
            shortfall = max(0, req.target_amount - actual_earned)

            result_payload = {
                "status": "success",
                "total_earned": actual_earned,
                "target_amount": req.target_amount,
                "achievement_rate": achievement_rate,
                "shortfall": shortfall,
                "total_shifts": total_shifts,
                "total_hours": total_hours,
                "job_summary": list(job_summary.values()),
                "schedule": schedule_result
            }

            save_results_to_supabase("user_demo_001", result_payload)
            return result_payload

        raise HTTPException(
            status_code=422,
            detail="指定された条件ではシフトを組めませんでした。目標金額を下げるか、曜日・日別の勤務時間を増やしてください。"
        )

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"最適化エラー: {str(e)}")


@app.get("/", response_class=HTMLResponse)
def read_root():
    return """
<!DOCTYPE html>
<html lang="ja">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no, viewport-fit=cover">
    <meta name="theme-color" content="#ffffff">
    <title>しふと帳</title>
    <style>
        * { box-sizing: border-box; }
        html, body {
            margin: 0;
            padding: 0;
            height: 100%;
            background-color: #ffffff;
            color: #1e293b;
            font-family: -apple-system, BlinkMacSystemFont, "Hiragino Kaku Gothic ProN", "Segoe UI", Roboto, sans-serif;
            -webkit-font-smoothing: antialiased;
        }
        body {
            display: flex;
            justify-content: center;
        }
        .phone-frame {
            width: 100%;
            max-width: 480px;
            height: 100dvh;
            background-color: #ffffff;
            display: flex;
            flex-direction: column;
            position: relative;
            overflow: hidden;
        }
        .header {
            background: #ffffff;
            color: #0f172a;
            padding: 14px 16px;
            font-size: 17px;
            font-weight: 800;
            border-bottom: 1px solid #e2e8f0;
            display: flex;
            justify-content: space-between;
            align-items: center;
            flex-shrink: 0;
        }
        .month-switcher {
            display: flex;
            align-items: center;
            gap: 8px;
        }
        .btn-month {
            background: #f1f5f9;
            color: #0f172a;
            border: 1px solid #cbd5e1;
            border-radius: 8px;
            padding: 5px 10px;
            font-size: 13px;
            font-weight: 700;
            cursor: pointer;
        }
        .month-label {
            font-size: 14px;
            font-weight: 800;
            color: #0f172a;
            min-width: 84px;
            text-align: center;
        }
        .content-area {
            flex: 1;
            overflow-y: auto;
            -webkit-overflow-scrolling: touch;
            padding: 14px;
            padding-bottom: 92px;
            background: #ffffff;
        }
        .tab-content { display: none; }
        .tab-content.active { display: block; }
        .card {
            background: #ffffff;
            border-radius: 16px;
            padding: 14px;
            margin-bottom: 12px;
            border: 1px solid #e2e8f0;
        }
        .card-title {
            margin: 0 0 8px 0;
            font-size: 15px;
            font-weight: 700;
            color: #0f172a;
        }
        .hero-card {
            background: #f8fafc;
            border: 1px solid #cbd5e1;
        }
        .salary-num {
            font-size: 30px;
            font-weight: 800;
            color: #16a34a;
            margin: 4px 0 6px 0;
        }
        .stats-row {
            display: grid;
            grid-template-columns: repeat(3, 1fr);
            gap: 8px;
            margin-top: 10px;
        }
        .stat-box {
            background: #ffffff;
            border: 1px solid #e2e8f0;
            border-radius: 10px;
            padding: 9px 6px;
            text-align: center;
        }
        .stat-label { font-size: 11px; color: #64748b; }
        .stat-val { font-size: 15px; font-weight: 800; color: #0f172a; margin-top: 2px; }
        .form-grid-2 {
            display: grid;
            grid-template-columns: 1fr 1fr;
            gap: 10px;
        }
        .weekday-list {
            display: flex;
            flex-direction: column;
            gap: 7px;
            margin-top: 6px;
        }
        .weekday-row {
            display: grid;
            grid-template-columns: 40px 68px 1fr;
            gap: 6px;
            align-items: center;
            background: #f8fafc;
            border: 1px solid #e2e8f0;
            border-radius: 10px;
            padding: 7px 8px;
        }
        .weekday-label {
            font-size: 13px;
            font-weight: 700;
            text-align: center;
        }
        .weekday-label.sun { color: #dc2626; }
        .weekday-label.sat { color: #2563eb; }
        .weekday-input {
            width: 100%;
            padding: 7px 4px;
            text-align: center;
            font-size: 14px;
            font-weight: 700;
            border-radius: 8px;
            border: 1px solid #cbd5e1;
            background: #ffffff;
        }
        .weekday-slot-select {
            width: 100%;
            padding: 7px 6px;
            font-size: 12px;
            border-radius: 8px;
            border: 1px solid #cbd5e1;
            background: #ffffff;
        }
        .form-group { margin-bottom: 10px; }
        label {
            display: block;
            font-size: 12px;
            color: #475569;
            margin-bottom: 4px;
            font-weight: 600;
        }
        input, select {
            width: 100%;
            padding: 10px;
            border-radius: 10px;
            border: 1px solid #cbd5e1;
            background: #ffffff;
            color: #1e293b;
            font-size: 15px;
        }
        .check-row {
            display: flex;
            align-items: center;
            gap: 8px;
            padding: 8px 10px;
            background: #f8fafc;
            border: 1px solid #e2e8f0;
            border-radius: 10px;
            margin-top: 6px;
        }
        .check-row input[type="checkbox"] {
            width: 20px;
            height: 20px;
            margin: 0;
            flex-shrink: 0;
        }
        .job-item {
            background: #f8fafc;
            border: 1px solid #e2e8f0;
            border-radius: 12px;
            padding: 12px;
            margin-bottom: 10px;
        }
        .job-item-header {
            display: flex;
            justify-content: space-between;
            align-items: center;
            margin-bottom: 8px;
        }
        .btn-remove {
            background: #fee2e2;
            color: #b91c1c;
            border: none;
            border-radius: 8px;
            padding: 6px 10px;
            font-size: 12px;
            font-weight: 700;
            cursor: pointer;
        }
        .btn-add {
            width: 100%;
            background: #f8fafc;
            color: #1e293b;
            border: 1px dashed #94a3b8;
            padding: 11px;
            border-radius: 10px;
            font-size: 13px;
            font-weight: 700;
            cursor: pointer;
            margin-bottom: 8px;
        }
        button.btn-main {
            width: 100%;
            background: #2563eb;
            color: #ffffff;
            border: none;
            padding: 14px;
            border-radius: 12px;
            font-size: 15px;
            font-weight: 800;
            cursor: pointer;
        }
        button.btn-main:active { background: #1d4ed8; }
        .calendar-grid {
            display: grid;
            grid-template-columns: repeat(7, 1fr);
            gap: 4px;
            margin-top: 6px;
        }
        .cal-day {
            background: #ffffff;
            border: 1px solid #e2e8f0;
            border-radius: 8px;
            padding: 5px 2px;
            text-align: center;
            min-height: 62px;
            display: flex;
            flex-direction: column;
            justify-content: space-between;
            cursor: pointer;
            user-select: none;
            -webkit-tap-highlight-color: rgba(37, 99, 235, 0.14);
        }
        .cal-day.empty {
            background: transparent;
            border-color: transparent;
            cursor: default;
            min-height: 40px;
        }
        .cal-day.selected-day {
            outline: 2px solid #2563eb;
            outline-offset: -1px;
        }
        .cal-day.holiday-day:not(.rest-day) {
            background: #fffbeb;
            border-color: #fcd34d;
        }
        .cal-day.has-shift {
            background: #f0fdf4;
            border-color: #86efac;
        }
        .cal-day.rest-day {
            background: #fef2f2;
            border-color: #fca5a5;
        }
        .cal-day.custom-hours:not(.rest-day) {
            border-color: #60a5fa;
            background: #eff6ff;
        }
        .day-top {
            display: flex;
            justify-content: center;
            align-items: center;
            gap: 1px;
            pointer-events: none;
        }
        .day-num {
            font-size: 12px;
            font-weight: 800;
            color: #1e293b;
        }
        .day-num.sun-txt, .day-num.hol-txt { color: #dc2626; }
        .day-num.sat-txt { color: #2563eb; }
        .hol-mark {
            font-size: 8px;
            color: #dc2626;
            font-weight: 800;
            line-height: 1;
            pointer-events: none;
        }
        .shift-tag {
            font-size: 9px;
            border-radius: 4px;
            padding: 2px 1px;
            font-weight: 700;
            overflow: hidden;
            text-overflow: ellipsis;
            white-space: nowrap;
            pointer-events: none;
        }
        .cal-day.has-shift .shift-tag {
            background: #dcfce7;
            color: #15803d;
        }
        .cal-day.rest-day .shift-tag {
            background: #fee2e2;
            color: #b91c1c;
        }
        .cal-day.holiday-day:not(.has-shift):not(.rest-day) .shift-tag {
            background: #fef3c7;
            color: #b45309;
        }
        .cal-day.custom-hours:not(.rest-day) .shift-tag {
            background: #dbeafe;
            color: #1d4ed8;
        }
        .holiday-list {
            margin-top: 10px;
            padding-top: 8px;
            border-top: 1px solid #f1f5f9;
            font-size: 12px;
            color: #475569;
        }
        .day-editor {
            margin-top: 10px;
            padding: 12px;
            background: #f8fafc;
            border: 1px solid #93c5fd;
            border-radius: 12px;
            display: none;
        }
        .day-editor.active { display: block; }
        .summary-row {
            display: flex;
            justify-content: space-between;
            padding: 8px 0;
            border-bottom: 1px solid #f1f5f9;
            font-size: 13px;
        }
        .summary-row:last-child { border-bottom: none; }
        .bottom-nav {
            position: absolute;
            bottom: 0;
            left: 0;
            width: 100%;
            height: calc(62px + env(safe-area-inset-bottom, 0px));
            padding-bottom: env(safe-area-inset-bottom, 0px);
            background: #ffffff;
            border-top: 1px solid #e2e8f0;
            display: flex;
            justify-content: space-around;
            align-items: center;
            z-index: 100;
        }
        .nav-item {
            flex: 1;
            text-align: center;
            font-size: 11px;
            color: #94a3b8;
            cursor: pointer;
            padding: 6px 0;
            font-weight: 600;
        }
        .nav-item.active {
            color: #2563eb;
            font-weight: 800;
        }
        .nav-icon { font-size: 20px; margin-bottom: 2px; }
    </style>
</head>
<body>
    <div class="phone-frame">
        <div class="header">
            <span>📅 しふと帳</span>
            <div class="month-switcher">
                <button type="button" class="btn-month" onclick="shiftMonth(-1)">‹</button>
                <span class="month-label" id="headerMonthLabel">2026年12月</span>
                <button type="button" class="btn-month" onclick="shiftMonth(1)">›</button>
            </div>
        </div>

        <div class="content-area">
            <!-- ① ダッシュボード -->
            <div id="tab-dashboard" class="tab-content active">
                <div class="card hero-card">
                    <div style="font-size: 12px; color: #334155; font-weight: 700;" id="dashMonthSub">2026年12月の概算給与</div>
                    <div class="salary-num" id="totalEarned">¥0</div>
                    <div style="font-size: 12px; color: #334155;" id="targetInfo">目標: ¥120,000（あと ¥120,000）</div>

                    <div class="stats-row">
                        <div class="stat-box">
                            <div class="stat-label">達成率</div>
                            <div class="stat-val" style="color:#2563eb;" id="achievementRate">0%</div>
                        </div>
                        <div class="stat-box">
                            <div class="stat-label">出勤日数</div>
                            <div class="stat-val" id="totalShifts">0日</div>
                        </div>
                        <div class="stat-box">
                            <div class="stat-label">総勤務時間</div>
                            <div class="stat-val" style="color:#15803d;" id="totalHours">0h</div>
                        </div>
                    </div>
                </div>

                <div class="card">
                    <h3 class="card-title">💼 バイト先別の内訳</h3>
                    <div id="jobSummaryList">
                        <div style="font-size:13px; color:#64748b;">計算結果がここに表示されます</div>
                    </div>
                </div>

                <button type="button" class="btn-main" onclick="calculateShifts()">✨ 最適なシフトを再計算する</button>
            </div>

            <!-- ② カレンダー -->
            <div id="tab-calendar" class="tab-content">
                <div class="card">
                    <div style="display:flex; justify-content:space-between; align-items:center;">
                        <h3 class="card-title" style="margin:0;" id="mainCalTitle">2026年12月 シフト</h3>
                        <span style="font-size:12px; color:#64748b;" id="calDaysLabel">31日間</span>
                    </div>
                    <div style="display:grid; grid-template-columns: repeat(7, 1fr); text-align:center; font-size:11px; font-weight:700; margin:8px 0 4px;">
                        <div style="color:#dc2626;">日</div><div>月</div><div>火</div><div>水</div><div>木</div><div>金</div><div style="color:#2563eb;">土</div>
                    </div>
                    <div class="calendar-grid" id="mainCalendarGrid"></div>
                    <div class="holiday-list" id="mainHolidayList"></div>
                </div>
            </div>

            <!-- ③ 条件・年月・祝日・曜日・日別時間＆時間帯設定 -->
            <div id="tab-settings" class="tab-content">
                <div class="card">
                    <h3 class="card-title">🎯 対象年月・目標・祝日・週上限</h3>
                    <div class="form-grid-2">
                        <div class="form-group">
                            <label>対象年月</label>
                            <input type="month" id="targetMonthInput" value="2026-12" onchange="onMonthInputChange()">
                        </div>
                        <div class="form-group">
                            <label>今月の目標金額 (円)</label>
                            <input type="number" id="targetAmount" value="120000" step="5000">
                        </div>
                    </div>
                    <div class="form-group" style="margin-bottom:6px;">
                        <label>週全体の最大出勤 (日/週)</label>
                        <input type="number" id="maxShiftsPerWeekTotal" value="5" min="1" max="7">
                    </div>
                    <div class="check-row">
                        <input type="checkbox" id="treatHolidaysAsOff" onchange="renderHolidayPicker(); renderMainCalendar();">
                        <label for="treatHolidaysAsOff" style="margin:0; font-size:13px; color:#1e293b;">日本の祝日を休み希望にする</label>
                    </div>
                </div>

                <div class="card">
                    <h3 class="card-title">🕒 曜日ごとの入れる時間・時間帯</h3>
                    <div style="font-size:12px; color:#64748b; margin-bottom:6px;">
                        曜日ごとに上限時間（0〜16h、0で休み）と入れる時間帯を設定できます。
                    </div>
                    <div class="weekday-list" id="weekdaySettingsList"></div>
                </div>

                <div class="card">
                    <h3 class="card-title">🚫 休み・日にちごとの時間＆時間帯カレンダー</h3>
                    <div style="font-size:12px; color:#64748b; margin-bottom:6px;">
                        日付をタップすると、その日の「休み」「入れる時間」「入れる時間帯」を設定できます。
                    </div>
                    <div style="display:grid; grid-template-columns: repeat(7, 1fr); text-align:center; font-size:11px; font-weight:700; margin-bottom:4px;">
                        <div style="color:#dc2626;">日</div><div>月</div><div>火</div><div>水</div><div>木</div><div>金</div><div style="color:#2563eb;">土</div>
                    </div>
                    <div class="calendar-grid" id="holidayPickerGrid"></div>

                    <div class="day-editor" id="dayEditor">
                        <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:10px;">
                            <strong style="font-size:13px; color:#0f172a;" id="editingDayTitle">1日 (火) の設定</strong>
                            <button type="button" class="btn-remove" style="background:#e2e8f0; color:#334155;" onclick="closeDayEditor()">閉じる</button>
                        </div>
                        <div class="form-grid-2">
                            <div class="form-group" style="margin-bottom:8px;">
                                <label>入れる時間</label>
                                <select id="dayHourSelect" onchange="applyDayHourSelection()">
                                    <option value="auto">曜日設定に従う</option>
                                    <option value="0">休み（0時間）</option>
                                    <option value="2">2時間</option>
                                    <option value="3">3時間</option>
                                    <option value="4">4時間</option>
                                    <option value="5">5時間</option>
                                    <option value="6">6時間</option>
                                    <option value="7">7時間</option>
                                    <option value="8">8時間</option>
                                </select>
                            </div>
                            <div class="form-group" style="margin-bottom:8px;">
                                <label>入れる時間帯</label>
                                <select id="daySlotSelect" onchange="applyDaySlotSelection()">
                                    <option value="inherit">曜日設定に従う</option>
                                    <option value="any">終日 / 指定なし</option>
                                    <option value="morning">朝・昼 (09:00〜14:00)</option>
                                    <option value="afternoon">午後 (13:00〜18:00)</option>
                                    <option value="evening">夕方・夜 (17:00〜22:00)</option>
                                    <option value="night">深夜 (22:00〜03:00)</option>
                                </select>
                            </div>
                        </div>
                        <div class="form-grid-2">
                            <button type="button" class="btn-add" style="margin-bottom:0;" onclick="toggleDayRest()">休み希望を切替</button>
                            <button type="button" class="btn-add" style="margin-bottom:0;" onclick="resetDayCustom()">曜日設定に戻す</button>
                        </div>
                    </div>
                </div>

                <div class="card">
                    <h3 class="card-title">🏪 バイト先条件（時給・標準時間・上限・優先度）</h3>
                    <div id="jobsContainer"></div>
                    <button type="button" class="btn-add" onclick="addJobRow()">＋ バイト先を追加する</button>
                </div>

                <button type="button" class="btn-main" onclick="calculateAndGoDashboard()">💾 条件を保存して最適化計算</button>
            </div>
        </div>

        <div class="bottom-nav">
            <div class="nav-item active" onclick="switchTab('dashboard')" id="nav-dashboard">
                <div class="nav-icon">📊</div>
                ダッシュボード
            </div>
            <div class="nav-item" onclick="switchTab('calendar')" id="nav-calendar">
                <div class="nav-icon">📅</div>
                カレンダー
            </div>
            <div class="nav-item" onclick="switchTab('settings')" id="nav-settings">
                <div class="nav-icon">⚙️</div>
                条件設定
            </div>
        </div>
    </div>

    <script>
        const WEEKDAY_NAMES = ['日', '月', '火', '水', '木', '金', '土'];
        const TIMESLOT_LABELS = {
            any: '終日',
            morning: '朝昼',
            afternoon: '午後',
            evening: '夕夜',
            night: '深夜'
        };

        let currentYear = 2026;
        let currentMonth = 12;
        let daysInMonth = 31;
        let startWeekday = 2; // 2026-12-01 is Tuesday (2)
        let monthHolidays = {}; // 'YYYY-MM-DD': '祝日名'

        let unavailableDays = new Set();
        let weekdayHours = { 0: 6, 1: 4, 2: 4, 3: 4, 4: 4, 5: 5, 6: 6 };
        let weekdayTimeslots = {
            0: 'any',
            1: 'evening',
            2: 'evening',
            3: 'evening',
            4: 'evening',
            5: 'evening',
            6: 'any'
        };
        let dayCustomHours = {};
        let dayCustomTimeslots = {};
        let selectedDayIndex = null;
        let latestSchedule = [];
        let jobCounter = 0;

        function formatIsoDate(year, month, day) {
            const mm = String(month).padStart(2, '0');
            const dd = String(day).padStart(2, '0');
            return `${year}-${mm}-${dd}`;
        }

        function switchTab(tabName) {
            document.querySelectorAll('.tab-content').forEach(el => el.classList.remove('active'));
            document.querySelectorAll('.nav-item').forEach(el => el.classList.remove('active'));
            document.getElementById('tab-' + tabName).classList.add('active');
            document.getElementById('nav-' + tabName).classList.add('active');
            if (tabName === 'calendar') {
                renderMainCalendar();
            } else if (tabName === 'settings') {
                renderWeekdaySettingsInputs();
                renderHolidayPicker();
            }
        }

        function getWeekdayForDay(dayIdx) {
            return (startWeekday + dayIdx) % 7;
        }

        function isHolidaysOffEnabled() {
            return document.getElementById('treatHolidaysAsOff').checked;
        }

        function isDayEffectivelyRest(dayIdx) {
            if (unavailableDays.has(dayIdx) || dayCustomHours[dayIdx] === 0) {
                return true;
            }
            if (isHolidaysOffEnabled()) {
                const iso = formatIsoDate(currentYear, currentMonth, dayIdx + 1);
                if (monthHolidays[iso]) {
                    return true;
                }
            }
            return false;
        }

        async function loadMonthCalendar(year, month, shouldRecalculate = true) {
            currentYear = year;
            currentMonth = month;
            document.getElementById('targetMonthInput').value = `${year}-${String(month).padStart(2, '0')}`;
            document.getElementById('headerMonthLabel').innerText = `${year}年${month}月`;
            document.getElementById('dashMonthSub').innerText = `${year}年${month}月の概算給与`;
            document.getElementById('mainCalTitle').innerText = `${year}年${month}月 シフト`;

            try {
                const res = await fetch(`/api/calendar-meta?year=${year}&month=${month}`);
                if (res.ok) {
                    const meta = await res.json();
                    daysInMonth = meta.days_in_month;
                    startWeekday = meta.start_weekday;
                    monthHolidays = meta.holidays || {};
                }
            } catch (e) {
                const lastDay = new Date(year, month, 0);
                daysInMonth = lastDay.getDate();
                startWeekday = new Date(year, month - 1, 1).getDay();
                monthHolidays = {};
            }

            document.getElementById('calDaysLabel').innerText = `${daysInMonth}日間`;
            unavailableDays = new Set([...unavailableDays].filter(d => d < daysInMonth));

            const nextHours = {};
            Object.keys(dayCustomHours).forEach(k => {
                const n = parseInt(k, 10);
                if (!isNaN(n) && n < daysInMonth) nextHours[n] = dayCustomHours[k];
            });
            dayCustomHours = nextHours;

            const nextSlots = {};
            Object.keys(dayCustomTimeslots).forEach(k => {
                const n = parseInt(k, 10);
                if (!isNaN(n) && n < daysInMonth) nextSlots[n] = dayCustomTimeslots[k];
            });
            dayCustomTimeslots = nextSlots;

            if (selectedDayIndex !== null && selectedDayIndex >= daysInMonth) {
                closeDayEditor();
            }

            renderHolidayList();
            renderHolidayPicker();
            renderMainCalendar();

            if (shouldRecalculate && collectJobs().length > 0) {
                await calculateShifts();
            }
        }

        function onMonthInputChange() {
            const val = document.getElementById('targetMonthInput').value;
            if (!val || !val.includes('-')) return;
            const [yStr, mStr] = val.split('-');
            const y = parseInt(yStr, 10);
            const m = parseInt(mStr, 10);
            if (!isNaN(y) && !isNaN(m)) {
                loadMonthCalendar(y, m, true);
            }
        }

        function shiftMonth(delta) {
            let y = currentYear;
            let m = currentMonth + delta;
            if (m < 1) {
                m = 12;
                y -= 1;
            } else if (m > 12) {
                m = 1;
                y += 1;
            }
            loadMonthCalendar(y, m, true);
        }

        function renderHolidayList() {
            const box = document.getElementById('mainHolidayList');
            const entries = Object.entries(monthHolidays).sort((a, b) => a[0].localeCompare(b[0]));
            if (!entries.length) {
                box.innerHTML = '🎌 今月の祝日: なし';
                return;
            }
            const items = entries.map(([iso, name]) => {
                const d = parseInt(iso.split('-')[2], 10);
                const wName = WEEKDAY_NAMES[getWeekdayForDay(d - 1)];
                return `${currentMonth}/${d}(${wName}) ${name}`;
            });
            box.innerHTML = '🎌 祝日: ' + items.join('、 ');
        }

        function renderWeekdaySettingsInputs() {
            const list = document.getElementById('weekdaySettingsList');
            list.innerHTML = '';
            for (let w = 0; w < 7; w++) {
                const row = document.createElement('div');
                row.className = 'weekday-row';

                const lbl = document.createElement('div');
                lbl.className = 'weekday-label' + (w === 0 ? ' sun' : w === 6 ? ' sat' : '');
                lbl.innerText = WEEKDAY_NAMES[w] + '曜';

                const inp = document.createElement('input');
                inp.type = 'number';
                inp.min = '0';
                inp.max = '16';
                inp.className = 'weekday-input';
                inp.value = weekdayHours[w] ?? 5;
                inp.onchange = () => {
                    const v = Math.max(0, Math.min(16, parseInt(inp.value, 10) || 0));
                    inp.value = v;
                    weekdayHours[w] = v;
                    renderHolidayPicker();
                };

                const sel = document.createElement('select');
                sel.className = 'weekday-slot-select';
                const currentSlot = weekdayTimeslots[w] || 'any';
                sel.innerHTML = `
                    <option value="any" ${currentSlot === 'any' ? 'selected' : ''}>終日 / 指定なし</option>
                    <option value="morning" ${currentSlot === 'morning' ? 'selected' : ''}>朝・昼 (09:00〜14:00)</option>
                    <option value="afternoon" ${currentSlot === 'afternoon' ? 'selected' : ''}>午後 (13:00〜18:00)</option>
                    <option value="evening" ${currentSlot === 'evening' ? 'selected' : ''}>夕方・夜 (17:00〜22:00)</option>
                    <option value="night" ${currentSlot === 'night' ? 'selected' : ''}>深夜 (22:00〜03:00)</option>
                `;
                sel.onchange = () => {
                    weekdayTimeslots[w] = sel.value;
                    renderHolidayPicker();
                };

                row.appendChild(lbl);
                row.appendChild(inp);
                row.appendChild(sel);
                list.appendChild(row);
            }
        }

        function openDayEditor(dayIdx) {
            selectedDayIndex = dayIdx;
            const wName = WEEKDAY_NAMES[getWeekdayForDay(dayIdx)];
            const iso = formatIsoDate(currentYear, currentMonth, dayIdx + 1);
            const holName = monthHolidays[iso];
            document.getElementById('editingDayTitle').innerText =
                `${currentMonth}/${dayIdx + 1} (${wName})${holName ? '・' + holName : ''}`;

            const hourSel = document.getElementById('dayHourSelect');
            if (unavailableDays.has(dayIdx) || dayCustomHours[dayIdx] === 0) {
                hourSel.value = '0';
            } else if (dayCustomHours[dayIdx] !== undefined) {
                hourSel.value = String(dayCustomHours[dayIdx]);
            } else {
                hourSel.value = 'auto';
            }

            const slotSel = document.getElementById('daySlotSelect');
            slotSel.value = dayCustomTimeslots[dayIdx] || 'inherit';

            const editor = document.getElementById('dayEditor');
            editor.classList.add('active');
            renderHolidayPicker();
            editor.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
        }

        function closeDayEditor() {
            selectedDayIndex = null;
            document.getElementById('dayEditor').classList.remove('active');
            renderHolidayPicker();
        }

        function applyDayHourSelection() {
            if (selectedDayIndex === null) return;
            const val = document.getElementById('dayHourSelect').value;
            if (val === 'auto') {
                unavailableDays.delete(selectedDayIndex);
                delete dayCustomHours[selectedDayIndex];
            } else if (val === '0') {
                unavailableDays.add(selectedDayIndex);
                dayCustomHours[selectedDayIndex] = 0;
            } else {
                unavailableDays.delete(selectedDayIndex);
                dayCustomHours[selectedDayIndex] = parseInt(val, 10);
            }
            renderHolidayPicker();
        }

        function applyDaySlotSelection() {
            if (selectedDayIndex === null) return;
            const val = document.getElementById('daySlotSelect').value;
            if (val === 'inherit') {
                delete dayCustomTimeslots[selectedDayIndex];
            } else {
                dayCustomTimeslots[selectedDayIndex] = val;
            }
            renderHolidayPicker();
        }

        function toggleDayRest() {
            if (selectedDayIndex === null) return;
            const isRest = unavailableDays.has(selectedDayIndex) || dayCustomHours[selectedDayIndex] === 0;
            if (isRest) {
                unavailableDays.delete(selectedDayIndex);
                if (dayCustomHours[selectedDayIndex] === 0) {
                    delete dayCustomHours[selectedDayIndex];
                }
            } else {
                unavailableDays.add(selectedDayIndex);
                dayCustomHours[selectedDayIndex] = 0;
            }
            openDayEditor(selectedDayIndex);
        }

        function resetDayCustom() {
            if (selectedDayIndex === null) return;
            unavailableDays.delete(selectedDayIndex);
            delete dayCustomHours[selectedDayIndex];
            delete dayCustomTimeslots[selectedDayIndex];
            openDayEditor(selectedDayIndex);
        }

        function renderHolidayPicker() {
            const grid = document.getElementById('holidayPickerGrid');
            grid.innerHTML = '';

            for (let b = 0; b < startWeekday; b++) {
                const empty = document.createElement('div');
                empty.className = 'cal-day empty';
                grid.appendChild(empty);
            }

            for (let d = 0; d < daysInMonth; d++) {
                const wIdx = getWeekdayForDay(d);
                const iso = formatIsoDate(currentYear, currentMonth, d + 1);
                const holName = monthHolidays[iso];
                const isRest = isDayEffectivelyRest(d);
                const hasCustom = !isRest && (dayCustomHours[d] !== undefined || dayCustomTimeslots[d] !== undefined);
                const effectiveHours = isRest
                    ? 0
                    : (dayCustomHours[d] !== undefined ? dayCustomHours[d] : (weekdayHours[wIdx] ?? 5));
                const effectiveSlotCode = dayCustomTimeslots[d] || weekdayTimeslots[wIdx] || 'any';
                const slotShort = TIMESLOT_LABELS[effectiveSlotCode] || '終日';

                const cell = document.createElement('div');
                cell.className = 'cal-day'
                    + (selectedDayIndex === d ? ' selected-day' : '')
                    + (holName ? ' holiday-day' : '')
                    + (isRest ? ' rest-day' : hasCustom ? ' custom-hours' : '');
                cell.addEventListener('click', () => openDayEditor(d));

                const top = document.createElement('div');
                top.className = 'day-top';
                const numClass = holName ? 'hol-txt' : (wIdx === 0 ? 'sun-txt' : wIdx === 6 ? 'sat-txt' : '');
                top.innerHTML = `<span class="day-num ${numClass}">${d + 1}</span>${holName ? '<span class="hol-mark">祝</span>' : ''}`;

                const tag = document.createElement('div');
                tag.className = 'shift-tag';
                tag.innerText = isRest ? '休み' : `${effectiveHours}h/${slotShort}`;

                cell.appendChild(top);
                cell.appendChild(tag);
                grid.appendChild(cell);
            }
        }

        function addJobRow(defaults = {}) {
            jobCounter += 1;
            const id = defaults.job_id || ('job_' + jobCounter);
            const name = defaults.name || ('バイト' + jobCounter);
            const wage = defaults.hourly_wage || 1200;
            const hours = defaults.hours_per_shift || 5;
            const maxDays = defaults.max_days_per_week || 3;
            const priority = defaults.priority || 3;

            const container = document.getElementById('jobsContainer');
            const div = document.createElement('div');
            div.className = 'job-item';
            div.dataset.jobId = id;
            div.innerHTML = `
                <div class="job-item-header">
                    <strong style="font-size:13px; color:#0f172a;">バイト先設定</strong>
                    <button type="button" class="btn-remove" onclick="this.parentElement.parentElement.remove()">削除</button>
                </div>
                <div class="form-grid-2">
                    <div class="form-group">
                        <label>バイト先名</label>
                        <input type="text" class="job-name" value="${name}">
                    </div>
                    <div class="form-group">
                        <label>時給 (円)</label>
                        <input type="number" class="job-wage" value="${wage}" step="50" min="500">
                    </div>
                </div>
                <div class="form-grid-2">
                    <div class="form-group">
                        <label>標準勤務時間 (h)</label>
                        <input type="number" class="job-hours" value="${hours}" min="1" max="16">
                    </div>
                    <div class="form-group">
                        <label>週上限日数 (日/週)</label>
                        <input type="number" class="job-max-days" value="${maxDays}" min="0" max="7">
                    </div>
                </div>
                <div class="form-group" style="margin-bottom:0;">
                    <label>優先度 (1:低 〜 5:高)</label>
                    <select class="job-priority">
                        <option value="1" ${priority === 1 ? 'selected' : ''}>1（低）</option>
                        <option value="2" ${priority === 2 ? 'selected' : ''}>2</option>
                        <option value="3" ${priority === 3 ? 'selected' : ''}>3（普通）</option>
                        <option value="4" ${priority === 4 ? 'selected' : ''}>4</option>
                        <option value="5" ${priority === 5 ? 'selected' : ''}>5（最優先）</option>
                    </select>
                </div>
            `;
            container.appendChild(div);
        }

        function collectJobs() {
            const rows = document.querySelectorAll('.job-item');
            const jobs = [];
            rows.forEach((row, idx) => {
                const name = row.querySelector('.job-name').value.trim() || ('バイト' + (idx + 1));
                const wage = parseInt(row.querySelector('.job-wage').value, 10) || 1200;
                const hours = parseInt(row.querySelector('.job-hours').value, 10) || 5;
                const maxDays = parseInt(row.querySelector('.job-max-days').value, 10) || 3;
                const priority = parseInt(row.querySelector('.job-priority').value, 10) || 3;
                jobs.push({
                    job_id: row.dataset.jobId || ('job_' + (idx + 1)),
                    name: name,
                    hourly_wage: wage,
                    hours_per_shift: hours,
                    max_days_per_week: maxDays,
                    priority: priority
                });
            });
            return jobs;
        }

        async function calculateShifts() {
            const targetAmount = parseInt(document.getElementById('targetAmount').value, 10) || 0;
            const maxShiftsTotal = parseInt(document.getElementById('maxShiftsPerWeekTotal').value, 10) || 5;
            const jobs = collectJobs();

            if (jobs.length === 0) {
                alert('バイト先を1つ以上追加してください。');
                return false;
            }

            const wdPayload = {};
            const wdSlotPayload = {};
            Object.keys(weekdayHours).forEach(k => {
                wdPayload[String(k)] = parseInt(weekdayHours[k], 10) || 0;
                wdSlotPayload[String(k)] = weekdayTimeslots[k] || 'any';
            });

            const dayPayload = {};
            Object.keys(dayCustomHours).forEach(k => {
                dayPayload[String(k)] = parseInt(dayCustomHours[k], 10) || 0;
            });

            const daySlotPayload = {};
            Object.keys(dayCustomTimeslots).forEach(k => {
                daySlotPayload[String(k)] = dayCustomTimeslots[k];
            });

            const payload = {
                target_amount: targetAmount,
                year: currentYear,
                month: currentMonth,
                days_in_month: daysInMonth,
                start_weekday: startWeekday,
                treat_holidays_as_off: isHolidaysOffEnabled(),
                weekday_hours: wdPayload,
                weekday_timeslots: wdSlotPayload,
                day_custom_hours: dayPayload,
                day_custom_timeslots: daySlotPayload,
                jobs: jobs,
                unavailable_days: Array.from(unavailableDays),
                max_shifts_per_week_total: maxShiftsTotal
            };

            try {
                const res = await fetch('/api/optimize', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(payload)
                });
                const data = await res.json();
                if (!res.ok) {
                    alert('計算できませんでした: ' + (data.detail || '条件を見直してください。'));
                    return false;
                }

                latestSchedule = data.schedule || [];
                document.getElementById('totalEarned').innerText = '¥' + data.total_earned.toLocaleString();
                document.getElementById('achievementRate').innerText = data.achievement_rate + '%';
                document.getElementById('totalShifts').innerText = data.total_shifts + '日';
                document.getElementById('totalHours').innerText = (data.total_hours ?? 0) + 'h';

                const remainText = data.shortfall > 0
                    ? 'あと ¥' + data.shortfall.toLocaleString()
                    : '🎉 目標達成！';
                document.getElementById('targetInfo').innerText =
                    '目標: ¥' + data.target_amount.toLocaleString() + '（' + remainText + '）';

                renderJobSummary(data.job_summary || []);
                renderMainCalendar();
                return true;
            } catch (err) {
                alert('通信エラーが発生しました: ' + err);
                return false;
            }
        }

        async function calculateAndGoDashboard() {
            const ok = await calculateShifts();
            if (ok) {
                switchTab('dashboard');
            }
        }

        function renderJobSummary(summaryList) {
            const box = document.getElementById('jobSummaryList');
            if (!summaryList.length) {
                box.innerHTML = '<div style="font-size:13px; color:#64748b;">内訳データなし</div>';
                return;
            }
            box.innerHTML = summaryList.map(item => `
                <div class="summary-row">
                    <div><strong>${item.name}</strong> <span style="color:#64748b;">(${item.shifts}日 / ${item.hours ?? 0}h)</span></div>
                    <div style="font-weight:700; color:#15803d;">¥${item.earned.toLocaleString()}</div>
                </div>
            `).join('');
        }

        function renderMainCalendar() {
            const grid = document.getElementById('mainCalendarGrid');
            grid.innerHTML = '';

            for (let b = 0; b < startWeekday; b++) {
                const empty = document.createElement('div');
                empty.className = 'cal-day empty';
                grid.appendChild(empty);
            }

            const shiftMap = {};
            latestSchedule.forEach(s => {
                shiftMap[s.day] = s;
            });

            for (let d = 1; d <= daysInMonth; d++) {
                const wIdx = getWeekdayForDay(d - 1);
                const iso = formatIsoDate(currentYear, currentMonth, d);
                const holName = monthHolidays[iso];
                const isRest = isDayEffectivelyRest(d - 1);

                const cell = document.createElement('div');
                cell.className = 'cal-day' + (holName ? ' holiday-day' : '');

                const top = document.createElement('div');
                top.className = 'day-top';
                const numClass = holName ? 'hol-txt' : (wIdx === 0 ? 'sun-txt' : wIdx === 6 ? 'sat-txt' : '');
                top.innerHTML = `<span class="day-num ${numClass}">${d}</span>${holName ? '<span class="hol-mark">祝</span>' : ''}`;
                cell.appendChild(top);

                if (isRest) {
                    cell.classList.add('rest-day');
                    const tag = document.createElement('div');
                    tag.className = 'shift-tag';
                    tag.innerText = '休み';
                    cell.appendChild(tag);
                } else if (shiftMap[d]) {
                    cell.classList.add('has-shift');
                    const slotShort = TIMESLOT_LABELS[shiftMap[d].timeslot] || '終日';
                    const tag = document.createElement('div');
                    tag.className = 'shift-tag';
                    tag.innerText = `${shiftMap[d].job_name} ${shiftMap[d].hours}h/${slotShort}`;
                    cell.appendChild(tag);
                } else if (holName) {
                    const tag = document.createElement('div');
                    tag.className = 'shift-tag';
                    tag.innerText = holName.slice(0, 4);
                    cell.appendChild(tag);
                }

                grid.appendChild(cell);
            }
        }

        window.onload = () => {
            addJobRow({ job_id: 'job_a', name: 'カフェA', hourly_wage: 1200, hours_per_shift: 5, max_days_per_week: 3, priority: 4 });
            addJobRow({ job_id: 'job_b', name: '居酒屋B', hourly_wage: 1400, hours_per_shift: 5, max_days_per_week: 3, priority: 3 });
            renderWeekdaySettingsInputs();
            loadMonthCalendar(2026, 12, true);
        };
    </script>
</body>
</html>
    """


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)
