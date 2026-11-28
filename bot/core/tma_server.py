from configparser import RawConfigParser
from hmac import compare_digest
from json import loads
from os import getenv

from aiofiles.os import path as aiopath
from aiohttp import web

from .. import LOGGER, task_dict, task_dict_lock, user_data
from ..helper.ext_utils.bot_utils import cmd_exec, update_user_ldata
from ..helper.ext_utils.db_handler import database
from ..helper.ext_utils.status_utils import get_task_by_gid
from ..modules.smart_ytdl import (
    QUALITY_PRESETS,
    get_user_preset,
    launch_smart_ytdl,
    serialize_session_for_tma,
)
from .config_manager import BinConfig, Config

_runner = None


def _check_secret(request: web.Request) -> bool:
    expected = Config.WEB_ACCESS_PASSWORD or ""
    if not expected:
        return False
    got = request.headers.get("X-Internal-Secret", "")
    return compare_digest(got, expected)


def _is_uid_allowed(uid: int) -> bool:
    if uid == Config.OWNER_ID:
        return True
    u = user_data.get(uid) or {}
    return bool(u.get("AUTH") or u.get("SUDO"))


@web.middleware
async def _auth_middleware(request: web.Request, handler):
    if not _check_secret(request):
        return web.json_response({"error": "Forbidden"}, status=403)
    return await handler(request)


async def _resolve_rclone_conf(uid: int) -> str | None:
    user_conf = f"rclone/{uid}.conf"
    if await aiopath.exists(user_conf):
        return user_conf
    if await aiopath.exists("rclone.conf"):
        return "rclone.conf"
    return None


async def handle_session(request: web.Request):
    sid = request.match_info.get("sid", "")
    uid = int(request.query.get("uid") or 0)
    if not _is_uid_allowed(uid):
        return web.json_response({"error": "Unauthorized user"}, status=403)
    data = serialize_session_for_tma(sid)
    if not data:
        return web.json_response({"error": "Session not found or expired"}, status=404)
    return web.json_response(data)


async def handle_user_state(request: web.Request):
    uid = int(request.query.get("uid") or 0)
    if not _is_uid_allowed(uid):
        return web.json_response({"error": "Unauthorized user"}, status=403)
    u_dict = user_data.get(uid) or {}
    return web.json_response(
        {
            "default_quality": get_user_preset(uid) or "1080p",
            "default_rclone_path": u_dict.get("RCLONE_PATH")
            or Config.RCLONE_PATH
            or "",
            "qualities": [
                {"key": k, "label": v["label"]} for k, v in QUALITY_PRESETS.items()
            ],
        }
    )


async def handle_rclone_remotes(request: web.Request):
    uid = int(request.query.get("uid") or 0)
    if not _is_uid_allowed(uid):
        return web.json_response({"error": "Unauthorized user"}, status=403)
    conf_path = await _resolve_rclone_conf(uid)
    if not conf_path:
        return web.json_response({"remotes": [], "configured": False})
    parser = RawConfigParser()
    parser.read(conf_path)
    return web.json_response({"remotes": parser.sections(), "configured": True})


async def handle_rclone_dirs(request: web.Request):
    uid = int(request.query.get("uid") or 0)
    if not _is_uid_allowed(uid):
        return web.json_response({"error": "Unauthorized user"}, status=403)
    remote = (request.query.get("remote") or "").strip().rstrip(":")
    subpath = (request.query.get("path") or "").strip().strip("/")
    if not remote:
        return web.json_response({"error": "Missing remote"}, status=400)
    conf_path = await _resolve_rclone_conf(uid)
    if not conf_path:
        return web.json_response({"error": "rclone.conf not found"}, status=404)

    parser = RawConfigParser()
    parser.read(conf_path)
    if remote not in parser.sections():
        return web.json_response({"error": "Unknown remote"}, status=404)

    target = f"{remote}:{subpath}" if subpath else f"{remote}:"
    cmd = [
        BinConfig.RCLONE_NAME,
        "lsjson",
        "--dirs-only",
        "--fast-list",
        "--config",
        conf_path,
        target,
    ]
    stdout, stderr, rc = await cmd_exec(cmd)
    if rc != 0:
        return web.json_response(
            {"error": stderr.strip() or "rclone lsjson failed"}, status=500
        )
    try:
        items = loads(stdout) if stdout else []
    except Exception:
        items = []
    dirs = sorted(
        [item["Name"] for item in items if isinstance(item, dict) and item.get("IsDir")]
    )
    return web.json_response({"remote": remote, "path": subpath, "dirs": dirs})


async def handle_queue(request: web.Request):
    uid = int(request.query.get("uid") or 0)
    if not _is_uid_allowed(uid):
        return web.json_response({"error": "Unauthorized user"}, status=403)
    tasks = []
    async with task_dict_lock:
        snapshot = list(task_dict.values())
    for t in snapshot:
        try:
            st = t.status() if callable(getattr(t, "status", None)) else str(t)
            prog = t.progress() if callable(getattr(t, "progress", None)) else "0%"
            spd = t.speed() if callable(getattr(t, "speed", None)) else "-"
            eta = t.eta() if callable(getattr(t, "eta", None)) else "-"
            sz = t.size() if callable(getattr(t, "size", None)) else "-"
            name = t.name() if callable(getattr(t, "name", None)) else "Task"
            gid = t.gid() if callable(getattr(t, "gid", None)) else ""
            tasks.append(
                {
                    "gid": str(gid),
                    "name": str(name),
                    "status": str(st),
                    "progress": str(prog),
                    "speed": str(spd),
                    "eta": str(eta),
                    "size": str(sz),
                }
            )
        except Exception:
            continue
    return web.json_response({"tasks": tasks})


async def handle_task_cancel(request: web.Request):
    body = await request.json()
    uid = int(body.get("uid") or 0)
    gid = str(body.get("gid") or "").strip()
    if not _is_uid_allowed(uid):
        return web.json_response({"error": "Unauthorized user"}, status=403)
    if not gid:
        return web.json_response({"error": "Missing gid"}, status=400)
    task = await get_task_by_gid(gid)
    if not task:
        return web.json_response({"error": "Task not found"}, status=404)
    await task.cancel_task()
    return web.json_response({"ok": True})


async def handle_preset(request: web.Request):
    body = await request.json()
    uid = int(body.get("uid") or 0)
    if not _is_uid_allowed(uid):
        return web.json_response({"error": "Unauthorized user"}, status=403)
    if "default_quality" in body:
        q = str(body["default_quality"])
        if q not in QUALITY_PRESETS:
            return web.json_response({"error": "Invalid quality preset"}, status=400)
        update_user_ldata(uid, "SMART_DEFAULT_QUALITY", q)
    if "default_rclone_path" in body:
        rc_path = str(body["default_rclone_path"] or "").strip()
        update_user_ldata(uid, "RCLONE_PATH", rc_path)
    await database.update_user_data(uid)
    return web.json_response({"ok": True})


async def handle_start(request: web.Request):
    body = await request.json()
    uid = int(body.get("uid") or 0)
    if not _is_uid_allowed(uid):
        return web.json_response({"error": "Unauthorized user"}, status=403)
    sid = str(body.get("sid") or "").strip()
    mode = str(body.get("mode") or "leech").strip()
    if mode not in ("leech", "mirror"):
        return web.json_response({"error": "Invalid mode"}, status=400)

    quality = body.get("quality") or None
    audio_format_id = body.get("audio_format_id") or None
    subs_langs = body.get("subs_langs") or None
    if isinstance(subs_langs, list):
        subs_langs = [str(s).strip() for s in subs_langs if str(s).strip()]
    else:
        subs_langs = None
    embed_subs = bool(body.get("embed_subs", False))
    rclone_path = (body.get("rclone_path") or "").strip() or None

    ok, msg = await launch_smart_ytdl(
        sid=sid,
        mode=mode,
        quality=quality,
        audio_format_id=audio_format_id,
        subs_langs=subs_langs,
        embed_subs=embed_subs,
        rclone_path=rclone_path,
    )
    if not ok:
        return web.json_response({"error": msg}, status=400)
    return web.json_response({"ok": True})


async def start_tma_server():
    global _runner
    if _runner is not None:
        return
    port = int(getenv("BOT_API_PORT", "") or "8092")
    app = web.Application(middlewares=[_auth_middleware])
    app.router.add_get("/internal/session/{sid}", handle_session)
    app.router.add_get("/internal/user", handle_user_state)
    app.router.add_get("/internal/rclone/remotes", handle_rclone_remotes)
    app.router.add_get("/internal/rclone/dirs", handle_rclone_dirs)
    app.router.add_get("/internal/queue", handle_queue)
    app.router.add_post("/internal/task/cancel", handle_task_cancel)
    app.router.add_post("/internal/preset", handle_preset)
    app.router.add_post("/internal/start", handle_start)

    _runner = web.AppRunner(app)
    await _runner.setup()
    site = web.TCPSite(_runner, "127.0.0.1", port)
    await site.start()
    LOGGER.info(f"Internal TMA API server listening on 127.0.0.1:{port}")
