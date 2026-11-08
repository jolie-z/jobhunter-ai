"""联系方式脱敏回归（0.4.9 外审安全加固）。

覆盖外审发现的两处隐私缺口：
1. resume_parser 只扫前 1000 字符——正文（1000 字符之外）里的手机号/邮箱
   原样进入大模型 Prompt（「半脱敏」缝隙）；
2. feishu_service 读「结构化数据」遇非法 JSON 时原样返回 raw_text——
   personalInfo（手机/邮箱明文）绕过成功路径的 pop("personalInfo") 直达大模型。
"""
import asyncio

from app.core.resume_parser import (
    CONTACT_MASK,
    extract_and_truncate_personal_info,
    scrub_contact_info,
)
from app.services import feishu_service

PHONE = "13812345678"
EMAIL = "feiwang@example.com"


def _fake_feishu_response(payload: dict):
    class _Resp:
        def raise_for_status(self):
            return None

        def json(self):
            return payload

    return _Resp()


# ---------- scrub_contact_info 基础行为 ----------

def test_scrub_masks_phone_email_wechat():
    text = f"联系我：{PHONE}，邮箱 {EMAIL}，微信：zhangsan_01"
    scrubbed = scrub_contact_info(text)
    assert PHONE not in scrubbed
    assert EMAIL not in scrubbed
    assert "zhangsan_01" not in scrubbed
    assert scrubbed.count(CONTACT_MASK) == 3


def test_scrub_preserves_plain_resume_text():
    text = "工作经历：负责核心业务系统，带 5 人团队，业绩增长 300%"
    assert scrub_contact_info(text) == text


def test_scrub_empty_text_noop():
    assert scrub_contact_info("") == ""


# ---------- R2 审查修复回归（微信号 JSON/变体形态 + email 字符类） ----------

def test_scrub_wechat_json_key_value_form():
    # 损坏 JSON 降级场景：`"wechat": "..."` 键值对整体擦除（自由文本分隔集不含引号会漏）
    text = '{"name": "张三", "wechat": "zhangsan_01", "phone": "13812345678"}'
    scrubbed = scrub_contact_info(text)
    assert "zhangsan_01" not in scrubbed
    assert "13812345678" not in scrubbed


def test_scrub_wechat_json_empty_value_does_not_swallow_next_key():
    # 空值 `""` 不得回溯误吞后续键名：phone 键与值必须完好保留
    text = '{"wechat": "", "phone": "13812345678", "email": "a@b.com"}'
    scrubbed = scrub_contact_info(text)
    assert '"phone": "【联系方式已脱敏】"' in scrubbed
    assert '"email": "【联系方式已脱敏】"' in scrubbed
    assert "phone" in scrubbed and "email" in scrubbed


def test_scrub_wechat_free_text_variants():
    # 微信号：xxx（"号"字）/ **微信**：xxx（Markdown 加粗）/ wechat: xxx（JSON 风格冒号）
    for text in ("微信号：zhangsan_01", "**微信**：zhangsan_01", "wechat: zhangsan_01", "WeChat：zhangsan_01"):
        scrubbed = scrub_contact_info(text)
        assert "zhangsan_01" not in scrubbed, f"漏擦: {text}"


def test_scrub_email_does_not_swallow_adjacent_text():
    # email 字符类修复回归：`-` 必须是字面量，紧邻前文（URL 逗号分隔）不得被吞进掩码
    text = "主页 https://github.com/u/r,email:a@b.com 结尾"
    scrubbed = scrub_contact_info(text)
    assert "https://github.com/u/r" in scrubbed
    assert "a@b.com" not in scrubbed


def test_scrub_plain_email_extraction_still_works():
    # 字符类修复不得破坏常规邮箱提取/擦除（含 Markdown 转义下划线形态）
    for text in ("邮箱 feiwang@example.com 保持", "fei\\_wang@example.com 保持"):
        scrubbed = scrub_contact_info(text)
        assert "@example.com" not in scrubbed, f"漏擦: {text}"
        assert "保持" in scrubbed


# ---------- extract_and_truncate_personal_info 全文兜底 ----------

def test_contact_info_in_body_beyond_1000_chars_is_masked():
    # 头部只放姓名（无联系方式锚点），联系方式藏在 1000 字符之后的正文里
    body_padding = "项目经历描述。" * 150  # > 1000 字符
    raw = f"姓名：张三\n{body_padding}\n电话：{PHONE} 邮箱：{EMAIL}"
    info, safe_text = extract_and_truncate_personal_info(raw)

    assert len(raw) > 1000
    assert PHONE not in safe_text
    assert EMAIL not in safe_text
    assert CONTACT_MASK in safe_text


def test_contact_info_in_header_still_extracted_and_masked():
    raw = f"张三\n{PHONE}\n{EMAIL}\n个人总结：认真负责"
    info, safe_text = extract_and_truncate_personal_info(raw)

    assert info["phone"] == PHONE
    assert info["email"] == EMAIL
    assert PHONE not in safe_text
    assert EMAIL not in safe_text


# ---------- feishu_service JSON 解析失败降级路径 ----------

def _run(coro):
    return asyncio.run(coro)


def test_get_active_resume_fallback_scrubs_contact(monkeypatch):
    # 结构化数据不是合法 JSON（纯文本简历场景）→ 不得原样返回
    raw_field = f"张三的简历，手机 {PHONE}，邮箱 {EMAIL}，五年经验"
    payload = {"data": {"items": [{"fields": {"结构化数据": raw_field}}]}}
    monkeypatch.setattr(feishu_service, "get_tenant_access_token", lambda: "tok")
    monkeypatch.setattr(
        feishu_service, "safe_feishu_request",
        lambda *args, **kwargs: _fake_feishu_response(payload),
    )

    result = _run(asyncio.to_thread(feishu_service.get_active_resume_from_feishu))

    assert PHONE not in result
    assert EMAIL not in result
    assert CONTACT_MASK in result
    assert "五年经验" in result  # 正文保留，降级不影响可用性


def test_get_resume_text_by_id_fallback_scrubs_contact(monkeypatch):
    raw_field = f"李四的简历，手机 {PHONE}，邮箱 {EMAIL}"
    payload = {"code": 0, "data": {"record": {"fields": {"结构化数据": raw_field}}}}
    monkeypatch.setattr(feishu_service, "get_tenant_access_token", lambda: "tok")
    monkeypatch.setattr(
        feishu_service, "safe_feishu_request",
        lambda *args, **kwargs: _fake_feishu_response(payload),
    )

    result = feishu_service.get_resume_text_by_id("recXXX")

    assert PHONE not in result
    assert EMAIL not in result
    assert CONTACT_MASK in result


def test_get_resume_text_by_id_fallback_scrubs_wechat_json_form(monkeypatch):
    # R2 审查场景：损坏 JSON（故意去掉末尾花括号触发 JSONDecodeError）里
    # personalInfo 的微信号是 JSON 键值形态，必须走降级分支并被擦除
    raw_field = '{"name": "李四", "personalInfo": {"phone": "13812345678", "wechat": "lisi_weixin"}, "exp": "五年"'
    payload = {"code": 0, "data": {"record": {"fields": {"结构化数据": raw_field}}}}
    monkeypatch.setattr(feishu_service, "get_tenant_access_token", lambda: "tok")
    monkeypatch.setattr(
        feishu_service, "safe_feishu_request",
        lambda *args, **kwargs: _fake_feishu_response(payload),
    )

    result = feishu_service.get_resume_text_by_id("recXXX")

    assert "lisi_weixin" not in result
    assert "13812345678" not in result
    assert CONTACT_MASK in result
    assert "五年" in result  # 正文保留


def test_get_active_resume_success_path_still_pops_personal_info(monkeypatch):
    # 正常路径回归：personalInfo 被 pop，联系方式不进返回值
    import json as _json

    structured = {
        "personalInfo": {"name": "张三", "phone": PHONE, "email": EMAIL},
        "education": {"school": "某某大学"},
    }
    payload = {"data": {"items": [{"fields": {"结构化数据": _json.dumps(structured, ensure_ascii=False)}}]}}
    monkeypatch.setattr(feishu_service, "get_tenant_access_token", lambda: "tok")
    monkeypatch.setattr(
        feishu_service, "safe_feishu_request",
        lambda *args, **kwargs: _fake_feishu_response(payload),
    )

    result = _run(asyncio.to_thread(feishu_service.get_active_resume_from_feishu))

    data = _json.loads(result)
    assert "personalInfo" not in data
    assert data["education"]["school"] == "某某大学"
