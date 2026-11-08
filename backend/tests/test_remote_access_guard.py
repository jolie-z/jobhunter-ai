"""远程访问门卫回归（app/core/remote_access.py，0.4.9 外审安全加固）。

覆盖：
1. 绑定地址解析（--host 两种写法 / env / 默认值）；
2. 暴露判定（回环放行、通配/局域网/主机名按暴露处理）；
3. 启动自检（暴露 + 无口令 → 拒绝启动）；
4. 请求门卫（远程必须带口令、回环/非 IP 形态免票、OPTIONS 预检放行）。
"""
import asyncio
import sys

import httpx
import pytest
from fastapi import FastAPI

from app.core import remote_access
from app.core.remote_access import (
    RemoteAccessGuardMiddleware,
    _is_exposed_bind_host,
    _resolve_bind_host,
    enforce_remote_access_guard,
    get_api_access_token,
)


def _run(coro):
    return asyncio.run(coro)


# ---------- 绑定地址解析 ----------

def test_resolve_bind_host_explicit_arg(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"])
    assert _resolve_bind_host() == "0.0.0.0"


def test_resolve_bind_host_equals_form(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["uvicorn", "--host=192.168.1.5"])
    assert _resolve_bind_host() == "192.168.1.5"


def test_resolve_bind_host_last_occurrence_wins(monkeypatch):
    # 与 uvicorn（Click 后者覆盖前者）语义一致：脚本预设 --host 后被外部追加覆盖时，
    # 启动自检必须按真实生效值判定，不能早退取第一个
    monkeypatch.setattr(sys, "argv", ["uvicorn", "--host", "127.0.0.1", "--host", "0.0.0.0"])
    assert _resolve_bind_host() == "0.0.0.0"


def test_resolve_bind_host_default_is_loopback(monkeypatch):
    monkeypatch.delenv("UVICORN_HOST", raising=False)
    monkeypatch.setattr(sys, "argv", ["uvicorn", "app.main:app"])
    assert _resolve_bind_host() == "127.0.0.1"


def test_resolve_bind_host_env_fallback(monkeypatch):
    monkeypatch.setenv("UVICORN_HOST", "0.0.0.0")
    monkeypatch.setattr(sys, "argv", ["uvicorn", "app.main:app"])
    assert _resolve_bind_host() == "0.0.0.0"


# ---------- 暴露判定 ----------

@pytest.mark.parametrize("host,exposed", [
    ("0.0.0.0", True),
    ("::", True),
    ("192.168.1.5", True),
    ("mymachine.local", True),
    ("127.0.0.1", False),
    ("::1", False),
    ("::ffff:127.0.0.1", False),
    ("localhost", False),
    ("", True),  # 空串 = INADDR_ANY（全部网卡），按暴露处理
])
def test_is_exposed_bind_host(host, exposed):
    assert _is_exposed_bind_host(host) is exposed


def test_resolve_bind_host_explicit_empty_string_preserved(monkeypatch):
    # 显式 --host "" 不得回落 127.0.0.1：asyncio 语义下空串 = INADDR_ANY（全部网卡）
    monkeypatch.setattr(sys, "argv", ["uvicorn", "--host", ""])
    assert _resolve_bind_host() == ""


def test_guard_rejects_empty_bind_host_without_token(monkeypatch):
    # --host ""（INADDR_ANY）+ 无口令 → 必须拒绝启动，与 0.0.0.0 同罪
    monkeypatch.setattr(sys, "argv", ["uvicorn", "--host", ""])
    monkeypatch.setattr(remote_access, "get_api_access_token", lambda: "")
    with pytest.raises(RuntimeError, match="拒绝启动"):
        enforce_remote_access_guard()


# ---------- 启动自检 ----------

def test_guard_rejects_exposed_bind_without_token(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["uvicorn", "--host", "0.0.0.0"])
    monkeypatch.setattr(remote_access, "get_api_access_token", lambda: "")
    with pytest.raises(RuntimeError, match="拒绝启动"):
        enforce_remote_access_guard()


def test_guard_allows_exposed_bind_with_token(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["uvicorn", "--host", "0.0.0.0"])
    monkeypatch.setattr(remote_access, "get_api_access_token", lambda: "secret-token")
    enforce_remote_access_guard()  # 不抛即通过


def test_guard_allows_loopback_bind_without_token(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["uvicorn", "--host", "127.0.0.1"])
    monkeypatch.setattr(remote_access, "get_api_access_token", lambda: "")
    enforce_remote_access_guard()  # 桌面壳/本机部署永不拦截


# ---------- 口令读取 ----------

def test_get_token_prefers_settings_json(monkeypatch):
    # _cfg 自带 settings.json > env 优先级，patch 数据源验证真实链路
    monkeypatch.setattr(
        "common.config._load_settings_json",
        lambda: {"API_ACCESS_TOKEN": "from-json"},
    )
    monkeypatch.setenv("JOBHUNTER_API_TOKEN", "from-env")
    assert get_api_access_token() == "from-json"


def test_get_token_falls_back_to_env(monkeypatch):
    monkeypatch.setattr("common.config._load_settings_json", lambda: {})
    monkeypatch.setenv("JOBHUNTER_API_TOKEN", "from-env")
    assert get_api_access_token() == "from-env"


def test_get_token_strips_whitespace(monkeypatch):
    monkeypatch.setattr("common.config._cfg", lambda *a, **k: "  tok  ")
    assert get_api_access_token() == "tok"


# ---------- 请求门卫（httpx ASGI 直连，client 指定真实来源 IP） ----------

def _make_app() -> FastAPI:
    app = FastAPI()
    app.add_middleware(RemoteAccessGuardMiddleware)

    @app.get("/ping")
    async def ping():
        return {"ok": True}

    return app


def _request(path: str, client_host: str, headers: dict | None = None):
    transport = httpx.ASGITransport(app=_make_app(), client=(client_host, 5000))
    headers = headers or {}

    async def scenario():
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
            return await c.get(path, headers=headers)

    return _run(scenario())


def test_remote_without_token_gets_401(monkeypatch):
    monkeypatch.setattr(remote_access, "get_api_access_token", lambda: "secret")
    resp = _request("/ping", "192.168.1.50")
    assert resp.status_code == 401


def test_remote_with_wrong_token_gets_401(monkeypatch):
    monkeypatch.setattr(remote_access, "get_api_access_token", lambda: "secret")
    resp = _request("/ping", "192.168.1.50", headers={"X-API-Token": "wrong"})
    assert resp.status_code == 401


def test_remote_with_correct_token_passes(monkeypatch):
    monkeypatch.setattr(remote_access, "get_api_access_token", lambda: "secret")
    resp = _request("/ping", "192.168.1.50", headers={"X-API-Token": "secret"})
    assert resp.status_code == 200
    assert resp.json() == {"ok": True}


def test_remote_with_bearer_token_passes(monkeypatch):
    monkeypatch.setattr(remote_access, "get_api_access_token", lambda: "secret")
    resp = _request("/ping", "192.168.1.50", headers={"Authorization": "Bearer secret"})
    assert resp.status_code == 200


def test_remote_without_any_configured_token_fails_closed(monkeypatch):
    # fail-closed：远程来源 + 未配置口令 → 一律 401，宁可全拒不裸奔
    monkeypatch.setattr(remote_access, "get_api_access_token", lambda: "")
    resp = _request("/ping", "192.168.1.50")
    assert resp.status_code == 401


def test_loopback_client_passes_without_token(monkeypatch):
    monkeypatch.setattr(remote_access, "get_api_access_token", lambda: "")
    resp = _request("/ping", "127.0.0.1")
    assert resp.status_code == 200


def test_non_ip_client_treated_as_local(monkeypatch):
    # ASGI 测试传输（TestClient client host = "testclient"）等非 IP 形态视同本机，
    # 保证既有全量回归无需逐用例带口令
    monkeypatch.setattr(remote_access, "get_api_access_token", lambda: "")
    resp = _request("/ping", "testclient")
    assert resp.status_code == 200


def test_options_preflight_passes_guard(monkeypatch):
    # 跨机浏览器部署：预检不携带自定义头，必须放行给 CORS 应答（405=已过门卫到路由层）
    monkeypatch.setattr(remote_access, "get_api_access_token", lambda: "secret")
    transport = httpx.ASGITransport(app=_make_app(), client=("192.168.1.50", 5000))

    async def scenario():
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
            return await c.options("/ping")

    resp = _run(scenario())
    assert resp.status_code == 405


# ---------- R1 审查修复回归（gemini-4-argon-high round1 P1/P2） ----------

def test_ipv4_mapped_loopback_client_passes(monkeypatch):
    # 双栈监听（--host ::）下本机 IPv4 连接的对端呈现为 ::ffff:127.0.0.1，
    # 不特判会把桌面壳/本机浏览器误拦成 401
    monkeypatch.setattr(remote_access, "get_api_access_token", lambda: "")
    resp = _request("/ping", "::ffff:127.0.0.1")
    assert resp.status_code == 200


def test_ipv4_mapped_remote_client_still_blocked(monkeypatch):
    # 映射形态的局域网地址同样必须拦截，防特判放太宽
    monkeypatch.setattr(remote_access, "get_api_access_token", lambda: "secret")
    resp = _request("/ping", "::ffff:192.168.1.50")
    assert resp.status_code == 401


def test_non_ascii_token_header_returns_401_not_500(monkeypatch):
    # secrets.compare_digest 对非 ASCII str 抛 TypeError（401 变 500）：
    # 改 bytes 比较后，任意 header 字节（0x80-0xFF 攻击形态）都安全走不匹配分支。
    # httpx 侧需直接传 bytes（str header 会被 httpx 的 ascii 编码先行拦下，到不了 ASGI）
    monkeypatch.setattr(remote_access, "get_api_access_token", lambda: "secret")
    resp = _request("/ping", "192.168.1.50", headers={"X-API-Token": "tökën-\xff".encode("latin-1")})
    assert resp.status_code == 401


def test_non_ascii_configured_token_matches_utf8_header(monkeypatch):
    # 配置口令含中文/全角时：UTF-8 编码的 header 可正常匹配，不再 500
    monkeypatch.setattr(remote_access, "get_api_access_token", lambda: "口令_TOKEN")
    resp = _request("/ping", "192.168.1.50", headers={"X-API-Token": "口令_TOKEN".encode("utf-8")})
    assert resp.status_code == 200


def test_non_ip_client_other_than_testclient_fails_closed(monkeypatch):
    # 仅显式放行 "testclient"；未来 --proxy-headers 等把非 IP 字符串写入
    # scope["client"] 时必须走口令校验，不得形成旁路
    monkeypatch.setattr(remote_access, "get_api_access_token", lambda: "")
    resp = _request("/ping", "unknown")
    assert resp.status_code == 401


# ---------- 真实 app.main 集成（防 main.py 漏注册/顺序错配单测测不出） ----------

def test_real_app_remote_without_token_gets_401(monkeypatch):
    pytest.importorskip("app.main")
    from app import main as app_main

    monkeypatch.setattr(remote_access, "get_api_access_token", lambda: "secret")
    transport = httpx.ASGITransport(app=app_main.app, client=("192.168.1.50", 5000))

    async def scenario():
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
            return await c.get("/api/v1/openapi.json")

    resp = _run(scenario())
    assert resp.status_code == 401


def test_real_app_remote_with_token_passes(monkeypatch):
    pytest.importorskip("app.main")
    from app import main as app_main

    monkeypatch.setattr(remote_access, "get_api_access_token", lambda: "secret")
    transport = httpx.ASGITransport(app=app_main.app, client=("192.168.1.50", 5000))

    async def scenario():
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
            return await c.get("/api/v1/openapi.json", headers={"X-API-Token": "secret"})

    resp = _run(scenario())
    assert resp.status_code == 200
