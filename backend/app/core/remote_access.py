"""远程访问门卫（0.4.9 外审安全加固）。

背景：后端一旦绑定非回环地址（0.0.0.0 / 局域网 IP），同网段任何人都能直连本 API——
投递记录、配置、飞书密钥明文（/api/settings/reveal）全部裸奔，而 settings/reveal 的
docstring 自身承诺「后端默认仅监听 127.0.0.1」。双保险补齐这一承诺：

1. 启动自检（enforce_remote_access_guard）：绑定非回环 + 未配置访问口令 → 拒绝启动，
   报错给出两条出路（改绑 127.0.0.1，或配置 API 访问口令）；
2. 请求门卫（RemoteAccessGuardMiddleware）：非回环来源一律要求 X-API-Token（或
   Authorization: Bearer）精确匹配，回环免票——桌面壳与本机浏览器零感知。

口令来源（优先级与全仓库一致：settings.json 页面配置 > 环境变量）：
- settings.json 键 API_ACCESS_TOKEN（配置页「访问安全」组，遮罩显示、眼睛按需揭示）
- 环境变量 JOBHUNTER_API_TOKEN

安全边界说明：
- client host 是内核侧 TCP 连接源地址，请求方伪造不了，用它判回环是可靠的；
- 仅两处显式放行：无对端形态（unix socket，连接不出本机）与 "testclient"
  （Starlette TestClient 固定值，ASGI 测试传输不来自真实网栈，全量回归因此无需
  逐用例带口令）；其余非 IP 形态一律 fail-closed 走口令校验；
- 回环判定覆盖 IPv4 映射地址（::ffff:127.0.0.1）：双栈监听下 IPv4 本机连接的
  对端呈现为该形态，不特判会把桌面壳/本机浏览器误拦成 401；
- OPTIONS 预检放行：跨机浏览器部署时预检不携带自定义头，须先放行给 CORS 中间件
  应答，否则带正确口令的真实请求也会被浏览器拦死在预检阶段；
- 反向代理场景：代理与本机回环连接源为 127.0.0.1，天然免票，远程访问的鉴权责任
  在代理层（README「远程访问」一节有说明）。
"""
import ipaddress
import os
import secrets
import sys

from starlette.responses import JSONResponse

_TOKEN_HEADER = b"x-api-token"
_AUTH_HEADER = b"authorization"
_BEARER_PREFIX = b"bearer "


def _resolve_bind_host() -> str:
    """还原 uvicorn 的绑定地址：--host 显式参数 > UVICORN_HOST env > 默认 127.0.0.1。

    兼容 --host 0.0.0.0 与 --host=0.0.0.0 两种写法；pm2/壳/脚本拉起的命令行
    都会出现在 sys.argv，无需额外配置通道。命令行出现多个 --host 时与 uvicorn
    （Click 后者覆盖前者）语义一致：取最后一次出现的值。显式空串保留不回落——
    asyncio 语义下 host="" 表示绑定全部网卡（INADDR_ANY），必须交给暴露判定处理。
    """
    host: str | None = None
    argv = sys.argv
    for i, arg in enumerate(argv):
        if arg == "--host" and i + 1 < len(argv):
            host = argv[i + 1]
        elif arg.startswith("--host="):
            host = arg.split("=", 1)[1]
    if host is None:
        host = os.getenv("UVICORN_HOST") or "127.0.0.1"
    return host


def get_api_access_token() -> str:
    """读取 API 访问口令：settings.json（页面「访问安全」组）> 环境变量 > 空。

    每次调用实时读取（common.config 自带 mtime 缓存），配置页改口令即时生效，
    无需重启。settings.json 不存在或读取异常时回落环境变量，保持可启动性。
    """
    try:
        from common.config import _cfg
        return (_cfg("JOBHUNTER_API_TOKEN", json_key="API_ACCESS_TOKEN") or "").strip()
    except Exception:
        return (os.getenv("JOBHUNTER_API_TOKEN") or "").strip()


def _is_loopback_ip(host: str) -> bool:
    """host 字符串是否回环地址（含 IPv4 映射形态）。

    非 IP 形态一律 False（fail-closed），特例由调用方显式声明。
    双栈监听（--host ::）下 IPv4 连接的对端呈现为 IPv4 映射地址（::ffff:a.b.c.d），
    其 is_loopback 恒 False，必须解包 ipv4_mapped 后再判——否则本机请求会被误判
    为远程来源拦成 401（桌面壳/SSR/本机浏览器全中枪）。
    """
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return False
    if addr.is_loopback:
        return True
    mapped = getattr(addr, "ipv4_mapped", None)
    return bool(mapped and mapped.is_loopback)


def _is_loopback_client(client) -> bool:
    """判定 ASGI client 是否本机来源。

    安全边界：client host 是内核侧连接源地址，请求方伪造不了。仅两处显式放行：
    - 无对端（unix socket / 部分测试传输的 client=None）：连接形态本身不出本机；
    - "testclient"（Starlette TestClient 固定值）：ASGI 测试传输不来自真实网栈，
      全量回归因此无需逐用例带口令。其余非 IP 形态按 fail-closed 处理（走口令校验），
      防未来 uvicorn --proxy-headers 等把非 IP 字符串写入 scope["client"] 形成旁路。
    """
    if not client or not client[0]:
        return True
    host = str(client[0]).strip()
    if host == "testclient":
        return True
    return _is_loopback_ip(host)


def _is_exposed_bind_host(bind_host: str) -> bool:
    """绑定地址是否对非本机开放（与 _is_loopback_client 共用同一回环判定，防散弹漏改）。

    空串按暴露处理：asyncio 绑定语义下 host="" = INADDR_ANY（全部网卡）。
    """
    host = (bind_host or "").strip().lower()
    if host == "localhost":
        return False
    # 主机名形态（非 IP）：仅显式 localhost 放行，其余（含空串/机器名）按暴露处理
    return not _is_loopback_ip(host)


def enforce_remote_access_guard() -> None:
    """启动自检：绑定非回环地址却未配置访问口令时拒绝启动（防局域网/公网裸奔）。

    由 lifespan 最早期调用，uvicorn 会以「Application startup failed」退出，
    PM2/systemd 守护可见失败原因；桌面壳绑 127.0.0.1 永不触发。
    """
    bind_host = _resolve_bind_host()
    if _is_exposed_bind_host(bind_host) and not get_api_access_token():
        raise RuntimeError(
            f"🚨 拒绝启动：当前绑定地址 {bind_host} 会对局域网/公网开放 API，"
            "且未配置访问口令——投递记录、配置与飞书密钥将对外裸奔。两条出路：\n"
            "  ① 改用 --host 127.0.0.1（本机使用，推荐）；\n"
            "  ② 在配置页「访问安全」设置 API 访问口令，或设环境变量 JOBHUNTER_API_TOKEN 后重启。"
        )


def _extract_provided_token(headers) -> bytes:
    """从 ASGI headers 提取请求方口令（原始 bytes）：优先 X-API-Token，其次 Authorization: Bearer。

    返回 bytes 而非 str：secrets.compare_digest 对含非 ASCII 码位的 str 会抛
    TypeError（远程客户端发送 0x80–0xFF 头字节即可把 401 打成 500），bytes 比较对
    任意输入恒安全；配置口令侧以 UTF-8 编码后与之对齐（中文口令按 UTF-8 发送可匹配）。
    """
    for key, val in headers or []:
        if key == _TOKEN_HEADER:
            return val.strip()
    for key, val in headers or []:
        if key == _AUTH_HEADER and val.lower().startswith(_BEARER_PREFIX):
            return val[len(_BEARER_PREFIX):].strip()
    return b""


class RemoteAccessGuardMiddleware:
    """非回环来源的门卫（纯 ASGI，同时覆盖 http 与 websocket scope）。

    - 回环/非 IP 来源：放行（桌面壳、本机浏览器、TestClient、SSR 回源零感知）；
    - OPTIONS 预检：放行给 CORS 中间件应答（见模块 docstring）；
    - 其余远程来源：口令精确匹配（compare_digest 防时序侧信道）才放行；
      未配置口令时一律 401/关闭——宁可全拒，不可裸奔（fail-closed）。
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket") or _is_loopback_client(scope.get("client")):
            await self.app(scope, receive, send)
            return
        if scope["type"] == "http" and scope.get("method") == "OPTIONS":
            await self.app(scope, receive, send)
            return

        token = get_api_access_token()
        provided = _extract_provided_token(scope.get("headers"))
        if token and secrets.compare_digest(provided, token.encode("utf-8")):
            await self.app(scope, receive, send)
            return

        if scope["type"] == "websocket":
            # 未 accept 先 close：ASGI 允许，uvicorn 以 4401 关闭连接
            await send({"type": "websocket.close", "code": 4401})
            return
        response = JSONResponse(
            {"detail": "未授权的远程访问：请在请求头携带 X-API-Token（配置页「访问安全」可设置）"},
            status_code=401,
        )
        await response(scope, receive, send)
