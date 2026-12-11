"""第 2 轮外审 7 项挂起问题的修复回归测试（2026-11-08 用户裁决全修）。

覆盖面（对应审查材料 R1-P1/A3/A4 编号）：
1. 帧序：手动模式 platform_failure 必须先于 end 帧到达消费端
2. 发射回滚：阻塞登记快照/恢复（「继续任务」上下文不丢）
3. 飞书照片三态：业务码 != 0 → None（不得误判「确认无照片」清烘焙旧值）
4. 猎聘会话面板：cookie 有效不反向抬升异常态；运行态走 CDP 实证
5. wave 停止：波次边界 + 单岗双层检查，skipped 口径独立计数
6. 批量停止登记：按 task_id 隔离，收尾不误清排队任务
7. executor 改写失败早退先入失败台账
"""
import asyncio
import json
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.tasks.state import task_queues

# ==========================================
# 1. 帧序：platform_failure 先于 end
# ==========================================

def test_failure_event_arrives_before_end_frame(monkeypatch):
    """外审 R1-P1（帧序）：手动模式（无 master）下 platform_failure 必须先于 end——
    原先 end 由各平台 finally 先入队，SSE 消费端读到 end 即断流，失败弹窗收不到"""
    from app.api.routes import crawlers

    monkeypatch.setattr("app.session.scrape_sessions.update_last_page", lambda *a, **k: None)

    async def _fake_send(text: str) -> bool:
        return True

    monkeypatch.setattr("app.automation.pipeline_report.send_pipeline_report", _fake_send)

    sub_id = "spider_boss_manual_frame_order"
    task_queues[sub_id] = asyncio.Queue()
    loop = asyncio.new_event_loop()
    try:
        async def _fail_round():
            return {"inserted": 0, "success": False, "fail_reason": "引擎崩溃帧序测试"}

        loop.run_until_complete(
            crawlers._run_and_track(
                _fail_round(), sub_id, "测试岗位", "广州", "15K-25K",
                "boss", 1, master_task_id=None,
            )
        )

        q = task_queues[sub_id]
        events = []
        while not q.empty():
            raw = q.get_nowait()
            if raw.startswith("data: "):
                events.append(json.loads(raw[len("data: "):].strip()))
        types = [e.get("type") for e in events]
        assert "platform_failure" in types, f"失败事件缺失: {types}"
        assert types[-1] == "end", f"end 帧必须是最后一个事件，实际: {types}"
        assert types.index("platform_failure") < types.index("end")
    finally:
        # 外审 R4-P2：全局 task_queues 与事件循环必须复原，防止污染同进程后续用例
        task_queues.pop(sub_id, None)
        loop.close()


# ==========================================
# 2. 阻塞登记快照/恢复
# ==========================================

def test_blocked_registrations_snapshot_restore_roundtrip():
    """外审 R1-P1：发射占坑回滚恢复「继续任务」上下文——快照→清空→还原必须保真"""
    from app.automation import pipeline_blocked as pbm

    pbm.reset_all()
    try:
        pbm.report_llm_failure("task_snapshot_A", kind="server", message="网关全灭")
        pbm.attach_scope("task_snapshot_A", min_rowid=42)

        snap = pbm.snapshot_registrations()
        assert pbm.get_blocked_state("task_snapshot_A") is not None

        pbm.reset_all()  # 模拟 create_pipeline_queue 的无条件清空
        assert pbm.get_blocked_state("task_snapshot_A") is None

        pbm.restore_registrations(snap)
        st = pbm.get_blocked_state("task_snapshot_A")
        assert st is not None and st.get("min_rowid") == 42, "恢复后 min_rowid 必须保真"
    finally:
        pbm.reset_all()


def test_restore_registrations_empty_snapshot_clears():
    from app.automation import pipeline_blocked as pbm

    pbm.reset_all()
    try:
        pbm.report_llm_failure("task_snapshot_B", kind="quota", message="x")
        pbm.restore_registrations(None)  # 空快照（占坑前本无登记）→ 全清
        assert pbm.get_blocked_state("task_snapshot_B") is None
    finally:
        pbm.reset_all()


# ==========================================
# 3. 飞书照片三态契约
# ==========================================

class _FakeFeishuResp:
    def __init__(self, body):
        self._body = body

    def raise_for_status(self):
        pass

    def json(self):
        return self._body


def test_resume_photo_business_error_returns_none(monkeypatch):
    """外审 R2-P1（A3）：飞书业务错误（HTTP 200 + code!=0）→ None（读取失败，
    保留烘焙旧值），绝不允许被误判成 ""（确认无照片）清掉照片"""
    from app.services import feishu_service as fs

    monkeypatch.setattr(fs, "get_tenant_access_token", lambda: "tok")
    err_body = {"code": 99991668, "msg": "RecordIdNotFound"}
    monkeypatch.setattr(fs, "safe_feishu_request", lambda *a, **k: _FakeFeishuResp(err_body))
    # record_id 分支与搜索分支都必须按「读取失败」处理
    assert fs.get_resume_photo_url("recX") is None
    assert fs.get_resume_photo_url("") is None


def test_resume_photo_confirmed_empty_returns_empty_string(monkeypatch):
    """记录存在且照片字段为空 → ""（确认无照片，调用方据此清除烘焙旧值）"""
    from app.services import feishu_service as fs

    monkeypatch.setattr(fs, "get_tenant_access_token", lambda: "tok")
    monkeypatch.setattr(
        fs, "safe_feishu_request",
        lambda *a, **k: _FakeFeishuResp({"code": 0, "data": {"record": {"fields": {}}}}),
    )
    assert fs.get_resume_photo_url("recY") == ""


def test_resume_photo_search_miss_returns_none(monkeypatch):
    """搜索未命中启用简历 → None（保守保留烘焙旧值，不据此清除）"""
    from app.services import feishu_service as fs

    monkeypatch.setattr(fs, "get_tenant_access_token", lambda: "tok")
    monkeypatch.setattr(
        fs, "safe_feishu_request",
        lambda *a, **k: _FakeFeishuResp({"code": 0, "data": {"items": []}}),
    )
    assert fs.get_resume_photo_url("") is None


# ==========================================
# 4. 猎聘会话面板
# ==========================================

def _patch_panel(monkeypatch, *, cdp_state: str, cookie_valid: bool, evidence: bool):
    """把 get_all_platform_sessions 的外部依赖全部钉住，只留猎聘分支的真实逻辑。"""
    from app.session import browser, health_checker

    fake_cfg = SimpleNamespace(
        port=9999, display_name="猎聘", legacy_cookie_file="/tmp/liepin_cookies.json",
        profile_dir="/tmp/liepin_profile", requires_login=False,
    )
    # get_all_platform_sessions 函数内 from .registry import PLATFORM_CONFIGS —— 补丁须打在源头模块
    import app.session.registry as registry
    monkeypatch.setattr(registry, "PLATFORM_CONFIGS",
                        {"boss": fake_cfg, "liepin": fake_cfg})
    monkeypatch.setattr(health_checker, "probe_port", lambda port, timeout=0.4: True)
    monkeypatch.setattr(
        health_checker, "check_session_via_cdp",
        lambda cfg: SimpleNamespace(state=SimpleNamespace(value=cdp_state), message="CDP 已连接"),
    )
    monkeypatch.setattr(health_checker, "is_liepin_cookie_file_valid", lambda path: cookie_valid)
    evidence_calls = []
    monkeypatch.setattr(
        health_checker, "check_liepin_login_evidence",
        lambda port, profile_dir=None: evidence_calls.append(port) or evidence,
    )
    return browser, evidence_calls


def test_liepin_panel_does_not_upgrade_cdp_abnormal_state(monkeypatch):
    """外审 R2-P1（A3）：cookie 文件有效但 CDP 已检出异常态——面板必须如实保留
    CDP 判定，绝不反向抬升 healthy（服务端踢下线而本地 expires 未到期场景）"""
    browser, _ = _patch_panel(monkeypatch, cdp_state="expired", cookie_valid=True, evidence=False)
    rows = browser.get_all_platform_sessions()
    liepin = next(r for r in rows if r["platform"] == "liepin")
    assert liepin["state"] == "expired", f"不得反向抬升，实际: {liepin}"
    assert "Cookie 凭证有效" in liepin["message"]


def test_liepin_panel_uses_cdp_evidence_when_cookie_file_invalid(monkeypatch):
    """外审 R2-P1（A3）：运行态无有效 Cookie 文件时必须走 CDP 内存实证——
    扫码新登录（未刷 WAL）不得再被离线 SQLite 读取误判 expired"""
    browser, evidence_calls = _patch_panel(monkeypatch, cdp_state="healthy", cookie_valid=False, evidence=True)
    rows = browser.get_all_platform_sessions()
    liepin = next(r for r in rows if r["platform"] == "liepin")
    assert evidence_calls, "必须调用 CDP 双模登录实证"
    assert liepin["state"] == "degraded", f"实证有效应为 degraded（待自愈），实际: {liepin}"
    assert "浏览器登录态有效" in liepin["message"]


# ==========================================
# 5. wave 停止（双层检查）
# ==========================================

_PREFETCH = {
    "recA": {"fields": {
        "公司名称": "优质AI科技", "岗位名称": "大模型架构师",
        "岗位详情": "负责大模型系统底层设计与 Agent 流水线开发，要求精通 Python 与 RAG 架构设计，具备丰富经验。" * 3,
        "薪资": "35-50K", "城市": "北京", "经验要求": "5-10年", "学历要求": "本科", "招聘平台": "BOSS直聘",
    }},
    "recC": {"fields": {
        "公司名称": "普通外包公司", "岗位名称": "初级测试员",
        "岗位详情": "负责业务手工点点点测试与基础用例编写，要求熟悉基础测试流程。" * 4,
        "薪资": "6-8K", "城市": "北京", "经验要求": "1-3年", "学历要求": "大专", "招聘平台": "BOSS直聘",
    }},
}


@pytest.mark.asyncio
async def test_wave_pipeline_stops_before_any_llm_call():
    """外审 R2-P1（A4）：启动前已受理停止——全部岗位计 skipped，零 LLM 调用"""
    from app.tasks.wave_pipeline import run_wave_evaluation_pipeline

    queue = asyncio.Queue()
    mock_eval = MagicMock()
    with patch("app.tasks.wave_pipeline.is_batch_stop_requested", return_value=True), \
         patch("app.tasks.wave_pipeline.evaluate_single_job", mock_eval):
        success, failed, skipped = await run_wave_evaluation_pipeline(
            job_ids=["boss-recA", "boss-recC"], task_id="wave-stop-before",
            resume_text="简历", preferences_text="偏好", queue=queue, prefetched=_PREFETCH,
        )
    assert (success, failed, skipped) == (0, 0, 2), "全部岗位应在 wave1 单岗检查处停止并计 skipped"
    mock_eval.assert_not_called()


@pytest.mark.asyncio
async def test_wave_pipeline_stops_after_first_job_and_skips_wave2():
    """外审 R2-P1（A4）：wave1 处理完首岗后停止——其余岗位计 skipped，
    波次边界拦截 Wave 2（深度画像零调用）"""
    from app.tasks.wave_pipeline import run_wave_evaluation_pipeline

    queue = asyncio.Queue()
    flag = {"stopped": False}

    def mock_eval_single(job_data, resume, intel, prefs, task_mode, pcb):
        flag["stopped"] = True  # 首岗评估后置停（模拟用户中途点停止）
        return {"success": True, "ai_score": 55, "grade": "C",
                "update_data": {}, "usage": {}, "rationales_text": ""}

    mock_eval = MagicMock(side_effect=mock_eval_single)
    mock_deep = MagicMock()

    with patch("app.tasks.wave_pipeline.is_batch_stop_requested",
               side_effect=lambda tid: flag["stopped"]), \
         patch("app.tasks.wave_pipeline.evaluate_single_job", mock_eval), \
         patch("app.tasks.wave_pipeline.update_feishu_record", return_value=True), \
         patch("app.tasks.wave_pipeline.deep_evaluate_resume", mock_deep):
        success, failed, skipped = await run_wave_evaluation_pipeline(
            job_ids=["boss-recA", "boss-recC"], task_id="wave-stop-mid",
            resume_text="简历", preferences_text="偏好", queue=queue, prefetched=_PREFETCH,
        )

    assert mock_eval.call_count == 1, "停止后不得再发起初评"
    assert (success, failed, skipped) == (1, 0, 1), "首岗照常归档，次岗计 skipped"
    mock_deep.assert_not_called(), "波次边界必须拦下 Wave 2"


# ==========================================
# 6. 批量停止登记按 task_id 隔离
# ==========================================

def test_batch_stop_registry_isolated_per_task():
    """外审 R2-P1（A4）：收尾任务 clear 自己绝不误清排队任务已受理的停止登记
    （旧版单一全局槽：前序 finally clear → 排队任务全速开跑）"""
    from app.tasks import state as ts

    ts.BATCH_STOP_REQUESTED.clear()
    try:
        ts.task_status["taskB_pending"] = {"status": "pending"}
        assert ts.request_batch_stop("taskB_pending") is True
        assert ts.is_batch_stop_requested("taskB_pending")

        # 另一任务 A 收尾只清自己——B 的停止登记必须幸存
        ts.BATCH_STOP_REQUESTED.add("taskA_running")
        ts.clear_batch_stop("taskA_running")
        assert ts.is_batch_stop_requested("taskB_pending"), "排队任务的停止登记被误清"
    finally:
        ts.clear_batch_stop()
        ts.task_status.pop("taskB_pending", None)


# ==========================================
# 7. executor 改写失败早退先入台账
# ==========================================

@pytest.mark.asyncio
async def test_rewrite_error_string_early_exit_records_ledger(monkeypatch):
    """外审 R2-P1（A4）：❌ 串早退必须先记失败台账再抛出（原先绕过，
    改写失败不进「执行失败」Tab）"""
    from app.services.delivery_ledger import STEP_RESUME_GREETING
    from app.tasks import executor as ex
    from ai_agents.engine_facade import RewriteResult

    recorded = []
    monkeypatch.setattr(ex, "record_delivery_failure",
                        lambda *a, **k: recorded.append({"args": a, "kwargs": k}))
    monkeypatch.setattr(
        ex,
        "process_resume_rewrite_detailed",
        lambda *a, **k: RewriteResult(
            markdown="❌ 简历定制失败：重试耗尽",
            error_reason="重试耗尽",
        ),
    )

    queue = asyncio.Queue()
    with pytest.raises(RuntimeError, match="AI 改写简历失败"):
        await ex._handle_rewrite("job_ledger_1", "rec1", "测试公司", "JD" * 30, {}, "简历", queue)

    assert len(recorded) == 1, "早退抛出前必须登记台账"
    call = recorded[0]["kwargs"]
    assert call.get("step") == STEP_RESUME_GREETING
    assert call.get("job_name") == "测试公司"
    assert recorded[0]["args"][0] == "job_ledger_1"


@pytest.mark.asyncio
async def test_rewrite_format_error_early_exit_records_ledger(monkeypatch):
    """外审 R2-P1（A4）：AI 返回格式异常（ValueError）早退同样先入台账"""
    from app.tasks import executor as ex

    recorded = []
    monkeypatch.setattr(ex, "record_delivery_failure",
                        lambda *a, **k: recorded.append({"args": a, "kwargs": k}))

    def _boom(*a, **k):
        raise ValueError("JSON 解析失败")

    monkeypatch.setattr(ex, "process_resume_rewrite_detailed", _boom)

    queue = asyncio.Queue()
    with pytest.raises(RuntimeError, match="AI 返回格式异常"):
        await ex._handle_rewrite("job_ledger_2", "rec2", "测试公司", "JD" * 30, {}, "简历", queue)

    assert len(recorded) == 1, "格式异常早退抛出前必须登记台账"
    assert "格式异常" in recorded[0]["kwargs"].get("error", "")


# ==========================================
# 8. R4 复审补强：真实并发路径的中途停止
# ==========================================

@pytest.mark.asyncio
async def test_wave_pipeline_mid_wave_stop_blocks_queued_jobs():
    """外审 R4-P1：波次运行中途置停——持槽岗位跑完，不新增 LLM 调用。

    确定性设计：5 岗 / sem=5 全部持槽；第 5 次调用入口处置停（此时 5 个
    sem 内复检均已通过），验证已过检查点的岗位不受影响。
    """
    from app.tasks.wave_pipeline import run_wave_evaluation_pipeline

    queue = asyncio.Queue()
    flag = {"stopped": False}
    call_count = {"n": 0}

    prefetch = {}
    for i in range(5):
        prefetch[f"rec{i}"] = {"fields": {
            "公司名称": f"测试公司{i}", "岗位名称": "工程师",
            "岗位详情": "负责业务系统开发与测试，要求熟悉 Python 与基础工程实践，具备一定经验。" * 3,
            "薪资": "15-25K", "城市": "北京", "经验要求": "3-5年", "学历要求": "本科", "招聘平台": "BOSS直聘",
        }}

    # 外审 R5-P2：Barrier(action=翻转标志) 严格确定性——5 线程全部到齐后
    # 先在 action 里翻转标志再统一放行（此时 5 个 sem 复检均已通过）
    barrier = threading.Barrier(5, action=lambda: flag.__setitem__("stopped", True))

    def _slow_eval(job_data, resume, intel, prefs, task_mode, pcb):
        call_count["n"] += 1
        barrier.wait(timeout=10)
        return {"success": True, "ai_score": 55, "grade": "C",
                "update_data": {}, "usage": {}, "rationales_text": ""}

    with patch("app.tasks.wave_pipeline.is_batch_stop_requested",
               side_effect=lambda tid: flag["stopped"]), \
         patch("app.tasks.wave_pipeline.evaluate_single_job", side_effect=_slow_eval), \
         patch("app.tasks.wave_pipeline.research_company_serper", AsyncMock(return_value="公司前景优良")), \
         patch("app.tasks.wave_pipeline.warmup_eval_cache", return_value={"success": True}), \
         patch("app.tasks.wave_pipeline.update_feishu_record", return_value=True):
        success, failed, skipped = await run_wave_evaluation_pipeline(
            job_ids=[f"boss-rec{i}" for i in range(5)], task_id="wave-mid-stop",
            resume_text="简历", preferences_text="偏好", queue=queue, prefetched=prefetch,
        )

    assert call_count["n"] == 5, "5 岗全部在置停前持槽并通过复检"
    assert (success, failed, skipped) == (5, 0, 0)


@pytest.mark.asyncio
async def test_wave_pipeline_sem_inner_check_blocks_queued_jobs():
    """外审 R4-P1（核心回归）：岗位数 > 信号量容量——置停后排队岗位必须在
    sem 内复检处被拦下，不再发起 LLM 调用（旧实现全部穿透）。

    确定性设计：8 岗 / sem=5 → 前 5 岗持槽开评，第 5 岗入口处置停；
    后 3 岗排队等槽，拿到槽后 sem 内复检命中停止 → skipped。
    """
    from app.tasks.wave_pipeline import run_wave_evaluation_pipeline

    queue = asyncio.Queue()
    flag = {"stopped": False}
    call_count = {"n": 0}
    N_JOBS, SEM = 8, 5

    prefetch = {}
    for i in range(N_JOBS):
        prefetch[f"rec{i}"] = {"fields": {
            "公司名称": f"测试公司{i}", "岗位名称": "工程师",
            "岗位详情": "负责业务系统开发与测试，要求熟悉 Python 与基础工程实践，具备一定经验。" * 3,
            "薪资": "15-25K", "城市": "北京", "经验要求": "3-5年", "学历要求": "本科", "招聘平台": "BOSS直聘",
        }}

    # 外审 R5-P2：Barrier(action=翻转标志)——5 个持槽线程全部越过 sem 复检并到齐
    # 后才翻转标志再放行；后 3 岗随后拿槽必命中停止（严格确定性，无 sleep 时序依赖）
    barrier = threading.Barrier(SEM, action=lambda: flag.__setitem__("stopped", True))

    def _slow_eval(job_data, resume, intel, prefs, task_mode, pcb):
        call_count["n"] += 1
        barrier.wait(timeout=10)
        return {"success": True, "ai_score": 55, "grade": "C",
                "update_data": {}, "usage": {}, "rationales_text": ""}

    with patch("app.tasks.wave_pipeline.is_batch_stop_requested",
               side_effect=lambda tid: flag["stopped"]), \
         patch("app.tasks.wave_pipeline.evaluate_single_job", side_effect=_slow_eval), \
         patch("app.tasks.wave_pipeline.research_company_serper", AsyncMock(return_value="公司前景优良")), \
         patch("app.tasks.wave_pipeline.warmup_eval_cache", return_value={"success": True}), \
         patch("app.tasks.wave_pipeline.update_feishu_record", return_value=True):
        success, failed, skipped = await run_wave_evaluation_pipeline(
            job_ids=[f"boss-rec{i}" for i in range(N_JOBS)], task_id="wave-sem-queue-stop",
            resume_text="简历", preferences_text="偏好", queue=queue, prefetched=prefetch,
        )

    assert call_count["n"] == SEM, f"持槽岗位跑完（{call_count['n']}），排队岗位必须被 sem 内复检拦下"
    assert (success, failed, skipped) == (SEM, 0, N_JOBS - SEM)


def test_batch_process_409_blocks_pending_window(client):
    """外审 R4-P1：pending 占坑窗口内并发 POST 必须被 409 拦下
    （旧实现 is_processing 与 lock 均为 False，BackgroundTasks 窗口穿透）"""
    from app.tasks.state import GLOBAL_TASK_STATE

    GLOBAL_TASK_STATE["pending_task_id"] = "task_pending_window_test"
    try:
        resp = client.post("/api/tasks/batch-process",
                           json={"task_type": "evaluate", "job_ids": ["recX"]})
        assert resp.status_code == 409, f"pending 窗口必须 409: {resp.status_code} {resp.text}"
    finally:
        GLOBAL_TASK_STATE["pending_task_id"] = None
