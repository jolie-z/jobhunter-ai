import asyncio
import json
import logging
import os
import re
from typing import Any, NotRequired, TypedDict

from langchain_core.messages import BaseMessage
from langgraph.graph import END, StateGraph

# 从现有模块复用核心评估逻辑
from ai_agents.ai_evaluator import evaluate_single_job
from ai_agents.ai_scorer import deep_evaluate_resume
from ai_agents.engine_facade import process_greeting_generation, process_resume_rewrite
from app.automation import platform_mutex
from app.automation.db import get_autopilot_config

# 引入我们刚才封装的 MCP / LangChain Tools
from app.automation.tools import (
    deliver_51job_job,
    deliver_boss_job,
    deliver_liepin_job,
    deliver_zhilian_job,
    update_feishu_status,
)
from app.core.feishu_utils import (
    extract_feishu_text,
    grade_meets_threshold,
    is_custom_record,
)
from app.core.utils import is_valid_greeting, sanitize_filename
from app.services.feishu_service import extract_record_id
from app.session.registry import platform_display_to_key

logger = logging.getLogger(__name__)

# ==========================================
# 1. 定义状态 Schema (State)
# ==========================================
class JobApplicationState(TypedDict):
    """流水线中流转的全局状态"""

    # -- 基础输入信息 --
    job_id: str
    record_id: str
    platform: str
    company_name: str
    job_name: str
    jd_text: str
    salary: str
    city: str
    experience: str
    education: str
    job_url: str

    # 简历与偏好 (静态上下文)
    resume_text: str
    mass_resume_text: str # 海投简历（C-F 级打招呼语素材；未配置时由编排器回退为 resume_text）
    preferences_text: str
    company_intel: str

    # 飞书的完整 fields 数据 (包含链接、附件 token 等投递所需的物料)
    feishu_fields: dict[str, Any]

    # -- AI 处理过程产生的数据 --
    ai_score: float
    score: float
    grade: str # A, B, C 等
    diagnosis_dict: dict[str, Any] # 初评结果（8 维评分 + update_data）
    deep_diagnosis: NotRequired[dict[str, Any]] # 深度画像（英文键，deep_eval_node 产出，供改写/话术消费）
    deep_eval_completed: NotRequired[bool] # 深评节点是否已执行完（含失败兜底），供断点恢复判断阶段

    final_markdown: str # 改写后的简历
    greeting: str # 打招呼语

    # -- 流转控制 --
    status: str # 当前跟进状态
    messages: list[BaseMessage] # (可选) 记录 agent 的对话历史
    error: str | None
    stop_at_review: bool # 定时链路置 True：一律停在人工审批断点，投递交给 T2 海投/T3 精投定时发射
    pipeline_task_id: str # 本轮链路 ID（评估节点用它广播 排队中/打分中 子状态）
    # 手动单岗重试可覆盖投递预检的登录等待窗口（None 用默认 300s）；仅直投轨传入，
    # 显式声明避免裸字符串 key 拼写漂移导致参数静默失效。
    preflight_wait_s: NotRequired[int | None]


# ==========================================
# 1.5 评估并发闸门：同时发起的初评 LLM 请求数受 eval_concurrency 约束
# ==========================================
_eval_semaphore: asyncio.Semaphore | None = None


def _get_eval_semaphore() -> asyncio.Semaphore:
    """惰性创建全局评估信号量（大小取 autopilot 配置 eval_concurrency，默认 5）。"""
    global _eval_semaphore
    if _eval_semaphore is None:
        try:
            n = int(get_autopilot_config().get("eval_concurrency") or 5)
        except Exception:
            n = 5
        _eval_semaphore = asyncio.Semaphore(max(1, min(50, n)))
        logger.info(f"🚦 [LangGraph] 评估并发闸门初始化：最多 {max(1, min(50, n))} 个初评 LLM 请求同时进行")
    return _eval_semaphore


def reset_eval_semaphore():
    """配置面板修改 eval_concurrency 后调用：下一批评估按新值生效（在途的仍用旧闸门收尾）。"""
    global _eval_semaphore
    _eval_semaphore = None


# ==========================================
# 2. 编写节点函数 (Nodes)
# ==========================================

async def evaluate_node(state: JobApplicationState) -> dict[str, Any]:
    """
    大脑：AI 初评节点（只做 8 维初评）。
    复用原有的 evaluate_single_job，但强制 task_mode="eval_only"：
    深评（deep_eval_node）、简历改写与打招呼语（rewrite_node）各自是独立节点。
    否则 auto 模式会在本节点内联跑完深评+改写+话术，随后 rewrite_node 又把改写+话术
    重做一遍，同一岗位的这几段 LLM 成本翻倍。

    评估并发闸门：同时打到 LLM 的初评请求受 eval_concurrency 信号量约束——
    闸门忙时岗位广播「排队中」，拿到槽位后才广播「打分中」并真正发起请求。
    后续节点（深评/改写/话术/投递）不受此闸门限制，各岗位依然全并行推进。
    """
    logger.info(f"🧠 [LangGraph] 开始执行 evaluate_node 评估: {state['company_name']} - {state['job_name']}")

    job_data = {
        "record_id": state["record_id"],
        "platform": state["platform"],
        "company": state["company_name"],
        "job_title": state["job_name"],
        "jd_text": state["jd_text"],
        "salary": state["salary"],
        "city": state["city"],
        "experience": state["experience"],
        "education": state["education"],
    }

    sem = _get_eval_semaphore()
    pipeline_task_id = state.get("pipeline_task_id") or ""
    loop = asyncio.get_running_loop()

    async def _emit_eval_job(sub_status: str, node: str = "evaluate_node",
                             deep_eval_done: bool = False,
                             grade: str | None = None,
                             score: float | None = None):
        if not pipeline_task_id:
            return
        try:
            from app.automation import pipeline_broadcast as _pb
            extra: dict[str, Any] = {}
            if deep_eval_done:
                extra["deep_eval_done"] = True
            if grade:
                extra["grade"] = grade
            if score is not None:
                extra["score"] = score
            await _pb.emit_job(
                pipeline_task_id,
                job_id=state.get("record_id") or state.get("job_id", ""),
                job_name=state.get("job_name", ""),
                node=node,
                status="running",
                sub_status=sub_status,
                platform=state.get("platform", ""),
                company_name=state.get("company_name", ""),
                job_url=state.get("job_url", ""),
                salary=state.get("salary", ""),
                city=state.get("city", ""),
                education=state.get("education", ""),
                experience=state.get("experience", ""),
                raw_job_id=state.get("raw_job_id", ""),
                **extra,
            )
        except Exception as e:
            logger.warning(f"⚠️ [evaluate_node] job 事件广播失败（不阻断评估）: {e}")

    async def _emit_sub(sub_status: str):
        await _emit_eval_job(sub_status, "evaluate_node")

    def _progress_callback(info: dict):
        """evaluate_single_job 在线程池里执行，进度回调必须跨线程调度回事件循环。

        深评（以及其后的内联改写/话术预热）都发生在 evaluate_node 内部。若不广播
        deep_eval_node 子阶段，前端整段时间只能显示「AI初步评估打分中」，深度评估
        阶段永远不会点亮；这里只切节点，不切全局 stage，避免并发岗位互相覆盖。
        """
        if not pipeline_task_id:
            return
        phase = str((info or {}).get("phase") or "")
        if phase == "deep_eval_start":
            node, sub_status = "deep_eval_node", "deep_eval"
        elif phase in ("rewrite_start", "greeting_start"):
            # 内联改写/话术预热仍发生在 evaluate_node 内部，但它确实是「改写」工作。
            # 用 rewrite_node 表达，深评运行数归零、改写运行数 +1；图随后进入真正的
            # rewrite_node 时会有一次极短的 evaluate done 过渡，属可接受范围。
            node, sub_status = "rewrite_node", "rewriting"
        else:
            node, sub_status = "evaluate_node", "ai_eval"
        try:
            # rewrite_start/greeting_start 说明深评已经结束：带上 deep_eval_done 标记，
            # 前端跨事件保留，避免深评完成态被后续 rewrite running 事件抹掉。
            # grade/score 让卡片在深评一开始就能显示评级与分数，AI 初评分子也同步 +1。
            asyncio.run_coroutine_threadsafe(
                _emit_eval_job(
                    sub_status,
                    node,
                    deep_eval_done=phase in ("rewrite_start", "greeting_start"),
                    grade=(info or {}).get("grade"),
                    score=(info or {}).get("score"),
                ),
                loop,
            )
        except Exception as e:
            logger.warning(f"⚠️ [evaluate_node] progress_callback 跨线程调度失败（不阻断评估）: {e}")

    if sem.locked():
        await _emit_sub("ai_eval_queued")
    async with sem:
        await _emit_sub("ai_eval")
        # 调用原有的评估逻辑（同步阻塞函数，丢到线程池避免卡死事件循环）。
        # eval_only：只跑 8 维初评；高分轨的深评/改写/话术由后续独立节点各自执行一次。
        result = await asyncio.to_thread(
            evaluate_single_job,
            job_data,
            state["resume_text"],
            state["company_intel"],
            state["preferences_text"],
            task_mode="eval_only",
            progress_callback=_progress_callback,
        )

    if not result.get("success"):
        logger.error(f"⚠️ [LangGraph] 初评失败: {result.get('error')}")
        # 评估失败（如 8维JSON解析失败）也要可见可救：跟进状态写「AI评估失败」+
        # 登记失败台账（step=AI初步评估，job_id 尽量用 raw_<rowid>——前端执行失败
        # tab 的重试按钮对 raw 分支会整条重跑 evaluate_node 并回写飞书）
        eval_update = result.get("update_data") or {}
        if eval_update:
            try:
                await update_feishu_status.ainvoke({
                    "record_id": state["record_id"],
                    "updates": eval_update,
                })
            except Exception as wb_err:
                logger.warning(f"⚠️ [LangGraph] 评估失败态回写飞书失败: {wb_err}")
        raw_job_id = await _resolve_raw_job_id(state)
        try:
            from app.automation import run_snapshot as _rs
            from app.core.feishu_utils import FOLLOW_STATUS_EVAL_FAILED
            _rs.record_delivery_failure(
                raw_job_id or str(state.get("record_id") or ""),
                error=str(result.get("error") or "评估失败")[:200],
                step="AI初步评估",
                company=state.get("company_name", ""),
                job_name=state.get("job_name", ""),
                platform=state.get("platform", ""),
                job_url=state.get("job_url", ""),
                grade="",
            )
        except Exception as reg_err:
            logger.warning(f"⚠️ [LangGraph] 评估失败登记台账异常: {reg_err}")
        return {
            "error": result.get("error"),
            "status": FOLLOW_STATUS_EVAL_FAILED,
            "parse_failed": bool(result.get("parse_failed")),
            "grade": "",
        }

    # 将初评结果回写飞书 (使用 Tool)
    await update_feishu_status.ainvoke({
        "record_id": state["record_id"],
        "updates": result["update_data"]
    })

    raw_score = result.get("ai_score", 0)
    intel = result.get("company_intel") or state.get("company_intel", "")
    return {
        "ai_score": raw_score,
        "score": raw_score,
        "grade": result.get("grade", ""),  # 缺失即空串：折算成 C 会被海投轨当真实评级自动投出
        "status": result.get("status", "待人工评估"),
        "diagnosis_dict": result["update_data"],
        "company_intel": intel,
    }


async def _resolve_raw_job_id(state: JobApplicationState) -> str:
    """按 record_id/job_link 反查本地台账 rowid，返回 raw_<rowid>（查不到返回空串）。

    执行失败 tab 的重试按钮对 raw_ 前缀走整条重评链路——评估失败的岗位必须以
    raw_ 形态登记台账才能被一键重评（rec_ 前缀的重试语义是重投，不对症）。
    """
    record_id = str(state.get("record_id") or "")
    job_url = str(state.get("job_url") or "")
    if not record_id and not job_url:
        return ""
    def _lookup():
        import sqlite3

        from app.automation.scrape_runner import _get_raw_db_path
        try:
            with sqlite3.connect(_get_raw_db_path()) as conn:
                row = conn.execute(
                    "SELECT rowid FROM raw_jobs WHERE (feishu_record_id = ? AND feishu_record_id != '') OR (? != '' AND job_link = ?) LIMIT 1",
                    (record_id, job_url, job_url),
                ).fetchone()
                return row[0] if row else None
        except Exception:
            return None
    rowid = await asyncio.to_thread(_lookup)
    return f"raw_{rowid}" if rowid else ""


async def _emit_node_running(state: JobApplicationState, node_name: str, sub_status: str):
    """实时广播岗位进入具体子阶段的运行态（供导轨和卡片呈现秒级流转）"""
    pipeline_task_id = state.get("pipeline_task_id") or ""
    if not pipeline_task_id:
        return
    try:
        from app.automation import pipeline_broadcast as _pb
        score_val = state.get("score")
        if score_val is None:
            score_val = state.get("ai_score")
        await _pb.emit_job(
            pipeline_task_id,
            job_id=state.get("record_id") or state.get("job_id", ""),
            job_name=state.get("job_name", ""),
            node=node_name,
            status="running",
            sub_status=sub_status,
            platform=state.get("platform", ""),
            company_name=state.get("company_name", ""),
            job_url=state.get("job_url", ""),
            salary=state.get("salary", ""),
            city=state.get("city", ""),
            education=state.get("education", ""),
            experience=state.get("experience", ""),
            raw_job_id=state.get("raw_job_id", ""),
            grade=state.get("grade", ""),
            score=score_val,
        )
    except Exception:
        pass


def _build_full_jd_info(state: JobApplicationState) -> str:
    """组装深评/改写/话术共用的全景 JD 上下文（与 evaluate_single_job 内口径一致）。"""
    return (
        f"【岗位基本信息】\n"
        f"薪资范围: {state.get('salary') or '未知'} | 工作城市: {state.get('city') or '未知'} | "
        f"经验要求: {state.get('experience') or '未知'} | 学历要求: {state.get('education') or '未知'}\n\n"
        f"【岗位详情】\n{state.get('jd_text', '')}"
    )


# 飞书列名 → 深度画像英文键（与 wave_pipeline / executor 的回写口径保持一致）
_DEEP_EVAL_FIELD_MAP = {
    "理想画像与能力信号": "dream_picture",
    "核心能力词典": "ats_ability_analysis",
    "简历逐行审计": "resume_audit",
    "高杠杆匹配点": "strong_fit_assessment",
    "致命硬伤与毒点": "risk_red_flags",
    "破局行动计划": "deep_action_plan",
}

# deep_evaluate_resume 失败时返回的兜底文本；绝不能当真实诊断回写或传给改写
_DEEP_EVAL_FAILURE_MARKER = "深度评估失败"


def _sanitize_deep_result(deep_result: dict | None) -> dict[str, Any]:
    """剔除空值与失败兜底标记，避免把「深度评估失败」当诊断消费，或反向清空飞书已有字段。"""
    cleaned: dict[str, Any] = {}
    for key, value in (deep_result or {}).items():
        if isinstance(value, str):
            text = value.strip()
            if text and text != _DEEP_EVAL_FAILURE_MARKER:
                cleaned[key] = text
        elif value:
            cleaned[key] = value
    return cleaned


async def deep_eval_node(state: JobApplicationState) -> dict[str, Any]:
    """
    深评：高分轨唯一一次深度画像调用。
    初评节点已改为 eval_only，本节点产出英文键诊断（deep_diagnosis）并回写飞书，
    后续 rewrite_node 只消费该结果，不再重复调用 deep_evaluate_resume。
    """
    logger.info(f"🔬 [LangGraph] 开始深度画像: {state['company_name']} - {state['job_name']}")
    await _emit_node_running(state, "deep_eval_node", "deep_eval")

    # 与初评共用同一并发闸门：保持旧链路「初评+深评」受 eval_concurrency 约束的上限，
    # 拆节点后不会让高分轨岗位无界并发打深评。
    sem = _get_eval_semaphore()
    if sem.locked():
        logger.info("🚦 [deep_eval_node] 评估闸门繁忙，深度画像排队等待...")
    async with sem:
        raw_deep_result, usage = await asyncio.to_thread(
            deep_evaluate_resume,
            state["resume_text"],
            _build_full_jd_info(state),
            state.get("diagnosis_dict") or {},
        )

    deep_result = _sanitize_deep_result(raw_deep_result)
    updates = {
        feishu_field: deep_result[deep_key].strip()
        for feishu_field, deep_key in _DEEP_EVAL_FIELD_MAP.items()
        if isinstance(deep_result.get(deep_key), str) and deep_result[deep_key].strip()
    }
    pt = int((usage or {}).get("prompt_tokens", 0) or 0)
    ct = int((usage or {}).get("completion_tokens", 0) or 0)

    if not updates:
        # 失败兜底：不覆盖飞书已有深评字段，也不把无效诊断传给 rewrite_node；
        # rewrite_node 检测到空 deep_diagnosis 会回退初评 diagnosis_dict。
        logger.error(
            f"❌ [deep_eval_node] 岗位 {state.get('record_id')} 深度画像未产出有效内容"
            f"（LLM 失败或解析失败），保留飞书原字段并回退初评诊断继续改写（提示 {pt} / 补全 {ct}）"
        )
        return {"deep_diagnosis": {}, "deep_eval_completed": True}

    await update_feishu_status.ainvoke({
        "record_id": state["record_id"],
        "updates": updates,
    })

    logger.info(f"🔬 [deep_eval_node] 岗位 {state.get('record_id')} 深度画像完成: 提示 {pt} / 补全 {ct}")
    return {"deep_diagnosis": deep_result, "deep_eval_completed": True}


async def rewrite_node(state: JobApplicationState) -> dict[str, Any]:
    """
    大脑：AI 深度改写节点 (针对 A/B 级)。
    只消费 deep_eval_node 产出的诊断，执行「简历改写 + 打招呼语」两次调用；
    不再自行深评（旧版 evaluate_node 内联深评+改写+话术，本节点又把改写+话术重做一遍，成本翻倍）。
    """
    logger.info("🧠 [LangGraph] 触发高潜简历深度改写 (rewrite_node)...")
    await _emit_node_running(state, "rewrite_node", "rewriting")

    jd_text = _build_full_jd_info(state)
    resume_text = state["resume_text"]
    job_name = state["job_name"]
    # 正常链路消费 deep_eval_node 的英文键诊断；旧 checkpoint / 直接调用没有该字段时
    # 回退到初评 update_data（保持旧行为），但绝不在这里补跑一次深评。
    deep_diagnosis = state.get("deep_diagnosis") or {}
    if not deep_diagnosis:
        logger.warning("⚠️ [rewrite_node] 未找到 deep_diagnosis，回退使用初评数据（旧 checkpoint 兼容路径）")
        deep_diagnosis = state.get("diagnosis_dict") or {}

    # 1. 生成定制简历 (复用原有的 process_resume_rewrite，同步阻塞→线程池)
    print("   [Workflow] 开始改写简历...")
    md_resume, rewrite_usage = await asyncio.to_thread(
        process_resume_rewrite,
        jd_text=jd_text,
        diagnosis_dict=deep_diagnosis,
        job_name=job_name,
        rewrite_mode="skill",
        original_resume_override=resume_text,
    )

    # 2. 生成打招呼语（同步阻塞→线程池）
    await _emit_node_running(state, "greeting_node", "greeting")
    greeting, greeting_usage = await asyncio.to_thread(
        process_greeting_generation, jd_text, deep_diagnosis, resume_text, job_name
    )
    if not is_valid_greeting(greeting):
        # 🚫 生成失败时引擎会返回「❌ AI 服务未配置」这类错误文本，严禁当欢迎语写进飞书发给 HR
        logger.error(f"❌ [rewrite_node] 定制打招呼语生成失败（非法内容已置空拦截）: {str(greeting)[:80]}")
        greeting = ""

    rw_pt = int((rewrite_usage or {}).get("prompt_tokens", 0) or 0) + int((greeting_usage or {}).get("prompt_tokens", 0) or 0)
    rw_ct = int((rewrite_usage or {}).get("completion_tokens", 0) or 0) + int((greeting_usage or {}).get("completion_tokens", 0) or 0)
    logger.info(f"✍️ [rewrite_node] 岗位 {state.get('record_id')} 简历改写+打招呼语完成: 提示 {rw_pt} / 补全 {rw_ct}")

    # 3. 智能物料处理：判定官方 Skill 还是自定义 Skill
    config = get_autopilot_config()
    skill_id = config.get("rewrite_skill_id") or ""
    official_skill_ids = {"official", "default", "resume_rewrite"}
    is_custom_skill = bool(skill_id and skill_id not in official_skill_ids)

    # 🌟 方案 A：「AI改写JSON」字段统一存结构化 V2 JSON（前端面板/PDF渲染/聊天交付三端直读），
    # markdown 仅作中间产物；解析失败时降级存 markdown 原文（下游均有 markdown 兼容解析）
    rewrite_v2 = None
    if md_resume and not md_resume.lstrip().startswith("❌"):
        try:
            from ai_agents.markdown_to_json import (
                parse_markdown_to_json,
                preserve_resume_module_order,
            )
            rewrite_v2 = await asyncio.to_thread(parse_markdown_to_json, md_resume)
            rewrite_v2 = preserve_resume_module_order(rewrite_v2, resume_text)
            # 🌟 核心缝合：如果解析出的 V2 简历缺少 personalInfo，从飞书基准启用简历库拉取并缝合
            if rewrite_v2 and (not rewrite_v2.get("personalInfo") or not rewrite_v2.get("personalInfo", {}).get("name")):
                try:
                    from app.core.config import settings
                    from app.core.feishu_client import feishu_client
                    from app.services.feishu_service import get_active_resume_record_id
                    active_rid = await asyncio.to_thread(get_active_resume_record_id)
                    if active_rid:
                        active_rec = await feishu_client.get_record(settings.FEISHU_TABLE_ID_RESUMES, active_rid)
                        if active_rec:
                            raw_struct = active_rec.get("fields", {}).get("结构化数据", "")
                            if isinstance(raw_struct, list):
                                raw_struct = "".join([x.get("text", "") for x in raw_struct])
                            if raw_struct:
                                active_dict = json.loads(raw_struct)
                                rewrite_v2["personalInfo"] = active_dict.get("personalInfo", {})
                                if not rewrite_v2.get("education"):
                                    rewrite_v2["education"] = active_dict.get("education", [])
                except Exception as stitch_err:
                    logger.warning(f"[rewrite_node] 缝合基准个人信息异常: {stitch_err}")
        except Exception as parse_err:
            logger.warning(f"[rewrite_node] markdown→V2 解析失败，字段降级存 markdown 原文: {parse_err}")

    updates: dict[str, Any] = {
        "AI改写JSON": json.dumps(rewrite_v2, ensure_ascii=False) if rewrite_v2 is not None else md_resume,
        "打招呼语": greeting,
        "跟进状态": "简历人工复核" # 重点：状态标记为需复核
    }

    if rewrite_v2 is not None:
        try:
            from app.services.redis_service import redis_service
            raw_rid = state.get("record_id") or state.get("job_id") or ""
            clean_job_id = extract_record_id(raw_rid)
            if clean_job_id:
                await redis_service.set(f"cache:resume_ast:job:{clean_job_id}", rewrite_v2, expire_seconds=3600)
                logger.info(f"⚡ [rewrite_node] 已预热岗位简历 AST 缓存: clean_job_id={clean_job_id}")
        except Exception as cache_err:
            logger.debug(f"[rewrite_node] 预热简历 AST 缓存失败 (非致命): {cache_err}")

    # 官方标准 Skill：自动解析并渲染专属定制 PDF 与长图并挂载到飞书
    # 自定义多产物 Skill：清空 PDF 备份与图片保存，杜绝通用简历偷梁换柱，引导用户在定制面板确认生成
    if not is_custom_skill and rewrite_v2 is not None:
        try:
            from app.automation.materials import _render_custom_resume_materials
            from app.core.config import settings
            from app.core.feishu_client import feishu_client
            from app.services.feishu_service import get_active_resume_record_id

            parsed_json = rewrite_v2  # 复用上方已解析的 V2 结构，避免二次 LLM 解析

            # 补齐底料里的个人隐私数据 (姓名、电话、邮箱、城市)
            active_rid = await asyncio.to_thread(get_active_resume_record_id)
            if active_rid:
                rec = await feishu_client.get_record(settings.FEISHU_TABLE_ID_RESUMES, active_rid)
                if rec:
                    raw_s = rec.get("fields", {}).get("结构化数据", "")
                    if isinstance(raw_s, list):
                        raw_s = "".join([x.get("text", "") for x in raw_s])
                    if raw_s:
                        try:
                            orig_json = json.loads(raw_s)
                            if orig_json.get("personalInfo"):
                                if "personalInfo" not in parsed_json:
                                    parsed_json["personalInfo"] = {}
                                # 照片不随缝合继承：基准 personalInfo.avatar_url 是
                                # 首次上传后烘焙的历史快照，先剔除再合并；parsed_json
                                # 自身的烘焙值必须保留——它是照片读取失败（None）时
                                # 唯一兜底，剔除时机由 _render_custom_resume_materials
                                # 的 apply_resume_photo 在读取成功后统一处置
                                from app.strategy.avatar_injection import (
                                    strip_baked_avatar,
                                )

                                strip_baked_avatar(orig_json)
                                parsed_json["personalInfo"].update(orig_json["personalInfo"])
                        except Exception:
                            pass

            company = (state.get("company_name") or "").strip()
            job_title = (state.get("job_name") or "").strip()
            dynamic_raw = f"{company}_{job_title}".strip("_") if (company or job_title) else "专属定制简历"
            cleaned_name = sanitize_filename(dynamic_raw, "专属定制简历")

            # 物料简历模板（改写规则面板配置）：classic 黑白 / color_v1 商务蓝 / color_v2 极客高密。
            # 海投物料渲染在 materials 内部同源读取同一配置，双轨模板口径一致
            from app.automation.materials import get_configured_material_skin
            material_skin = get_configured_material_skin()

            mats = await _render_custom_resume_materials(parsed_json, cleaned_name, skin=material_skin)
            if mats:
                updates["PDF备份"] = [{"file_token": mats["pdf_token"], "name": f"{mats['name']}.pdf"}]
                updates["图片保存"] = [{"file_token": mats["img_token"], "name": f"{mats['name']}-长图.jpg"}]
                state["feishu_fields"]["PDF备份"] = updates["PDF备份"]
                state["feishu_fields"]["图片保存"] = updates["图片保存"]
                logger.info(f"📄 [rewrite_node] 官方Skill定制简历已自动渲染为 PDF/长图并挂载: {cleaned_name}.pdf")
            else:
                updates["PDF备份"] = []
                updates["图片保存"] = []
                state["feishu_fields"]["PDF备份"] = []
                state["feishu_fields"]["图片保存"] = []
        except Exception as e:
            logger.warning(f"⚠️ [rewrite_node] 定制简历自动渲染异常: {e}")
            updates["PDF备份"] = []
            updates["图片保存"] = []
            state["feishu_fields"]["PDF备份"] = []
            state["feishu_fields"]["图片保存"] = []
    else:
        # 自定义 Skill：清空旧物料
        updates["PDF备份"] = []
        updates["图片保存"] = []
        state["feishu_fields"]["PDF备份"] = []
        state["feishu_fields"]["图片保存"] = []
        logger.info(f"📂 [rewrite_node] 使用自定义技能 ({skill_id})，已作废清空通用旧物料，等待用户在定制面板确认生成")

    # 同步到飞书
    await update_feishu_status.ainvoke({
        "record_id": state["record_id"],
        "updates": updates
    })

    logger.info("✅ [LangGraph] 深度改写完成，请求老板审批！")
    return {
        "final_markdown": md_resume,
        "greeting": greeting,
        "status": "简历人工复核"
    }


async def quick_greeting_node(state: JobApplicationState) -> dict[str, Any]:
    """
    对 C/B 级岗位装配海投通用打招呼语，准备直接投递。
    只认人工配置的「海投通用打招呼语」：为空时直接挂回「海投人工复核」，
    🚫 禁止 LLM 现场编造通用话术（无人工把关即自动投出，HR 会收到 AI 临时瞎编内容）。
    """
    logger.info("⚡ [LangGraph] C/B 级，装配通用话术 (quick_greeting_node)...")
    await _emit_node_running(state, "quick_greeting_node", "greeting")

    config = get_autopilot_config()
    greeting = (config.get("mass_apply_greeting") or "").strip()
    if not is_valid_greeting(greeting):
        logger.error("⛔ [LangGraph] 未配置有效的「海投通用打招呼语」，岗位转「海投人工复核」，禁止现场生成通用话术")
        try:
            await update_feishu_status.ainvoke({
                "record_id": state["record_id"],
                "updates": {"跟进状态": "海投人工复核"}
            })
        except Exception as e:
            logger.warning(f"⚠️ [quick_greeting_node] 回写复核门牌异常: {e}")
        return {"greeting": "", "status": "海投人工复核"}

    logger.info("💬 [LangGraph] 使用配置的海投打招呼语，跳过现场生成")

    # 门牌跟随安检结果预写：过闸才挂「待投递」；过不了挂「海投人工复核」等老板审。
    # 否则断点等待期间岗位带着「待投递」门牌，会被每日定时发射波次当作已放行岗位误捞投出。
    gate_ok, gate_reason = evaluate_delivery_gate(state)
    if not gate_ok:
        logger.info(f"🛑 [LangGraph] {state.get('job_name')} 预检未过投递安检（{gate_reason}），预写「海投人工复核」等待老板审批")
    f_fields = state.get("feishu_fields", {})
    existing_greeting = extract_feishu_text(f_fields.get("打招呼语", "")).strip()
    effective_greeting = existing_greeting or greeting
    platform_raw = (state.get("platform") or extract_feishu_text(f_fields.get("招聘平台", ""))).lower()
    need_pdf = not bool(f_fields.get("PDF备份") or f_fields.get("PDF 备份"))
    need_image = "boss" in platform_raw and not bool(f_fields.get("图片保存"))
    material_ready = not (need_pdf or need_image)
    updates: dict[str, Any] = {}
    if not existing_greeting:
        updates["打招呼语"] = greeting

    # 按需补充海投物料（如果尚未挂载通用海投简历）
    if need_pdf or need_image:
        try:
            import os
            # 单测环境下若未 mock 物料渲染且未配置无头渲染，安全跳过真实浏览器启动以避免测试挂起
            in_test_env = bool(os.environ.get("PYTEST_CURRENT_TEST"))
            from app.automation.materials import (
                _render_mass_resume_materials,
                resolve_mass_resume_id,
            )
            is_mocked = hasattr(_render_mass_resume_materials, "assert_called") or type(_render_mass_resume_materials).__name__ in ("MagicMock", "AsyncMock", "Mock")
            if in_test_env and not is_mocked:
                logger.info("🧪 [quick_greeting_node] 单测环境检测到缺物料且未 Mock 渲染，安全保留待复核状态，不拉起真实 Playwright")
            else:
                target_mass_id = await resolve_mass_resume_id(config)
                if target_mass_id:
                    logger.info(
                        f"🎨 [quick_greeting_node] 为岗位【{state.get('job_name')}】提前按需挂载海投物料 "
                        f"(target_mass_id={target_mass_id}, need_pdf={need_pdf}, need_image={need_image})..."
                    )
                    mats = await _render_mass_resume_materials(target_mass_id, need_image=need_image)
                    if mats and (not need_pdf or mats.get("pdf_token")) and (not need_image or mats.get("img_token")):
                        material_ready = True
                        logger.info(f"✅ [quick_greeting_node] 岗位【{state.get('job_name')}】海投物料已就绪: pdf={bool(mats.get('pdf_token'))}, img={bool(mats.get('img_token'))}")
                    if mats and need_pdf and mats.get("pdf_token"):
                        updates["PDF备份"] = [{"file_token": mats["pdf_token"], "name": f"{mats['name']}.pdf"}]
                    if mats and need_image and mats.get("img_token"):
                        updates["图片保存"] = [{"file_token": mats["img_token"], "name": f"{mats['name']}-长图.jpg"}]
                    if "PDF备份" in updates:
                        state["feishu_fields"]["PDF备份"] = updates["PDF备份"]
                    if "图片保存" in updates:
                        state["feishu_fields"]["图片保存"] = updates["图片保存"]
        except Exception as e:
            logger.warning(f"⚠️ [quick_greeting_node] 海投物料按需挂载异常: {e}")

    updates["跟进状态"] = "待投递" if gate_ok and material_ready else "海投人工复核"

    await update_feishu_status.ainvoke({
        "record_id": state["record_id"],
        "updates": updates
    })

    return {"greeting": effective_greeting, "status": updates["跟进状态"]}


async def manual_review_node(state: JobApplicationState) -> dict[str, Any]:
    """
    节点，用于作为老板审批的断点。
    - 精投岗 (A/B级或有定制简历)：跟进状态写为「简历人工复核」
    - 海投大厂拦截/其他需审海投岗：跟进状态写为「海投人工复核」
    """
    is_custom = bool(
        state.get("final_markdown")
        or is_custom_record(state.get("feishu_fields") or {})
        or state.get("grade", "").upper() in ("A", "B")
    )
    target_status = "简历人工复核" if is_custom else "海投人工复核"
    logger.info(f"👨‍💻 [LangGraph] 岗位进入待老板审批断点: {state.get('job_name')} ({target_status})")
    try:
        await update_feishu_status.ainvoke({
            "record_id": state["record_id"],
            "updates": {"跟进状态": target_status}
        })
    except Exception as e:
        logger.warning(f"⚠️ [manual_review_node] 同步状态异常: {e}")
    return {"status": target_status}


_delivery_serial_lock = asyncio.Lock()

# P3 加固：投递在飞岗位登记表。手动「立即发射」、定时波次、图状态机恢复三条链路
# 最终都会汇聚到 delivery_node，此处按 record_id 互斥，防止同一岗位被两条链路
# 同时投递导致 HR 收到重复打招呼语。串行锁只防浏览器打架，防不了重复发射。
_delivery_inflight_lock = asyncio.Lock()
_DELIVERY_INFLIGHT_RECORD_IDS: set[str] = set()

# 防重复发射拦截的共享标记：调用方（如手动重试路由）据此判断「这不是一次真实投递尝试」，
# 不得计入失败次数。文案单点定义，避免字符串漂移导致判据静默失效。
DELIVERY_INFLIGHT_ERROR_MARKER = "正在另一条投递链路执行中"


async def delivery_node(state: JobApplicationState) -> dict[str, Any]:
    """
    动作：执行最终投递节点（入口守卫 + 内层执行）。
    无论是因为 C 级自动流转过来的，还是因为 A 级人工审批后流转过来的，都在此执行投递。
    严格采用平台串行锁，杜绝多平台多浏览器并发抢占；同一岗位并发命中时拦截重复发射。
    """
    record_id_raw = str(state.get("record_id") or state.get("job_id") or "")
    rid = extract_record_id(record_id_raw) or record_id_raw
    if rid:
        async with _delivery_inflight_lock:
            if rid in _DELIVERY_INFLIGHT_RECORD_IDS:
                logger.warning(f"⛔ [LangGraph] 岗位 {rid} {DELIVERY_INFLIGHT_ERROR_MARKER}，拦截本次重复发射")
                return {"error": f"岗位 {rid} {DELIVERY_INFLIGHT_ERROR_MARKER}（防重复发射拦截），请稍后在失败台账确认投递结果"}
            _DELIVERY_INFLIGHT_RECORD_IDS.add(rid)
    try:
        return await _delivery_node_inner(state)
    finally:
        if rid:
            _DELIVERY_INFLIGHT_RECORD_IDS.discard(rid)
            # 2026-10-30 工单：单岗取消标记必须随「本次投递尝试」一起结束。此前清理只写在
            # 取得串行锁之后的分支里，预检拦截/物料缺失等所有早退路径都会漏清，陈旧标记
            # 会让下一次重试在节点入口被误判为「用户主动终止」而空转一次。
            try:
                from app.automation import abort as abort_mod
                abort_mod.clear_job_delivery_cancelled(rid)
            except Exception as e:
                logger.warning(f"⚠️ [LangGraph] 清理岗位 {rid} 取消标记异常（不影响主流程）: {e}")


async def _delivery_node_inner(state: JobApplicationState) -> dict[str, Any]:
    logger.info("🚀 [LangGraph] 进入 delivery_node，准备发射！")
    fresh_record_id = extract_record_id(state.get("record_id") or state.get("job_id") or "")
    from app.automation import abort as abort_mod
    # 全链路终止（2026-10-24 工单）：全局终止优先于单岗取消——指令下达后，任何尚未
    # 唤起引擎的投递一律拦截，避免「已终止但仍在真实投递」。
    if abort_mod.is_aborted():
        logger.warning("🛑 [LangGraph] 收到全局终止指令，投递节点在发射前拦截，不唤起浏览器")
        return {"error": "[用户主动终止] 收到全局终止指令，投递已拦截（未执行）"}
    if fresh_record_id and abort_mod.is_job_delivery_cancelled(fresh_record_id):
        logger.warning(f"🛑 [LangGraph] 岗位 {fresh_record_id} 在准备发射前已被用户取消投递，立即拦截")
        abort_mod.clear_job_delivery_cancelled(fresh_record_id)
        return {"error": "[用户主动终止] 在指挥中心手动终止投递流程"}

    await _emit_node_running(state, "delivery_node", "delivering")

    # 批次/单岗投递预检（2026-10-09，全链路 pipeline / 波次恢复 / 手动重试的公共必经点）：
    # 浏览器探活/僵尸自愈/拉起 + 登录判定（猎聘失效先 JSON 注入再等扫码）。未就绪判环境
    # 失败——transient 分流会保留「待投递」由下轮自愈重试。成功有 TTL 缓存，波次逐岗不重探。
    # pytest 环境跳过：单测无真实浏览器，探活会误拉起 Edge（同 delivery_tasks PYTEST 门先例）。
    _plat_key = platform_display_to_key(state.get("platform"))
    if _plat_key and not os.environ.get("PYTEST_CURRENT_TEST"):
        try:
            from app.session.preflight import ensure_delivery_platforms_ready
            # 2026-10-30 工单：预检等待窗口接入单岗终止判定——用户点「终止投递」后
            # 1 秒内结束等待，不再干等满 PIPELINE_LOGIN_WAIT_S。手动重试可带更短窗口。
            ready = await ensure_delivery_platforms_ready(
                [_plat_key],
                cancel_check=(
                    lambda: abort_mod.is_job_delivery_cancelled(fresh_record_id)
                ) if fresh_record_id else None,
                wait_s=state.get("preflight_wait_s"),
            )
            # 预检期间被终止：必须先于环境归因判定，否则用户主动终止会被写成 [环境] 失败
            if fresh_record_id and abort_mod.is_job_delivery_cancelled(fresh_record_id):
                logger.warning(f"🛑 [LangGraph] 岗位 {fresh_record_id} 在预检期间被用户终止，按主动终止收尾")
                return {"error": "[用户主动终止] 在指挥中心手动终止投递流程"}
            if not ready.get(_plat_key, False):
                logger.warning(f"⛔ [LangGraph] {_plat_key} 浏览器/登录态预检未通过，投递拦截（保留待投递下轮自愈重试）")
                return {"error": f"[环境] {_plat_key} 浏览器/登录态预检未通过，本轮投递拦截"}
        except Exception as pre_e:
            logger.warning(f"[LangGraph] 投递预检异常（不阻断投递，按原流程继续）: {pre_e}")

    fields = state.get("feishu_fields") or {}

    # 审批后可能有人刚在定制工作台保存了简历；图状态里的旧快照不能决定投递通道。
    # 发射前重新读取飞书，确保 AI改写JSON、专属附件和打招呼语来自同一份最新记录。

    # 空或仅含展示字段的输入是本地/旁路调用的兼容格式；真实编排状态会携带
    # 投递字段快照，只有存在这些字段时才做刷新，避免 mock 误触真实 API。
    refresh_keys = {"跟进状态", "综合评级 (A-F)", "AI改写JSON", "PDF备份", "PDF 备份", "图片保存", "打招呼语", "招聘平台"}
    if fresh_record_id.startswith("rec") and refresh_keys.intersection(fields):
        has_snapshot_platform = bool(state.get("platform") or extract_feishu_text(fields.get("招聘平台", "")))
        has_snapshot_decision = ("PDF备份" in fields or "PDF 备份" in fields or state.get("final_markdown") or state.get("is_custom") is not None)
        can_fallback_snapshot = has_snapshot_platform and has_snapshot_decision

        try:
            from app.core.config import settings
            from app.services.feishu_service import get_job_record_from_feishu

            fresh_record = await asyncio.to_thread(get_job_record_from_feishu, fresh_record_id, settings.FEISHU_TABLE_ID_JOBS)
            if fresh_record and isinstance(fresh_record.get("fields"), dict):
                fields = fresh_record["fields"]
                state["feishu_fields"] = fields
            else:
                if can_fallback_snapshot:
                    logger.warning(f"⚠️ [delivery_node] 发射前读取飞书记录({fresh_record_id})未获取到数据，降级沿用传入上下文快照继续发射")
                else:
                    return {"error": "投递前无法读取飞书岗位最新字段，已阻止发射以避免精投/海投通道误判"}
        except Exception as e:
            if can_fallback_snapshot:
                logger.warning(f"⚠️ [delivery_node] 发射前刷新飞书岗位字段网络异常({fresh_record_id}): {e}，降级沿用已有快照继续发射")
            else:
                logger.error(f"⛔ [delivery_node] 发射前刷新飞书岗位字段失败且快照不完整，已阻止发射: {e}")
                return {"error": "投递前无法确认飞书岗位最新字段，已阻止发射，请重试"}

    # 组装投递 Tool 需要的参数（兼容飞书无空格与带空格的历史字段名）
    pdf_attachments = fields.get("PDF备份") or fields.get("PDF 备份") or []
    file_token = (pdf_attachments[0].get("file_token", "") if pdf_attachments else "") or state.get("file_token", "")

    company = (state.get("company_name") or extract_feishu_text(fields.get("公司名称", "")) or "").strip()
    job_title = (state.get("job_name") or extract_feishu_text(fields.get("岗位名称", "")) or "").strip()

    # 🌟 规范物料命名：精投强制命名为「公司名_岗位名」（如 广州翰特_数字化产品经理）；海投统一为「我的简历」
    dynamic_raw = f"{company}_{job_title}".strip("_") if (company or job_title) else "专属定制简历"
    cleaned_name = sanitize_filename(dynamic_raw, "专属定制简历")

    # 🌟 精海投双轨鲁棒判定（统一口径 is_custom_record：AI改写JSON / 评级AB），
    # 叠加状态机显式传入的 is_custom 与 final_markdown，保证与批量编排预扫描、CLI 取数三处口径一致
    feishu_pdf_name = (pdf_attachments[0].get("name", "") if pdf_attachments else "").replace(".pdf", "")

    is_custom = bool(
        state.get("is_custom")
        or (str(state.get("grade", "")).upper() in ("A", "B"))
        or state.get("final_markdown")
        or is_custom_record(fields)
    )
    is_mass = not is_custom
    pdf_name = "我的简历" if is_mass else (
        (state.get('pdf_filename', '') or '').replace('.pdf', '')
        or (feishu_pdf_name if feishu_pdf_name and "通用" not in feishu_pdf_name else "")
        or cleaned_name
    )

    job_link_obj = fields.get("岗位链接", {})
    job_url = (job_link_obj.get("link", "") if isinstance(job_link_obj, dict) else str(job_link_obj)) or state.get("job_url", "")

    greeting = state.get("greeting") or extract_feishu_text(fields.get("打招呼语", ""))

    # 从飞书「图片保存」字段提取图片简历附件（优先使用 state 中显式传入的 image_items）
    image_items = state.get("image_items") or []
    if not image_items:
        image_attachments = fields.get("图片保存", []) or []
        if isinstance(image_attachments, list):
            for att in image_attachments:
                if not isinstance(att, dict):
                    continue
                token = att.get("file_token", "")
                if token:
                    image_items.append({"token": token, "name": att.get("name", "image.jpg")})

    # 51job 无打招呼机制，不强制要求；智联投递后需发起微聊私信，打招呼语是必填物料
    platform_raw = state.get("platform", "")
    is_51job = "51job" in platform_raw.lower() or "前程无忧" in platform_raw
    is_zhilian = "智联" in platform_raw or "zhilian" in platform_raw.lower()
    is_liepin = "猎聘" in platform_raw or "liepin" in platform_raw.lower()
    is_boss = "boss" in platform_raw.lower()

    # 海投岗位防呆自愈补料：若海投岗位缺 PDF、缺图片或缺打招呼语，现场极速装配挂载
    if is_mass and (not file_token or (is_boss and not image_items) or not greeting):
        try:
            logger.info("🛡️ [LangGraph] 检测到海投岗位物料缺失，触发即时自愈装配...")
            from app.automation.materials import (
                _render_mass_resume_materials,
                resolve_mass_resume_id,
            )
            config = get_autopilot_config()
            target_mass_id = await resolve_mass_resume_id(config)
            if target_mass_id:
                mats = await _render_mass_resume_materials(target_mass_id, need_image=is_boss)
                if mats:
                    logger.info(
                        f"🛡️ [delivery_node] 即时补料完成 (target={target_mass_id}, need_image={is_boss}, "
                        f"pdf={bool(mats.get('pdf_token'))}, img={bool(mats.get('img_token'))})"
                    )
                    file_token = file_token or mats.get("pdf_token")
                    # 长图只装配给 BOSS：透传 need_image=is_boss 后非 BOSS 的 mats 天然无 img_token，
                    # 此处严禁裸取 mats["img_token"]，否则 KeyError 会中断整个自愈块（连招呼语兜底都被跳过）
                    if is_boss and not image_items and mats.get("img_token"):
                        image_items = [{"token": mats["img_token"], "name": f"{mats['name']}-长图.jpg"}]
                    if not greeting:
                        # 打招呼语只认人工配置的「海投通用打招呼语」，缺失就留空交给下方门禁拦截失败，禁止现场编造兜底
                        greeting = (config.get("mass_apply_greeting") or "").strip()
        except Exception as e:
            logger.warning(f"⚠️ [delivery_node] 海投即时补料异常: {e}")

    # 🚫 打招呼语合法性校验：拦截生成失败的错误文本（如「❌ AI 服务未配置」）被当欢迎语发给 HR，
    # 同时兜底拦截历史脏数据（此前版本曾把错误文本/海投通用语写进「打招呼语」字段）
    if greeting and not is_valid_greeting(greeting):
        logger.error(f"❌ [LangGraph] 打招呼语物料非法（疑似生成失败错误文本），已拦截: {str(greeting)[:60]}")
        return {"error": "[物料] 打招呼语为非法内容（疑似生成失败的错误文本），已拦截，请人工修正飞书「打招呼语」字段后重试"}

    if not job_url or (not is_51job and not greeting):
        logger.error("❌ 投递数据不全，缺少链接或打招呼语")
        return {"error": "投递数据不全，缺少链接或打招呼语"}

    # 投递网关强物料校验（防呆拦截）
    if (is_zhilian or is_51job or is_liepin) and not file_token:
        err_msg = "❌ 缺少 PDF 简历附件：该岗位为定制改写岗，请前往【定制面板】确认并生成 PDF 附件后再发射投递"
        logger.error(err_msg)
        return {"error": err_msg}

    if is_boss and not image_items:
        err_msg = "❌ 缺少图片简历附件：BOSS 直聘必须使用长图简历物料，请前往【定制面板】确认并生成简历图片后再发射投递"
        logger.error(err_msg)
        return {"error": err_msg}

    batch_mass_uploaded = bool(state.get("batch_mass_uploaded", False))
    retry_greeting_only = bool(state.get("retry_greeting_only", False))
    job_data = {
        "record_id": state["record_id"],
        "job_url": job_url,
        "file_token": file_token,
        "pdf_name": pdf_name,
        "temp_pdf_name": pdf_name,
        "greeting": greeting,
        "job_title": job_title,
        "company": company,
        "image_items": image_items,
        "mass_apply": is_mass,
        "batch_mass_uploaded": batch_mass_uploaded,
        "retry_greeting_only": retry_greeting_only,
    }

    platform = state["platform"].lower()

    # 1. 获取锁前取消检查（单岗取消 + 全局终止）
    if abort_mod.is_aborted():
        logger.warning("🛑 [LangGraph] 收到全局终止指令，获取投递锁前拦截执行")
        return {"error": "[用户主动终止] 收到全局终止指令，投递已拦截（未执行）"}
    if fresh_record_id and abort_mod.is_job_delivery_cancelled(fresh_record_id):
        logger.warning(f"🛑 [LangGraph] 岗位 {fresh_record_id} 在获取锁前已被用户取消投递，拦截执行")
        abort_mod.clear_job_delivery_cancelled(fresh_record_id)
        return {"error": "[用户主动终止] 在指挥中心手动终止投递流程"}

    # 严格串行投递：获取全局浏览器互斥锁，确保单平台单岗位依次投递，避免多浏览器并发打架
    async with _delivery_serial_lock:
        logger.info(f"🔒 [LangGraph] 已获取投递互斥锁，开始执行 [{platform}] 投递...")

        # 2. 获取锁后检查是否在排队期间被取消（单岗取消 + 全局终止）
        if abort_mod.is_aborted():
            logger.warning("🛑 [LangGraph] 收到全局终止指令，排队期间拦截，不唤起浏览器")
            return {"error": "[用户主动终止] 收到全局终止指令，投递已拦截（未执行）"}
        if fresh_record_id and abort_mod.is_job_delivery_cancelled(fresh_record_id):
            logger.warning(f"🛑 [LangGraph] 岗位 {fresh_record_id} 在排队期间已被用户取消投递，拦截唤起浏览器")
            abort_mod.clear_job_delivery_cancelled(fresh_record_id)
            return {"error": "[用户主动终止] 在指挥中心手动终止投递流程"}

        try:
            # 🌟 平台级抓取↔投递互斥（2026-10-29 沙箱事故根治）：同平台抓取在飞时投递限时
            # 等待，超时按 [环境] 暂时性失败出列（保留待投递门牌自愈重试），绝不与抓取抢浏览器
            async with platform_mutex.delivery_gate(
                platform, owner=str(fresh_record_id or platform),
                timeout_s=platform_mutex.DELIVERY_WAIT_SCRAPE_TIMEOUT_S,
            ) as gate_ok:
                if not gate_ok:
                    logger.warning(
                        f"🚧 [LangGraph] [{platform}] 同平台抓取任务占用浏览器超 "
                        f"{platform_mutex.DELIVERY_WAIT_SCRAPE_TIMEOUT_S:.0f}s，投递本轮延后自愈重试")
                    res = platform_mutex.delivery_gate_timeout_error(
                        platform_mutex.DELIVERY_WAIT_SCRAPE_TIMEOUT_S)
                elif "boss" in platform:
                    res = await deliver_boss_job.ainvoke({"job_data": job_data})
                elif "猎聘" in platform or "liepin" in platform:
                    res = await deliver_liepin_job.ainvoke({"job_data": job_data})
                elif "51job" in platform or "前程无忧" in platform:
                    res = await deliver_51job_job.ainvoke({"job_data": job_data})
                elif "智联" in platform or "zhilian" in platform:
                    res = await deliver_zhilian_job.ainvoke({"job_data": job_data})
                else:
                    res = f"⚠️ 未知平台 {platform}，无法自动投递"
        except Exception as e:
            res = f"❌ 投递异常中断: {str(e)[:100]}"
        finally:
            # 无论正常退出还是异常中断，均清理本岗取消标记
            # 全局终止与单岗取消同权归因（2026-10-24 工单）：引擎执行期间收到全局终止指令，
            # 同样按用户主动终止收尾（已真实送达的仍保留成功，见下方归因补丁）。
            was_cancelled = (
                bool(fresh_record_id and abort_mod.is_job_delivery_cancelled(fresh_record_id))
                or abort_mod.is_aborted()
            )
            if fresh_record_id:
                abort_mod.clear_job_delivery_cancelled(fresh_record_id)

        # 🌟 关键归因补丁：若执行期间下达了取消指令，但在取消生效前 Tool 实际已成功送达（✅），
        # 必须保留真实成功结果，避免把已投出的岗位误写为失败导致二次重复投递；仅在执行未成功时覆写为用户主动终止
        if was_cancelled:
            if str(res).startswith("✅") and "微聊受阻" not in str(res):
                logger.info(f"ℹ️ [LangGraph] 岗位 {fresh_record_id} 执行期间虽收到取消指令，但实际已投递成功，保留成功结果")
            else:
                logger.warning(f"🛑 [LangGraph] 岗位 {fresh_record_id} 执行未成功且命中取消指令，统一归因为用户主动终止")
                res = "❌ [用户主动终止] 在指挥中心手动终止投递流程"

        logger.info(f"🎯 [LangGraph] 投递 Tool 执行结果: {res}")

    # 严格根据协议前缀判断投递成功，杜绝“成功”子串匹配导致的逻辑地雷
    if str(res).startswith("✅") and "微聊受阻" not in str(res):
        # 🌟 双保险：除各引擎自身的成功清空外，编排层落「已投递」时同步清空历史失败日志，
        # 杜绝登录态残留等旧账把真实送达的打招呼语误判成「未送达」
        await update_feishu_status.ainvoke({
            "record_id": state["record_id"],
            "updates": {"跟进状态": "已投递", "自动投递失败日志": ""}
        })
        return {"status": "已投递"}
    else:
        # 投递失败时，后端同步将飞书的「跟进状态」写入为「投递失败」，并回写失败日志与本地台账
        from app.automation import run_snapshot as _rs
        from app.services import feishu_service
        try:
            _rs.record_delivery_failure(
                job_id=state["record_id"],
                error=str(res),
                company=state.get("company_name", ""),
                job_name=state.get("job_name", ""),
                platform=state.get("platform", "zhilian"),
                job_url=state.get("job_url", ""),
                grade=state.get("grade", "D"),
            )
        except Exception as e_rs:
            logger.warning(f"⚠️ [LangGraph] 记录本地失败台账异常 (不阻断主流程): {e_rs}")
        try:
            await asyncio.to_thread(
                feishu_service.mark_job_delivery_failed,
                state["record_id"],
                str(res)
            )
        except Exception as e:
            logger.warning(f"⚠️ [LangGraph] 回写飞书投递失败状态异常 (不阻断主流程): {e}")
        return {"error": res}


# ==========================================
# 3. 路由与建图 (Graph Setup)
# ==========================================

def route_after_evaluate(state: JobApplicationState) -> str:
    """
    条件路由：初评后动态分流
    动态读取用户在「AI 初评」抽屉里配置的流转阀门/自动化阈值（A / B / C 级），
    🌟 判定式与批量初评漏斗（wave_pipeline）完全同阈值：只看评级是否达到精投阀门；
    分数不参与路由（高分 C 级仍走海投轨，低分 B 级仍走精投轨），
    杜绝「初评漏斗放行的 70 分 C 级岗在自动链路里被降级进海投轨」的双标。
    - 达到阈值 -> 进入 deep_eval_node 做深度画像，再交给 rewrite_node 做简历重构与专属话术；
    - 未达阈值 -> 统一进入 quick_greeting_node 装配海投通用 PDF 简历与打招呼语。
    """
    if state.get("error"):
        return END

    grade = state.get("grade", "C").upper()

    from ai_agents.ai_evaluator import get_auto_eval_threshold
    threshold = get_auto_eval_threshold()

    is_custom_track = grade_meets_threshold(grade, threshold)

    if is_custom_track:
        logger.info(f"🎯 [LangGraph] 岗位评级 {grade} 达到精投阀门 {threshold}，流转至精投定制轨 (deep_eval_node -> rewrite_node)")
        return "deep_eval_node"
    else:
        logger.info(f"⚡ [LangGraph] 岗位评级 {grade} 未达精投阀门 {threshold}，流转至海投物料轨 (quick_greeting_node)")
        return "quick_greeting_node"


def evaluate_delivery_gate(state: JobApplicationState, config: dict | None = None) -> tuple[bool, str]:
    """投递前安检闸门：安检1 大厂规模拦截 + 安检2 等级/平台免审白名单。

    供 route_before_delivery（决定路由走向）与 quick_greeting_node（决定预写门牌）共用，
    保证飞书「跟进状态」与状态机实际走向永远一致。
    config 可选注入（snapshot 复算真实拦截原因时避免逐条读库）；缺省现取。
    返回 (是否放行, 拦截原因)。
    """
    config = config or get_autopilot_config()
    # 空 grade 保持空串：兜底成 C 会被海投白名单放行（静默折 C 的 gate 版，2026-10-10 根治）
    grade = (state.get("grade") or "").upper()

    # 1. 海投大厂门槛拦截：C-F 海投路径上，若公司规模 ≥ 门槛 (默认 1000 人)，不放行。
    #    规模区间（如「1000-9999人」）按区间上限参与比较——2026-10-08 修复：此前只取
    #    首个数字=区间下限，5000 门槛被「1000」骗过（兴趣岛/卡尔蔡司直接海投事故）；
    #    平台标签的上限即该档最坏情况，取上限才符合「大厂拦截」本意。
    is_mass_track = not bool(
        state.get("final_markdown")
        or is_custom_record(state.get("feishu_fields") or {})
    )
    if is_mass_track:
        try:
            threshold = int(config.get("mass_apply_max_headcount", 1000) or 1000)
            fields = state.get("feishu_fields") or {}
            size_txt = extract_feishu_text(fields.get("公司规模", ""))
            m_range = re.search(r"(\d+)\s*[-~—到至]\s*(\d+)", size_txt or "")
            if m_range:
                size_num = int(m_range.group(2))
            else:
                m = re.search(r"(\d+)", size_txt or "")
                size_num = int(m.group(1)) if m else None
            if size_num is not None and size_num >= threshold:
                return False, f"公司规模 {size_txt} ≥ 门槛 {threshold}"
        except Exception as e:
            logger.warning(f"[LangGraph] 海投门槛校验异常: {e}")

    # 2. 平台与等级免审白名单判定（平台名归一走 registry 单一事实源；
    #    未识别平台透传后不匹配任何白名单键，自然走「未开启自动投递」拦截）
    platform_key = platform_display_to_key(state.get("platform"))

    auto_deliver_platforms = config.get("auto_deliver_platforms", ["boss", "liepin", "51job", "zhilian"])
    if platform_key not in auto_deliver_platforms:
        return False, f"平台 {platform_key or state.get('platform') or '未知'} 未开启自动投递"

    # 解析失败岗无条件豁免：不管白名单怎么配，评估失败的评级是空壳，绝不自动投递
    # （2026-10-10 蛙蔻事故：伪造 F 进海投轨被通用简历投出）
    if state.get("parse_failed"):
        return False, "AI评估解析失败，已挂起待重试，禁止自动投递"
    if not grade:
        return False, "评级缺失（评估异常），禁止自动投递"

    auto_grades = config.get("auto_deliver_grades", ["C", "D", "F"])
    if grade not in auto_grades:
        return False, f"评级 {grade} 未在自动投递等级白名单中 (配置: {auto_grades})"

    return True, ""


def route_before_delivery(state: JobApplicationState) -> str:
    """
    条件路由：投递前的自动化大盘校验
    1. 安检闸门未通过（大厂规模 / 等级或平台不在免审白名单）-> manual_review_node 挂「待老板审批」
    2. 闸门通过后的发射时机：
       - 手动立即模式 -> delivery_node 调起浏览器立即投递
       - 定时链路模式 (stop_at_review) -> END：飞书保持「待投递」，由每日两波定时发射统一拉起
    """
    if state.get("error"):
        return END

    gate_ok, gate_reason = evaluate_delivery_gate(state)
    if not gate_ok:
        logger.info(f"🛑 [LangGraph] {state.get('job_name')} 未过投递安检（{gate_reason}），进入「待老板审批」断点...")
        return "manual_review_node"

    if state.get("stop_at_review"):
        # 2026-10-07 诚实化：旧文案无条件宣称「保留待投递」，但物料挂载失败时
        # quick_greeting 实际写的是「海投人工复核」，排查时被误导（Windows 真机实证）
        follow_status = state.get("status") or "未知"
        logger.info(f"📦 [LangGraph] 定时链路模式：{state.get('job_name')} 安检通过"
                    f"（跟进状态={follow_status}），等待定时发射统一拉起")
        return END

    logger.info(f"🚦 [LangGraph] {(state.get('grade') or 'C').upper()} 级命中自动投递白名单且规模合规，立即放行自动投递！")
    return "delivery_node"

def build_pipeline_graph() -> StateGraph:
    """构建完整的全自动流水线状态机"""

    workflow = StateGraph(JobApplicationState)

    # 注册节点
    workflow.add_node("evaluate_node", evaluate_node)
    workflow.add_node("deep_eval_node", deep_eval_node)
    workflow.add_node("rewrite_node", rewrite_node)
    workflow.add_node("quick_greeting_node", quick_greeting_node)
    workflow.add_node("manual_review_node", manual_review_node)
    workflow.add_node("delivery_node", delivery_node)

    # 设定起始点
    workflow.set_entry_point("evaluate_node")

    # 设定初评后的条件路由
    workflow.add_conditional_edges(
        "evaluate_node",
        route_after_evaluate,
        {
            "deep_eval_node": "deep_eval_node",
            "quick_greeting_node": "quick_greeting_node",
            END: END
        }
    )

    # 高分轨：深评节点只做一次深度画像，改写节点消费其结果（不再重复深评）
    workflow.add_edge("deep_eval_node", "rewrite_node")

    # 生成话术/精修简历后，都进入发车前的安检路由
    workflow.add_conditional_edges(
        "quick_greeting_node",
        route_before_delivery,
        {
            "delivery_node": "delivery_node",
            "manual_review_node": "manual_review_node",
            END: END
        }
    )

    workflow.add_conditional_edges(
        "rewrite_node",
        route_before_delivery,
        {
            "delivery_node": "delivery_node",
            "manual_review_node": "manual_review_node",
            END: END
        }
    )

    # 如果进入了人工审批断点，审批后则去投递
    workflow.add_edge("manual_review_node", "delivery_node")

    # 投递节点执行完就结束
    workflow.add_edge("delivery_node", END)

    return workflow

# 你可以在外部模块（如 FastAPI 启动时）这样编译并运行它：
# async def get_compiled_graph():
#     from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
#     # 使用 SQLite 持久化保存断点状态
#     memory = AsyncSqliteSaver.from_conn_string("checkpoints.db")
#
#     # 关键所在：在进入 manual_review_node 前强制中断！这就是留给老板人工审批的断点。
#     app = build_pipeline_graph().compile(
#         checkpointer=memory,
#         interrupt_before=["manual_review_node"]
#     )
#     return app
