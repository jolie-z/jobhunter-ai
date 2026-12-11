"""Skill 改写共享辅助：诊断读取与 record_id 归一。"""

from __future__ import annotations

import json
import logging

from ai_agents.skill_rewrite import diagnosis_has_content
from app.core.config import settings
from app.core.feishu_client import feishu_client
from app.strategy.config_service import _safe_extract_text

logger = logging.getLogger("strategy_skill_rewrite_guards")


def _diagnosis_stage_message(
    resume_record_id: str | None, include_diagnosis: bool, diagnosis_dict: dict | None
) -> str:
    """异步通道的诊断阶段文案与实际注入的诊断内容保持一致。"""
    if resume_record_id:
        return "📄 简历库模式：无岗位诊断上下文，以传入的目标画像作为改写输入"
    if not include_diagnosis:
        return "🧪 纯净模式：已跳过岗位深度诊断注入"
    if diagnosis_has_content(diagnosis_dict):
        return "🩺 岗位深度诊断上下文就绪（已注入改写 Prompt）"
    return "⚠️ 未读到岗位深度诊断（字段为空或读取失败），将以无诊断上下文继续改写"


def _resolve_feishu_record_id_sync(candidate: str, raw_db_path: str | None = None) -> str:
    """岗位标识归一：rec 开头原样返回；raw_<rowid>/纯数字 查本地台账回填飞书 record_id。"""
    candidate = (candidate or "").strip()
    if not candidate or candidate.startswith("rec"):
        return candidate
    rowid_digits = candidate[4:] if candidate.lower().startswith("raw_") else candidate
    if not rowid_digits.isdigit():
        return ""
    import sqlite3

    if not raw_db_path:
        from app.automation.scrape_runner import _get_raw_db_path

        raw_db_path = _get_raw_db_path()
    try:
        with sqlite3.connect(raw_db_path) as conn:
            row = conn.execute(
                "SELECT feishu_record_id FROM raw_jobs WHERE rowid = ? AND feishu_record_id != ''",
                (int(rowid_digits),),
            ).fetchone()
            return (row[0] or "").strip() if row else ""
    except Exception as e:
        logger.warning(f"反查 raw_jobs.feishu_record_id 失败 (rowid={rowid_digits}): {e}")
        return ""


async def _load_job_diagnosis(
    clean_id: str, parse_diagnosis: bool = True
) -> tuple[dict | None, dict]:
    """读取岗位记录与深度诊断（合成报告优先，缺失时退回 6 个分字段）。"""
    if not clean_id:
        return None, {}
    record = await feishu_client.get_record(settings.FEISHU_TABLE_ID_JOBS, clean_id)
    if not record:
        return None, {}
    if not parse_diagnosis:
        return record, {}
    fields = record.get("fields", {})
    diagnosis_dict: dict = {}
    analysis_report = _safe_extract_text(fields.get("深度分析诊断报告(AI)"))
    if analysis_report:
        try:
            loaded = json.loads(analysis_report)
            if isinstance(loaded, dict):
                diagnosis_dict = loaded
        except json.JSONDecodeError:
            pass
    if not diagnosis_dict:
        diagnosis_dict = {
            "dream_picture": _safe_extract_text(fields.get("理想画像与能力信号")),
            "ats_ability_analysis": _safe_extract_text(fields.get("核心能力词典")),
            "resume_audit": _safe_extract_text(fields.get("简历逐行审计")),
            "strong_fit_assessment": _safe_extract_text(fields.get("高杠杆匹配点")),
            "risk_red_flags": _safe_extract_text(fields.get("致命硬伤与毒点")),
            "deep_action_plan": _safe_extract_text(fields.get("破局行动计划")),
        }
    return record, diagnosis_dict
