"""Bind resume rewrite sections to the selected base's module IDs."""

import re

_MODULE_HEADING = re.compile(
    r"^##[ \t]+(.+?)[ \t]+<!-- jobhunter-module:([^<>\r\n]+) -->[ \t]*\r?$",
    re.MULTILINE,
)
_STANDARD_MODULES = {
    "summary": str,
    "workExperience": list,
    "personalProjects": list,
    "education": list,
    "additional": dict,
}


def base_module_ids(source: dict) -> tuple[str, ...]:
    order = source.get("moduleOrder")
    if not isinstance(order, list):
        return ()
    return tuple(dict.fromkeys(
        key for key in order if isinstance(key, str) and key and key != "personalInfo"
    ))


def keyed_heading_instructions(module_ids: tuple[str, ...]) -> str:
    headings = "\n".join(f"- `<!-- jobhunter-module:{key} -->`" for key in module_ids)
    return (
        "## 定稿模块编号（优先于模板中的示例格式）\n"
        "按以下顺序，每个模块输出一次。在相应二级标题的同一行末尾添加对应编号，"
        "格式为 `## 原模块标题 <!-- jobhunter-module:模块ID -->`。"
        "编号取自原简历字段，自定义模块取自 customModules。正文只改写该编号对应的底稿内容，"
        "不要把内容挪到其他编号下，也不要新增模块。三、四级标题保留原格式。"
        "底稿模块没有正文时，输出带编号的标题即可。\n"
        f"{headings}"
    )


def split_keyed_resume(markdown: str, module_ids: tuple[str, ...]) -> dict[str, tuple[str, str]]:
    """Read explicit IDs from the draft, rejecting missing, extra or repeated modules."""
    matches = list(_MODULE_HEADING.finditer(markdown))
    sections = {}
    if matches and markdown[:matches[0].start()].strip():
        raise ValueError("改写结果在首个模块编号之前包含未归属的正文")
    for index, match in enumerate(matches):
        title, key = match.groups()
        if key not in module_ids or key in sections:
            raise ValueError(f"改写结果有多余或重复的模块编号：{key}")
        end = matches[index + 1].start() if index + 1 < len(matches) else len(markdown)
        body = markdown[match.end():end].strip()
        if re.search(r"^#{1,2}[ \t]", body, re.MULTILINE):
            raise ValueError(f"改写结果在模块 {key} 下包含未编号的章节")
        sections[key] = (title.strip(), body)
    missing = [key for key in module_ids if key not in sections]
    if missing:
        raise ValueError(f"改写结果缺少模块编号：{'、'.join(missing)}")
    return sections


def build_resume_from_base(source: dict, parsed: dict, module_ids: tuple[str, ...]) -> dict:
    """Use the base's layout verbatim and copy each parsed body by its module ID."""
    if not isinstance(parsed, dict) or "error" in parsed:
        raise ValueError("改写正文解析失败")
    source_custom = source.get("customModules")
    parsed_custom = parsed.get("customModules")
    source_custom = source_custom if isinstance(source_custom, dict) else {}
    parsed_custom = parsed_custom if isinstance(parsed_custom, dict) else {}
    titles = source.get("moduleTitles")
    resume = {
        "moduleOrder": list(source["moduleOrder"]),
        "moduleTitles": dict(titles) if isinstance(titles, dict) else {},
        "summary": "",
        "workExperience": [],
        "personalProjects": [],
        "education": [],
        "additional": {"technicalSkills": [], "languages": [], "certificationsTraining": []},
        "customModules": {},
    }
    for key in module_ids:
        is_custom = key not in _STANDARD_MODULES
        expected_type = _STANDARD_MODULES.get(key, list)
        original = (source_custom if is_custom else source).get(key)
        body = (parsed_custom if is_custom else parsed).get(key)
        if body is None and not _has_content(original):
            continue
        if not isinstance(body, expected_type) or (_has_content(original) and not _has_content(body)):
            raise ValueError(f"改写结果缺少有效的模块正文：{resume['moduleTitles'].get(key) or key}")
        target = resume["customModules"] if is_custom else resume
        target[key] = body
    return resume


def _has_content(value) -> bool:
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, list):
        return any(_has_content(item) for item in value)
    if isinstance(value, dict):
        return any(_has_content(item) for key, item in value.items() if not key.startswith("_"))
    return False
