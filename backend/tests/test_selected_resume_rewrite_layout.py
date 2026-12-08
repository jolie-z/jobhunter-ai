import asyncio
import json
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import AsyncMock, patch

from ai_agents.engine_facade import RewriteResult
from ai_agents.resume_rewrite_layout import base_module_ids, build_resume_from_base, split_keyed_resume
from app.strategy import skill_rewrite_service as service


BASE = {
    "moduleOrder": ["custom_42", "workExperience", "summary"],
    "moduleTitles": {"custom_42": "个人作品", "workExperience": "职业履历", "summary": "关于我"},
    "customModules": {"custom_42": [{"title": "旧作品"}]},
    "workExperience": [{"title": "工程师"}],
    "summary": "旧总结",
}
MARKDOWN = """## Summary <!-- jobhunter-module:summary -->
新总结

## Portfolio <!-- jobhunter-module:custom_42 -->
### 新作品

## Work <!-- jobhunter-module:workExperience -->
### 新工作描述"""
PARSED = {
    "moduleOrder": ["summary", "workExperience", "additional", "custom_42"],
    "moduleTitles": {"summary": "模型标题"},
    "summary": "新总结",
    "workExperience": [{"title": "新工作描述"}],
    "additional": {"technicalSkills": ["新加模块"]},
    "customModules": {"custom_42": [{"title": "新作品"}], "extra": [{"title": "新加模块"}]},
}


class TestSelectedResumeRewriteLayout(TestCase):
    def test_general_skill_uses_the_configured_base_to_activate_id_matching(self):
        payload = SimpleNamespace(
            job_id="recExample", resume_record_id="", jd_text="岗位需求",
            job_name="工程师", include_diagnosis=False, skill_id="general",
        )
        with patch("app.automation.db.get_autopilot_config", return_value={"rewrite_base_resume_id": "recBase"}), \
             patch.object(service, "_load_job_diagnosis", AsyncMock(return_value=({"fields": {}}, {}))), \
             patch.object(service, "get_skill_contract", return_value={"output_kind": "resume"}), \
             patch.object(service.feishu_client, "get_record", AsyncMock(
                 return_value={"fields": {"结构化数据": json.dumps(BASE)}}
             )) as read:
            context = asyncio.run(service.resolve_context(payload))
        self.assertEqual(context.module_ids, base_module_ids(BASE))
        self.assertEqual(read.await_args.args[1], "recBase")

    def test_finalization_uses_id_bound_bodies_and_exact_base_layout(self):
        context = service.SkillRewriteContext(
            clean_id="recExample",
            target_job_id="recExample",
            src_struct=BASE,
            module_ids=base_module_ids(BASE),
        )
        with patch.object(service, "parse_markdown_to_json", return_value=PARSED) as parse, \
             patch.object(service, "_archive_artifacts", AsyncMock(return_value=([], ""))), \
             patch.object(service.feishu_client, "update_record", AsyncMock(return_value=True)) as write:
            outcome = asyncio.run(service.finalize(context, RewriteResult(markdown=MARKDOWN)))
        self.assertEqual(parse.call_args.kwargs["module_sections"], {
            "summary": "新总结",
            "custom_42": "### 新作品",
            "workExperience": "### 新工作描述",
        })
        self.assertEqual(outcome.parsed_json["moduleOrder"], BASE["moduleOrder"])
        self.assertEqual(outcome.parsed_json["moduleTitles"], BASE["moduleTitles"])
        self.assertEqual(outcome.parsed_json["customModules"], {"custom_42": [{"title": "新作品"}]})
        self.assertEqual(outcome.parsed_json["workExperience"], [{"title": "新工作描述"}])
        self.assertEqual(outcome.parsed_json["additional"]["technicalSkills"], [])
        self.assertTrue(outcome.markdown.startswith("## 个人作品\n### 新作品"))
        self.assertNotIn("jobhunter-module", outcome.markdown)
        write.assert_awaited_once()

    def test_equal_number_with_the_wrong_ids_is_rejected(self):
        incorrect = MARKDOWN.replace("jobhunter-module:summary", "jobhunter-module:additional")
        with self.assertRaises(ValueError):
            split_keyed_resume(incorrect, base_module_ids(BASE))

    def test_repeat_id_or_unnumbered_section_is_rejected(self):
        for suffix in ("\n## Profile <!-- jobhunter-module:summary -->", "\n## Extra\nNew content"):
            with self.subTest(suffix=suffix), self.assertRaises(ValueError):
                split_keyed_resume(MARKDOWN + suffix, base_module_ids(BASE))

    def test_previously_nonempty_body_may_not_be_erased(self):
        for changed in ({"summary": " "}, {"customModules": {"custom_42": [{}]}}):
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                build_resume_from_base(BASE, {**PARSED, **changed}, base_module_ids(BASE))
