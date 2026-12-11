import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from ai_agents import engine_facade
from ai_agents.engine_facade import RewriteResult
from ai_agents.resume_rewrite_layout import (
    base_module_ids,
    build_resume_from_base,
    module_output_instructions,
)
from app.strategy import skill_rewrite_service as service

BASE = {
    "personalInfo": {"name": "张三", "phone": "123"},
    "moduleOrder": ["custom_42", "workExperience", "summary"],
    "moduleTitles": {
        "custom_42": "个人作品",
        "workExperience": "职业履历",
        "summary": "关于我",
    },
    "customModules": {
        "custom_42": [{"title": "", "company": "", "years": "", "description": ["旧作品"]}]
    },
    "workExperience": [
        {"title": "工程师", "company": "旧公司", "years": "2020", "description": ["旧经历"]}
    ],
    "summary": "旧总结",
}
MODULE_RESPONSE = {
    "modules": {
        "summary": "新总结",
        "workExperience": [
            {
                "title": "新工作描述",
                "company": "新公司",
                "years": "2024",
                "description": ["新经历"],
            }
        ],
        "custom_42": [
            {"title": "", "company": "", "years": "", "description": ["新作品"]}
        ],
    }
}


def test_module_protocol_instructions_list_base_ids_titles_and_types():
    ids = base_module_ids(BASE)
    prompt = module_output_instructions(BASE, ids)
    assert ids == ("custom_42", "workExperience", "summary")
    assert "个人作品" in prompt
    assert "`custom_42`" in prompt
    assert ' `{"modules": {"模块ID": 模块正文}}`' in prompt


def test_model_receives_the_full_resume_once_and_uses_json_mode(monkeypatch):
    from ai_agents import skill_rewrite

    raw_response = json.dumps(MODULE_RESPONSE, ensure_ascii=False)
    response = SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(content=raw_response, reasoning_content=""),
                finish_reason="stop",
            )
        ],
        usage=SimpleNamespace(
            prompt_tokens=10,
            completion_tokens=10,
            total_tokens=20,
            prompt_tokens_details=None,
        ),
    )
    captured = {}

    def fake_chat_create(_client, **kwargs):
        captured.update(kwargs)
        return response

    monkeypatch.setattr(skill_rewrite, "get_openai_client", lambda: object())
    monkeypatch.setattr(skill_rewrite, "chat_create_no_thinking", fake_chat_create)
    output, _ = skill_rewrite.run_skill_based_rewrite(
        original_resume=json.dumps(BASE, ensure_ascii=False),
        jd_text="岗位需求",
        diagnosis_dict={},
        module_ids=base_module_ids(BASE),
    )
    assert output == raw_response
    assert captured["response_format"] == {"type": "json_object"}
    assert json.dumps(BASE, ensure_ascii=False) in captured["messages"][1]["content"]


def test_backend_assembly_keeps_base_order_titles_and_personal_info():
    result = build_resume_from_base(BASE, MODULE_RESPONSE)
    assert result["moduleOrder"] == BASE["moduleOrder"]
    assert result["moduleTitles"] == BASE["moduleTitles"]
    assert result["personalInfo"] == BASE["personalInfo"]
    assert result["customModules"]["custom_42"][0]["description"] == ["新作品"]
    assert result["workExperience"][0]["description"] == ["新经历"]
    assert result["summary"] == "新总结"


@pytest.mark.parametrize(
    ("response", "message"),
    [
        ({"modules": {**MODULE_RESPONSE["modules"], "extra": []}}, "底稿之外"),
        ({"modules": {"summary": "新总结"}}, "缺少"),
        (
            {"modules": {**MODULE_RESPONSE["modules"], "summary": []}},
            "正文类型错误",
        ),
        (
            {
                "modules": {
                    **MODULE_RESPONSE["modules"],
                    "custom_42": [{"title": "作品", "description": "不是数组"}],
                }
            },
            "description 必须是字符串数组",
        ),
        (
            {
                "modules": {
                    **MODULE_RESPONSE["modules"],
                    "custom_42": [
                        {"title": "作品标题", "description": ["正文"]}
                    ],
                }
            },
            "正文必须全部放在 description",
        ),
    ],
)
def test_invalid_module_responses_are_rejected(response, message):
    with pytest.raises(ValueError, match=message):
        build_resume_from_base(BASE, response)


def test_previously_populated_module_cannot_be_cleared():
    response = {
        "modules": {
            "summary": "",
            "workExperience": [],
            "custom_42": [],
        }
    }
    with pytest.raises(ValueError, match="原本有内容"):
        build_resume_from_base(BASE, response)


def test_invalid_module_json_gets_one_targeted_retry(monkeypatch):
    invalid = {"modules": {**MODULE_RESPONSE["modules"], "summary": []}}
    responses = [json.dumps(invalid), json.dumps(MODULE_RESPONSE)]
    calls = []

    def fake_rewrite(**kwargs):
        calls.append(kwargs)
        return responses.pop(0), {"total_tokens": 1}

    monkeypatch.setattr(engine_facade, "run_skill_based_rewrite", fake_rewrite)
    result = engine_facade.process_resume_rewrite_detailed(
        jd_text="岗位需求",
        diagnosis_dict={},
        original_resume_override=json.dumps(BASE, ensure_ascii=False),
        contract={"output_kind": "resume"},
        module_ids=base_module_ids(BASE),
    )
    assert result.structured_resume["summary"] == "新总结"
    assert len(calls) == 2
    assert "summary 正文类型错误" in calls[1]["module_protocol_feedback"]


def test_invalid_module_json_after_retry_returns_failure_without_data(monkeypatch):
    invalid = json.dumps(
        {"modules": {**MODULE_RESPONSE["modules"], "summary": []}}
    )

    monkeypatch.setattr(
        engine_facade,
        "run_skill_based_rewrite",
        lambda **kwargs: (invalid, {}),
    )
    result = engine_facade.process_resume_rewrite_detailed(
        jd_text="岗位需求",
        diagnosis_dict={},
        original_resume_override=json.dumps(BASE, ensure_ascii=False),
        contract={"output_kind": "resume"},
        module_ids=base_module_ids(BASE),
    )
    assert result.structured_resume is None
    assert result.markdown.startswith("❌")

    context = service.SkillRewriteContext(
        clean_rid="recExample",
        target_job_id="recExample",
        src_struct=BASE,
        resume_library_mode=True,
    )
    with (
        patch.object(service, "_archive_artifacts", AsyncMock(return_value=([], ""))),
        patch.object(
            service.feishu_client, "update_record", AsyncMock(return_value=True)
        ) as write,
    ):
        with pytest.raises(service.SkillRewriteGuardError, match="符合所选底稿"):
            asyncio.run(service.finalize(context, result))
    write.assert_not_awaited()


def test_resume_skill_uses_module_protocol_even_when_contract_selects_agent(monkeypatch):
    monkeypatch.setattr(engine_facade, "resolve_rewrite_engine", lambda _sid: "agent")
    monkeypatch.setattr(
        engine_facade,
        "run_skill_based_rewrite",
        lambda **kwargs: (
            json.dumps(MODULE_RESPONSE, ensure_ascii=False),
            {"total_tokens": 1},
        ),
    )
    with patch("ai_agents.skills.skill_agent_runner.run_progressive_skill_agent") as agent:
        result = engine_facade.process_resume_rewrite_detailed(
            jd_text="岗位需求",
            diagnosis_dict={},
            original_resume_override=json.dumps(BASE, ensure_ascii=False),
            skill_id="custom_resume",
            contract={"output_kind": "resume", "engine": "agent"},
        )
    agent.assert_not_called()
    assert result.structured_resume["moduleOrder"] == BASE["moduleOrder"]
    assert result.structured_resume["moduleTitles"] == BASE["moduleTitles"]


def test_general_skill_uses_the_configured_base_for_module_ids_and_full_prompt():
    payload = SimpleNamespace(
        job_id="recExample",
        resume_record_id="",
        jd_text="岗位需求",
        job_name="工程师",
        include_diagnosis=False,
        skill_id="general",
    )
    with (
        patch(
            "app.automation.db.get_autopilot_config",
            return_value={"rewrite_base_resume_id": "recBase"},
        ),
        patch.object(
            service, "_load_job_diagnosis", AsyncMock(return_value=({"fields": {}}, {}))
        ),
        patch.object(service, "get_skill_contract", return_value={"output_kind": "resume"}),
        patch.object(
            service.feishu_client,
            "get_record",
            AsyncMock(return_value={"fields": {"结构化数据": json.dumps(BASE)}}),
        ) as read,
    ):
        context = asyncio.run(service.resolve_context(payload))
    assert context.module_ids == base_module_ids(BASE)
    assert read.await_args.args[1] == "recBase"
    assert json.loads(context.original_resume_override)["moduleOrder"] == BASE["moduleOrder"]


def test_finalization_writes_the_preassembled_resume_without_markdown_parsing():
    assembled = build_resume_from_base(BASE, MODULE_RESPONSE)
    context = service.SkillRewriteContext(
        clean_rid="recExample",
        target_job_id="recExample",
        src_struct=BASE,
        personal_info=BASE["personalInfo"],
        resume_library_mode=True,
    )
    with (
        patch.object(service, "_archive_artifacts", AsyncMock(return_value=([], ""))),
        patch.object(
            service.feishu_client, "update_record", AsyncMock(return_value=True)
        ) as write,
        patch("ai_agents.markdown_to_json.parse_markdown_to_json") as parse,
    ):
        outcome = asyncio.run(
            service.finalize(
                context,
                RewriteResult(
                    markdown="# 关于我\n新总结",
                    structured_resume=assembled,
                ),
            )
        )
    assert outcome.parsed_json["moduleOrder"] == BASE["moduleOrder"]
    assert outcome.parsed_json["moduleTitles"] == BASE["moduleTitles"]
    assert outcome.parsed_json["personalInfo"] == BASE["personalInfo"]
    assert outcome.parsed_json["customModules"] == assembled["customModules"]
    parse.assert_not_called()
    write.assert_awaited_once()
