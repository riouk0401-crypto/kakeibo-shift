from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field
from typing import List
from ortools.sat.python import cp_model

app = FastAPI(
    title="しふと帳 - 最適化バックエンド API",
    description="詳細条件設定・カレンダー休み選択対応版",
    version="3.0.0"
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


class JobInfo(BaseModel):
    job_id: str
    name: str
    hourly_wage: int = Field(..., ge=500)
    hours_per_shift: int = Field(5, ge=1, le=16)
    max_days_per_week: int = Field(3, ge=0, le=7)
    priority: int = Field(3, ge=1, le=5)


class OptimizationRequest(BaseModel):
    target_amount: int = Field(..., ge=0)
    days_in_month: int = Field(30, ge=28, le=31)
    jobs: List[JobInfo]
    unavailable_days: List[int] = []  # 0-indexed day numbers (0 = 1日目)
    max_shifts_per_week_total: int = Field(5, ge=0, le=7)


def save_results_to_supabase(user_id: str, result_data: dict):
    print(f"[Supabase DB] 保存完了: 予想総額={result_data.get('total_earned')}円, 日数={result_data.get('total_shifts')}日")
    return True


@app.post("/api/optimize", summary="シフト最適化計算")
def optimize_shifts(req: OptimizationRequest):
    try:
        if not req.jobs:
            raise HTTPException(status_code=400, detail="バイト先を1つ以上登録してください。")

        model = cp_model.CpModel()
        num_days = req.days_in_month
        num_jobs = len(req.jobs)

        # 変数: shift[d, j] = 1 なら d日目(0始まり)にバイトjに入る
        shift = {}
        for d in range(num_days):
            for j in range(num_jobs):
                shift[d, j] = model.NewBoolVar(f"shift_d{d}_j{j}")

        # 1. 休み希望日は出勤不可
        unavailable_set = set(d for d in req.unavailable_days if 0 <= d < num_days)
        for d in unavailable_set:
            for j in range(num_jobs):
                model.Add(shift[d, j] == 0)

        # 2. 1日に最大1シフトまで
        for d in range(num_days):
            model.Add(sum(shift[d, j] for j in range(num_jobs)) <= 1)

        # 3. 週ごとの出勤上限（全体＆バイト先別）
        num_weeks = (num_days + 6) // 7
        for w in range(num_weeks):
            start_day = w * 7
            end_day = min(start_day + 7, num_days)

            week_all = [shift[d, j] for d in range(start_day, end_day) for j in range(num_jobs)]
            model.Add(sum(week_all) <= req.max_shifts_per_week_total)

            for j_idx, job in enumerate(req.jobs):
                week_job = [shift[d, j_idx] for d in range(start_day, end_day)]
                model.Add(sum(week_job) <= job.max_days_per_week)

        # 4. 給与計算と目標金額制約
        job_incomes = [job.hourly_wage * job.hours_per_shift for job in req.jobs]
        total_earned = sum(
            shift[d, j_idx] * job_incomes[j_idx]
            for d in range(num_days)
            for j_idx in range(num_jobs)
        )
        model.Add(total_earned >= req.target_amount)

        # 5. 目的関数：優先度が高いバイトを優先しつつ、無駄な出勤日数を抑える
        # 優先度(1〜5)に応じてスコアを加算し、1シフトあたりの固定ペナルティを引く
        objective_terms = []
        for d in range(num_days):
            for j_idx, job in enumerate(req.jobs):
                score = job.priority * 2000 + job_incomes[j_idx] - 1500
                objective_terms.append(shift[d, j_idx] * score)
        model.Maximize(sum(objective_terms))

        solver = cp_model.CpSolver()
        solver.parameters.max_time_in_seconds = 5.0
        status = solver.Solve(model)

        if status in (cp_model.OPTIMAL, cp_model.FEASIBLE):
            schedule_result = []
            actual_earned = 0
            total_shifts = 0
            job_summary = {
                job.job_id: {"name": job.name, "shifts": 0, "earned": 0}
                for job in req.jobs
            }

            for d in range(num_days):
                for j_idx, job in enumerate(req.jobs):
                    if solver.Value(shift[d, j_idx]) == 1:
                        earned_amount = job.hourly_wage * job.hours_per_shift
                        actual_earned += earned_amount
                        total_shifts += 1
                        job_summary[job.job_id]["shifts"] += 1
                        job_summary[job.job_id]["earned"] += earned_amount
                        schedule_result.append({
                            "day": d + 1,
                            "job_id": job.job_id,
                            "job_name": job.name,
                            "hours": job.hours_per_shift,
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
                "job_summary": list(job_summary.values()),
                "schedule": schedule_result
            }

            save_results_to_supabase("user_demo_001", result_payload)
            return result_payload

        raise HTTPException(
            status_code=422,
            detail="指定された条件ではシフトを組めませんでした。目標金額を下げるか、休み希望日・週上限を見直してください。"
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
    <meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no">
    <title>しふと帳</title>
    <style>
        * { box-sizing: border-box; }
        body {
            background-color: #f8fafc;
            color: #1e293b;
            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
            margin: 0;
            padding: 0;
            display: flex;
            justify-content: center;
        }
        .phone-frame {
            width: 100%;
            max-width: 480px;
            height: 100vh;
            background-color: #ffffff;
            display: flex;
            flex-direction: column;
            box-shadow: 0 0 20px rgba(0,0,0,0.05);
            position: relative;
        }
        .header {
            background: #ffffff;
            color: #0f172a;
            padding: 16px 20px;
            font-size: 18px;
            font-weight: bold;
            border-bottom: 1px solid #e2e8f0;
            display: flex;
            justify-content: space-between;
            align-items: center;
        }
        .badge {
            font-size: 12px;
            background: #eff6ff;
            color: #2563eb;
            padding: 4px 10px;
            border-radius: 999px;
            font-weight: 600;
        }
        .content-area {
            flex: 1;
            overflow-y: auto;
            padding: 16px;
            padding-bottom: 84px;
        }
        .tab-content { display: none; }
        .tab-content.active { display: block; }
        .card {
            background: #ffffff;
            border-radius: 16px;
            padding: 16px;
            margin-bottom: 14px;
            border: 1px solid #e2e8f0;
            box-shadow: 0 1px 3px rgba(0,0,0,0.02);
        }
        .card-title {
            margin: 0 0 10px 0;
            font-size: 15px;
            font-weight: 700;
            color: #0f172a;
        }
        .hero-card {
            background: linear-gradient(135deg, #eff6ff, #dbeafe);
            border: 1px solid #bfdbfe;
        }
        .salary-num {
            font-size: 32px;
            font-weight: 800;
            color: #16a34a;
            margin: 4px 0 8px 0;
        }
        .stats-row {
            display: grid;
            grid-template-columns: repeat(3, 1fr);
            gap: 8px;
            margin-top: 10px;
        }
        .stat-box {
            background: rgba(255,255,255,0.85);
            border-radius: 10px;
            padding: 10px 8px;
            text-align: center;
        }
        .stat-label { font-size: 11px; color: #64748b; }
        .stat-val { font-size: 15px; font-weight: 700; color: #0f172a; margin-top: 2px; }
        .form-grid-2 {
            display: grid;
            grid-template-columns: 1fr 1fr;
            gap: 10px;
        }
        .form-group { margin-bottom: 12px; }
        label {
            display: block;
            font-size: 12px;
            color: #475569;
            margin-bottom: 4px;
            font-weight: 600;
        }
        input, select {
            width: 100%;
            padding: 9px 10px;
            border-radius: 10px;
            border: 1px solid #cbd5e1;
            background: #ffffff;
            color: #1e293b;
            font-size: 14px;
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
            border-radius: 6px;
            padding: 4px 8px;
            font-size: 11px;
            font-weight: 600;
            cursor: pointer;
        }
        .btn-add {
            width: 100%;
            background: #f1f5f9;
            color: #1e293b;
            border: 1px dashed #94a3b8;
            padding: 10px;
            border-radius: 10px;
            font-size: 13px;
            font-weight: 600;
            cursor: pointer;
            margin-bottom: 8px;
        }
        button.btn-main {
            width: 100%;
            background: #2563eb;
            color: white;
            border: none;
            padding: 14px;
            border-radius: 12px;
            font-size: 15px;
            font-weight: bold;
            cursor: pointer;
            box-shadow: 0 4px 12px rgba(37, 99, 235, 0.2);
        }
        button.btn-main:active { background: #1d4ed8; }
        .calendar-grid {
            display: grid;
            grid-template-columns: repeat(7, 1fr);
            gap: 6px;
            margin-top: 8px;
        }
        .cal-day {
            background: #f8fafc;
            border: 1px solid #e2e8f0;
            border-radius: 8px;
            padding: 6px 2px;
            text-align: center;
            min-height: 50px;
            display: flex;
            flex-direction: column;
            justify-content: space-between;
            cursor: pointer;
            user-select: none;
        }
        .cal-day.has-shift {
            background: #f0fdf4;
            border-color: #86efac;
        }
        .cal-day.rest-day {
            background: #fef2f2;
            border-color: #fca5a5;
        }
        .day-num {
            font-size: 12px;
            font-weight: 700;
            color: #334155;
        }
        .shift-tag {
            font-size: 9px;
            border-radius: 4px;
            padding: 2px 1px;
            font-weight: 600;
            overflow: hidden;
            text-overflow: ellipsis;
            white-space: nowrap;
        }
        .cal-day.has-shift .shift-tag {
            background: #dcfce7;
            color: #15803d;
        }
        .cal-day.rest-day .shift-tag {
            background: #fee2e2;
            color: #b91c1c;
        }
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
            height: 64px;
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
            font-weight: 500;
        }
        .nav-item.active {
            color: #2563eb;
            font-weight: 700;
        }
        .nav-icon { font-size: 20px; margin-bottom: 2px; }
    </style>
</head>
<body>
    <div class="phone-frame">
        <div class="header">
            <span>📅 しふと帳</span>
            <span class="badge" id="statusBadge">OR-Tools 稼働中</span>
        </div>

        <div class="content-area">
            <!-- ① ダッシュボード -->
            <div id="tab-dashboard" class="tab-content active">
                <div class="card hero-card">
                    <div style="font-size: 12px; color: #1e40af; font-weight: 700;">今月の概算給与</div>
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
                            <div class="stat-label">休み希望</div>
                            <div class="stat-val" style="color:#dc2626;" id="restCount">0日</div>
                        </div>
                    </div>
                </div>

                <div class="card">
                    <h3 class="card-title">💼 バイト先別の内訳</h3>
                    <div id="jobSummaryList">
                        <div style="font-size:13px; color:#64748b;">計算結果がここに表示されます</div>
                    </div>
                </div>

                <button class="btn-main" onclick="calculateShifts()">✨ 最適なシフトを再計算する</button>
            </div>

            <!-- ② カレンダー -->
            <div id="tab-calendar" class="tab-content">
                <div class="card">
                    <div style="display:flex; justify-content:space-between; align-items:center;">
                        <h3 class="card-title" style="margin:0;">📆 確定シフトカレンダー</h3>
                        <span style="font-size:12px; color:#64748b;" id="calDaysLabel">30日間</span>
                    </div>
                    <div style="display:grid; grid-template-columns: repeat(7, 1fr); text-align:center; font-size:11px; color:#94a3b8; font-weight:700; margin:8px 0 4px;">
                        <div>日</div><div>月</div><div>火</div><div>水</div><div>木</div><div>金</div><div>土</div>
                    </div>
                    <div class="calendar-grid" id="mainCalendarGrid"></div>
                </div>
            </div>

            <!-- ③ 条件・休み設定 -->
            <div id="tab-settings" class="tab-content">
                <div class="card">
                    <h3 class="card-title">🎯 目標・期間・週上限</h3>
                    <div class="form-grid-2">
                        <div class="form-group">
                            <label>今月の目標金額 (円)</label>
                            <input type="number" id="targetAmount" value="120000" step="5000">
                        </div>
                        <div class="form-group">
                            <label>対象日数</label>
                            <select id="daysInMonth" onchange="onDaysChange()">
                                <option value="28">28日</option>
                                <option value="30" selected>30日</option>
                                <option value="31">31日</option>
                            </select>
                        </div>
                    </div>
                    <div class="form-group">
                        <label>週全体の最大出勤日数 (日/週)</label>
                        <input type="number" id="maxShiftsPerWeekTotal" value="5" min="1" max="7">
                    </div>
                </div>

                <div class="card">
                    <h3 class="card-title">🚫 休み希望日をカレンダーから選択</h3>
                    <div style="font-size:12px; color:#64748b; margin-bottom:6px;">
                        日付をタップすると「休み希望（赤）」を切り替えられます。
                    </div>
                    <div class="calendar-grid" id="holidayPickerGrid"></div>
                </div>

                <div class="card">
                    <h3 class="card-title">🏪 バイト先条件（時給・時間・上限・優先度）</h3>
                    <div id="jobsContainer"></div>
                    <button type="button" class="btn-add" onclick="addJobRow()">＋ バイト先を追加する</button>
                </div>

                <button class="btn-main" onclick="calculateAndGoDashboard()">💾 条件を保存して最適化計算</button>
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
        // 休み希望日（0始まり: 4 = 5日目）
        let unavailableDays = new Set([4, 11, 14, 19]);
        let latestSchedule = [];
        let jobCounter = 0;

        function switchTab(tabName) {
            document.querySelectorAll('.tab-content').forEach(el => el.classList.remove('active'));
            document.querySelectorAll('.nav-item').forEach(el => el.classList.remove('active'));
            document.getElementById('tab-' + tabName).classList.add('active');
            document.getElementById('nav-' + tabName).classList.add('active');
            if (tabName === 'calendar') {
                renderMainCalendar();
            } else if (tabName === 'settings') {
                renderHolidayPicker();
            }
        }

        function getDaysInMonth() {
            return parseInt(document.getElementById('daysInMonth').value, 10) || 30;
        }

        function onDaysChange() {
            const days = getDaysInMonth();
            document.getElementById('calDaysLabel').innerText = days + '日間';
            unavailableDays = new Set([...unavailableDays].filter(d => d < days));
            renderHolidayPicker();
        }

        function renderHolidayPicker() {
            const days = getDaysInMonth();
            const grid = document.getElementById('holidayPickerGrid');
            grid.innerHTML = '';

            for (let d = 0; d < days; d++) {
                const isRest = unavailableDays.has(d);
                const cell = document.createElement('div');
                cell.className = 'cal-day' + (isRest ? ' rest-day' : '');
                cell.onclick = () => {
                    if (unavailableDays.has(d)) {
                        unavailableDays.delete(d);
                    } else {
                        unavailableDays.add(d);
                    }
                    renderHolidayPicker();
                };

                const num = document.createElement('div');
                num.className = 'day-num';
                num.innerText = d + 1;

                const tag = document.createElement('div');
                tag.className = 'shift-tag';
                tag.innerText = isRest ? '休み' : '可';

                cell.appendChild(num);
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
                        <label>1回の勤務時間 (h)</label>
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
            const daysInMonth = getDaysInMonth();
            const maxShiftsTotal = parseInt(document.getElementById('maxShiftsPerWeekTotal').value, 10) || 5;
            const jobs = collectJobs();

            if (jobs.length === 0) {
                alert('バイト先を1つ以上追加してください。');
                return false;
            }

            const payload = {
                target_amount: targetAmount,
                days_in_month: daysInMonth,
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
                document.getElementById('restCount').innerText = unavailableDays.size + '日';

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
                    <div><strong>${item.name}</strong> <span style="color:#64748b;">(${item.shifts}日)</span></div>
                    <div style="font-weight:700; color:#15803d;">¥${item.earned.toLocaleString()}</div>
                </div>
            `).join('');
        }

        function renderMainCalendar() {
            const days = getDaysInMonth();
            const grid = document.getElementById('mainCalendarGrid');
            grid.innerHTML = '';

            const shiftMap = {};
            latestSchedule.forEach(s => {
                shiftMap[s.day] = s.job_name;
            });

            for (let d = 1; d <= days; d++) {
                const cell = document.createElement('div');
                cell.className = 'cal-day';

                const num = document.createElement('div');
                num.className = 'day-num';
                num.innerText = d;
                cell.appendChild(num);

                if (unavailableDays.has(d - 1)) {
                    cell.classList.add('rest-day');
                    const tag = document.createElement('div');
                    tag.className = 'shift-tag';
                    tag.innerText = '休み';
                    cell.appendChild(tag);
                } else if (shiftMap[d]) {
                    cell.classList.add('has-shift');
                    const tag = document.createElement('div');
                    tag.className = 'shift-tag';
                    tag.innerText = shiftMap[d];
                    cell.appendChild(tag);
                }

                grid.appendChild(cell);
            }
        }

        window.onload = () => {
            addJobRow({ job_id: 'job_a', name: 'カフェA', hourly_wage: 1200, hours_per_shift: 5, max_days_per_week: 3, priority: 4 });
            addJobRow({ job_id: 'job_b', name: '居酒屋B', hourly_wage: 1400, hours_per_shift: 5, max_days_per_week: 3, priority: 3 });
            renderHolidayPicker();
            calculateShifts();
        };
    </script>
</body>
</html>
    """


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)
