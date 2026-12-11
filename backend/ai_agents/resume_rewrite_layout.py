"""Deterministic resume rewrite protocol bound to the selected base resume."""

from __future__ import annotations

import json
from copy import deepcopy
from typing import Any

_STANDARD_MODULES = {
    "summary": str,
    "workExperience": list,
    "personalProjects": list,
    "education": list,
    "additional": dict,
}


def parse_base_resume(source: Any) -> dict | None:
    """Return a structured base resume from an object or JSON string."""
    if isinstance(source, dict):
        return source
    if not isinstance(source, str) or not source.strip():
        return None
    try:
        value = json.loads(source.lstrip("\ufeff"))
    except (TypeError, json.JSONDecodeError):
        return None
    return value if isinstance(value, dict) else None


def base_module_ids(source: dict) -> tuple[str, ...]:
    """Get the base's ordered module IDs, deriving a stable order for older bases."""
    order = source.get("moduleOrder")
    if not isinstance(order, list) or not order:
        custom = source.get("customModules")
        custom = custom if isinstance(custom, dict) else {}
        order = [
            key for key in (
                "summary", "additional", "workExperience",
                "personalProjects", "education",
            )
            if key in source
        ]
        order.extend(key for key in custom if isinstance(key, str))
    return tuple(dict.fromkeys(
        key for key in order
        if isinstance(key, str) and key and key != "personalInfo"
    ))


def _has_content(value: Any) -> bool:
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, list):
        return any(_has_content(item) for item in value)
    if isinstance(value, dict):
        return any(
            _has_content(item)
            for key, item in value.items()
            if not str(key).startswith("_")
        )
    return value is not None


def _validate_description_items(module_id: str, items: list, *, custom: bool) -> None:
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            raise ValueError(f"模块 {module_id} 第 {index + 1} 项必须是对象")
        if custom and "description" not in item:
            raise ValueError(
                f"自定义模块 {module_id} 第 {index + 1} 项必须包含 description 字符串数组"
            )
        description = item.get("description", [])
        if not isinstance(description, list) or any(
            not isinstance(line, str) for line in description
        ):
            raise ValueError(
                f"模块 {module_id} 第 {index + 1} 项的 description 必须是字符串数组"
            )
        if custom and any(
            not isinstance(item.get(field, ""), str)
            for field in ("title", "company", "years")
        ):
            raise ValueError(
                f"自定义模块 {module_id} 的 title、company、years 必须是字符串"
            )
        if custom and any(
            str(item.get(field) or "").strip()
            for field in ("title", "company", "years")
        ):
            raise ValueError(
                f"自定义模块 {module_id} 的正文必须全部放在 description 中"
            )


def module_output_instructions(source: dict, module_ids: tuple[str, ...]) -> str:
    """Build the strict ID-to-body contract appended to the selected rewrite skill."""
    titles = source.get("moduleTitles")
    titles = titles if isinstance(titles, dict) else {}
    custom = source.get("customModules")
    custom = custom if isinstance(custom, dict) else {}
    module_lines = []
    for module_id in module_ids:
        body = source.get(module_id) if module_id in _STANDARD_MODULES else custom.get(module_id)
        expected = "对象" if module_id in _STANDARD_MODULES and module_id in ("additional",) else (
            "字符串" if module_id == "summary" else "对象数组"
        )
        title = titles.get(module_id)
        title_text = f"（标题：{title}）" if isinstance(title, str) and title else ""
        module_lines.append(
            f"- `{module_id}`{title_text}: 输出类型为{expected}；"
            f"底稿当前{'有内容' if _has_content(body) else '无内容'}"
        )
    return (
        "\n\n## 本次改写的 JSON 输出协议（优先于上述任何 Markdown 或模板示例）\n"
        "你已在用户消息中收到整份候选人底稿、岗位 JD 和诊断信息。一次性综合阅读整份底稿，"
        "只改写下列模块的正文，并且按模块 ID 对应返回。不得拆成多轮逐模块处理。\n"
        "最终只输出一个合法 JSON object，形状必须为 "
        "`{\"modules\": {\"模块ID\": 模块正文}}`。`modules` 的键必须与下列 ID 完全一致，"
        "不能增加、遗漏或重复模块。不要输出 moduleOrder、moduleTitles、personalInfo、Markdown 标题、"
        "代码围栏或解释文字。后端会从所选底稿继承标题、顺序和个人信息。\n"
        "正文类型：summary 是字符串；additional 是对象；workExperience、personalProjects、"
        "education 和自定义模块是对象数组；数组条目的正文必须放在字符串数组 description 中。"
        "自定义模块条目使用空字符串 title/company/years，description 保存逐行正文。"
        "不得将正文挪到其他模块 ID。\n"
        "若底稿某模块没有内容，返回该类型的空值（字符串用空串，对象用空对象，数组用空数组）；"
        "其余模块必须保留实质内容。\n"
        "模块清单：\n"
        + "\n".join(module_lines)
    )


def build_resume_from_base(
    source: dict, response: dict, module_ids: tuple[str, ...] | None = None
) -> dict:
    """Validate the module response and assemble the final resume from the base."""
    if not isinstance(source, dict):
        raise ValueError("所选底稿不是 JSON 对象")
    if not isinstance(response, dict) or not isinstance(response.get("modules"), dict):
        raise ValueError("模型响应必须包含 modules 对象")

    module_ids = module_ids or base_module_ids(source)
    modules = response["modules"]
    expected_ids = set(module_ids)
    actual_ids = set(modules)
    extra = sorted(actual_ids - expected_ids)
    missing = [module_id for module_id in module_ids if module_id not in modules]
    if extra:
        raise ValueError(f"模型响应包含底稿之外的模块 ID：{'、'.join(extra)}")
    if missing:
        raise ValueError(f"模型响应缺少底稿模块 ID：{'、'.join(missing)}")

    source_custom = source.get("customModules")
    source_custom = source_custom if isinstance(source_custom, dict) else {}
    result = deepcopy(source)
    result["moduleOrder"] = list(source.get("moduleOrder") or module_ids)
    titles = source.get("moduleTitles")
    result["moduleTitles"] = deepcopy(titles) if isinstance(titles, dict) else {}
    custom_modules = deepcopy(source_custom)
    result["customModules"] = custom_modules

    for module_id in module_ids:
        body = modules[module_id]
        expected_type = _STANDARD_MODULES.get(module_id, list)
        if not isinstance(body, expected_type):
            raise ValueError(
                f"模块 {module_id} 正文类型错误，期望 "
                f"{expected_type.__name__}，实际 {type(body).__name__}"
            )
        if module_id in ("workExperience", "personalProjects", "education"):
            if module_id == "education":
                for index, item in enumerate(body):
                    if not isinstance(item, dict):
                        raise ValueError(
                            f"模块 education 第 {index + 1} 项必须是对象"
                        )
                    description = item.get("description")
                    if description is not None and not isinstance(description, str):
                        raise ValueError(
                            f"模块 education 第 {index + 1} 项的 description 必须是字符串"
                        )
            else:
                _validate_description_items(module_id, body, custom=False)
        elif module_id == "additional":
            for key in ("technicalSkills", "languages", "certificationsTraining"):
                value = body.get(key, [])
                if not isinstance(value, list) or any(not isinstance(line, str) for line in value):
                    raise ValueError(f"模块 additional 的 {key} 必须是字符串数组")
            if not isinstance(body.get("skillOverview", ""), str):
                raise ValueError("模块 additional 的 skillOverview 必须是字符串")
        elif module_id not in _STANDARD_MODULES:
            _validate_description_items(module_id, body, custom=True)

        source_body = source.get(module_id) if module_id in _STANDARD_MODULES else source_custom.get(module_id)
        if _has_content(source_body) and not _has_content(body):
            title = result["moduleTitles"].get(module_id) or module_id
            raise ValueError(f"底稿模块「{title}」原本有内容，改写结果为空")

        if module_id in _STANDARD_MODULES:
            result[module_id] = body
        else:
            custom_modules[module_id] = body

    return result
