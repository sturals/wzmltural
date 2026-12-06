from hashlib import sha256
from hmac import compare_digest, new as hmac_new
from importlib import import_module
from json import loads
from os import environ
from time import time
from urllib.parse import parse_qsl, quote

from aiohttp.client_exceptions import ClientError
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates

router = APIRouter()
templates = Jinja2Templates(directory="web/templates/")

BOT_API_PORT = environ.get("BOT_API_PORT", "") or "8092"
BOT_API_BASE = f"http://127.0.0.1:{BOT_API_PORT}"
_INIT_DATA_TTL = 86400


def _load_tma_config():
    try:
        cfg = import_module("config")
    except ModuleNotFoundError:
        cfg = None
    bot_token = environ.get("BOT_TOKEN", "") or (
        getattr(cfg, "BOT_TOKEN", "") if cfg else ""
    )
    access_pwd = environ.get("WEB_ACCESS_PASSWORD", "") or (
        getattr(cfg, "WEB_ACCESS_PASSWORD", "") if cfg else ""
    )
    owner_raw = environ.get("OWNER_ID", "") or (
        getattr(cfg, "OWNER_ID", 0) if cfg else 0
    )
    try:
        owner_id = int(owner_raw or 0)
    except (TypeError, ValueError):
        owner_id = 0
    return str(bot_token).strip(), str(access_pwd).strip(), owner_id


def verify_telegram_init_data(init_data: str) -> int:
    if not init_data:
        raise HTTPException(status_code=401, detail="Missing Telegram initData")

    bot_token, _, owner_id = _load_tma_config()
    if not bot_token:
        raise HTTPException(status_code=500, detail="BOT_TOKEN not configured")

    parsed = dict(parse_qsl(init_data, keep_blank_values=True))
    received_hash = parsed.pop("hash", "")
    if not received_hash:
        raise HTTPException(status_code=401, detail="Missing initData hash")

    auth_date = int(parsed.get("auth_date") or 0)
    if not auth_date or abs(time() - auth_date) > _INIT_DATA_TTL:
        raise HTTPException(status_code=401, detail="initData expired")

    data_check = "\n".join(f"{k}={v}" for k, v in sorted(parsed.items()))
    secret_key = hmac_new(b"WebAppData", bot_token.encode("utf-8"), sha256).digest()
    expected_hash = hmac_new(
        secret_key, data_check.encode("utf-8"), sha256
    ).hexdigest()

    if not compare_digest(expected_hash, received_hash):
        raise HTTPException(status_code=403, detail="Invalid Telegram signature")

    try:
        user_obj = loads(parsed.get("user") or "{}")
        uid = int(user_obj.get("id") or 0)
    except (TypeError, ValueError):
        uid = 0

    if not uid:
        raise HTTPException(status_code=403, detail="Missing Telegram user")

    return uid


def _require_uid(request: Request) -> int:
    init_data = request.headers.get("X-Telegram-Init-Data", "")
    return verify_telegram_init_data(init_data)


async def _proxy_bot(method: str, path: str, json_body: dict | None = None):
    import web.wserver as ws

    _, access_pwd, _ = _load_tma_config()
    headers = {"X-Internal-Secret": access_pwd}
    session = ws.http_session
    if session is None:
        raise HTTPException(status_code=503, detail="Web session not ready")
    try:
        async with session.request(
            method, f"{BOT_API_BASE}{path}", json=json_body, headers=headers
        ) as resp:
            data = await resp.json(content_type=None)
            return JSONResponse(data, status_code=resp.status)
    except (ClientError, TimeoutError):
        raise HTTPException(status_code=503, detail="Bot backend unavailable")


@router.get("/webapp", response_class=HTMLResponse)
async def webapp_page(request: Request):
    return templates.TemplateResponse(
        request,
        "webapp.html",
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
            "Pragma": "no-cache",
        },
    )


@router.get("/api/tma/session")
async def tma_session(request: Request, sid: str = ""):
    uid = _require_uid(request)
    if not sid:
        raise HTTPException(status_code=400, detail="Missing sid")
    return await _proxy_bot("GET", f"/internal/session/{quote(sid, safe='')}?uid={uid}")


@router.get("/api/tma/user")
async def tma_user(request: Request):
    uid = _require_uid(request)
    return await _proxy_bot("GET", f"/internal/user?uid={uid}")


@router.get("/api/tma/rclone/remotes")
async def tma_rclone_remotes(request: Request):
    uid = _require_uid(request)
    return await _proxy_bot("GET", f"/internal/rclone/remotes?uid={uid}")


@router.get("/api/tma/rclone/dirs")
async def tma_rclone_dirs(request: Request, remote: str = "", path: str = ""):
    uid = _require_uid(request)
    return await _proxy_bot(
        "GET",
        f"/internal/rclone/dirs?uid={uid}&remote={quote(remote, safe='')}&path={quote(path, safe='')}",
    )


@router.get("/api/tma/queue")
async def tma_queue(request: Request):
    uid = _require_uid(request)
    return await _proxy_bot("GET", f"/internal/queue?uid={uid}")


@router.post("/api/tma/task/cancel")
async def tma_task_cancel(request: Request):
    uid = _require_uid(request)
    body = await request.json()
    body["uid"] = uid
    return await _proxy_bot("POST", "/internal/task/cancel", json_body=body)


@router.post("/api/tma/preset")
async def tma_preset(request: Request):
    uid = _require_uid(request)
    body = await request.json()
    body["uid"] = uid
    return await _proxy_bot("POST", "/internal/preset", json_body=body)


@router.post("/api/tma/start")
async def tma_start(request: Request):
    uid = _require_uid(request)
    body = await request.json()
    body["uid"] = uid
    return await _proxy_bot("POST", "/internal/start", json_body=body)


@router.get("/api/tma/settings")
async def tma_get_settings(request: Request):
    uid = _require_uid(request)
    return await _proxy_bot("GET", f"/internal/settings?uid={uid}")


@router.post("/api/tma/settings/user")
async def tma_save_user_settings(request: Request):
    uid = _require_uid(request)
    body = await request.json()
    body["uid"] = uid
    return await _proxy_bot("POST", "/internal/settings/user", json_body=body)


@router.post("/api/tma/settings/user_file")
async def tma_user_file(request: Request):
    uid = _require_uid(request)
    body = await request.json()
    body["uid"] = uid
    return await _proxy_bot("POST", "/internal/settings/user_file", json_body=body)


@router.post("/api/tma/settings/bot")
async def tma_save_bot_settings(request: Request):
    uid = _require_uid(request)
    body = await request.json()
    body["uid"] = uid
    return await _proxy_bot("POST", "/internal/settings/bot", json_body=body)


@router.post("/api/tma/settings/user_limit")
async def tma_save_user_limit(request: Request):
    uid = _require_uid(request)
    body = await request.json()
    body["uid"] = uid
    return await _proxy_bot("POST", "/internal/settings/user_limit", json_body=body)


@router.get("/api/tma/torrent/session")
async def tma_tor_session(request: Request, tsid: str = ""):
    uid = _require_uid(request)
    if not tsid:
        raise HTTPException(status_code=400, detail="Missing tsid")
    return await _proxy_bot(
        "GET", f"/internal/torrent/session/{quote(tsid, safe='')}?uid={uid}"
    )


@router.post("/api/tma/torrent/start")
async def tma_tor_start(request: Request):
    uid = _require_uid(request)
    body = await request.json()
    body["uid"] = uid
    return await _proxy_bot("POST", "/internal/torrent/start", json_body=body)


@router.get("/api/tma/torrent/files")
async def tma_tor_files_get(request: Request, gid: str = ""):
    uid = _require_uid(request)
    return await _proxy_bot(
        "GET", f"/internal/torrent/files?gid={quote(gid, safe='')}&uid={uid}"
    )


@router.post("/api/tma/torrent/files")
async def tma_tor_files_set(request: Request):
    uid = _require_uid(request)
    body = await request.json()
    body["uid"] = uid
    return await _proxy_bot("POST", "/internal/torrent/files", json_body=body)


@router.get("/api/tma/torrent/search")
async def tma_tor_search(request: Request, q: str = ""):
    uid = _require_uid(request)
    return await _proxy_bot(
        "GET", f"/internal/torrent/search?q={quote(q, safe='')}&uid={uid}"
    )


@router.post("/api/tma/analyze")
async def tma_analyze(request: Request):
    uid = _require_uid(request)
    body = await request.json()
    body["uid"] = uid
    return await _proxy_bot("POST", "/internal/analyze", json_body=body)


@router.get("/api/tma/vps_files")
async def tma_vps_files_list(request: Request, path: str = ""):
    uid = _require_uid(request)
    return await _proxy_bot(
        "GET", f"/internal/vps_files?uid={uid}&path={quote(path, safe='')}"
    )


@router.post("/api/tma/vps_files/delete")
async def tma_vps_files_delete(request: Request):
    uid = _require_uid(request)
    body = await request.json()
    body["uid"] = uid
    return await _proxy_bot("POST", "/internal/vps_files/delete", json_body=body)


@router.get("/api/tma/tg_files")
async def tma_tg_files_list(request: Request):
    uid = _require_uid(request)
    return await _proxy_bot("GET", f"/internal/tg_files?uid={uid}")


@router.post("/api/tma/tg_files/delete")
async def tma_tg_files_delete(request: Request):
    uid = _require_uid(request)
    body = await request.json()
    body["uid"] = uid
    return await _proxy_bot("POST", "/internal/tg_files/delete", json_body=body)


@router.post("/api/tma/command")
async def tma_run_command(request: Request):
    uid = _require_uid(request)
    body = await request.json()
    body["uid"] = uid
    return await _proxy_bot("POST", "/internal/command", json_body=body)


@router.post("/api/tma/user_mention")
async def tma_user_mention(request: Request):
    uid = _require_uid(request)
    body = await request.json()
    body["uid"] = uid
    return await _proxy_bot("POST", "/internal/user_mention", json_body=body)


@router.post("/api/tma/bot/restart")
async def tma_bot_restart(request: Request):
    uid = _require_uid(request)
    body = await request.json()
    body["uid"] = uid
    return await _proxy_bot("POST", "/internal/bot/restart", json_body=body)
