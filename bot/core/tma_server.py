from asyncio import iscoroutinefunction, sleep
from base64 import b64decode
from configparser import RawConfigParser
from hmac import compare_digest
from json import loads
from os import getenv, listdir, makedirs, path as ospath, remove as os_remove, stat as os_stat
from shutil import disk_usage, rmtree
from time import time

from aiofiles.os import path as aiopath
from aiohttp import web

from .. import LOGGER, bot_cache, task_dict, task_dict_lock, user_data
from ..helper.ext_utils.bot_utils import cmd_exec, update_user_ldata
from ..helper.ext_utils.db_handler import database
from ..helper.ext_utils.status_utils import get_readable_file_size, get_task_by_gid
from ..helper.telegram_helper.message_utils import send_status_message
from ..modules.smart_torrent import (
    SMART_TORRENT_SESSIONS,
    _extract_magnet_name,
    launch_smart_torrent,
    serialize_torrent_session,
)
from ..modules.smart_ytdl import (
    QUALITY_PRESETS,
    create_smart_session_from_url,
    get_user_preset,
    launch_smart_ytdl,
    serialize_session_for_tma,
)
from .config_manager import BinConfig, Config
from .tg_client import TgClient
from .torrent_manager import TorrentManager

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
            "is_owner": uid == Config.OWNER_ID,
            "lang": u_dict.get("LANG") or "",
            "clip_mode": bool(u_dict.get("CLIP_MODE", False)),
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
            status_fn = getattr(t, "status", None)
            if iscoroutinefunction(status_fn):
                st = await status_fn()
            elif callable(status_fn):
                st = status_fn()
            else:
                st = str(t)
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
                    "is_torrent": (callable(getattr(t, "hash", None)))
                    or bool(getattr(getattr(t, "listener", None), "select", False)),
                }
            )
        except Exception as e:
            LOGGER.warning(f"TMA queue serialize error: {e}")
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
    task_uid = getattr(getattr(task, "listener", None), "user_id", uid)
    if uid != Config.OWNER_ID and task_uid != uid:
        return web.json_response({"error": "Cannot cancel another user's task"}, status=403)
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
    raw_format = (body.get("raw_format") or "").strip() or None
    clip_start = (body.get("clip_start") or "").strip() or None
    clip_end = (body.get("clip_end") or "").strip() or None

    ok, msg = await launch_smart_ytdl(
        sid=sid,
        mode=mode,
        quality=quality,
        audio_format_id=audio_format_id,
        subs_langs=subs_langs,
        embed_subs=embed_subs,
        rclone_path=rclone_path,
        raw_format=raw_format,
        clip_start=clip_start,
        clip_end=clip_end,
        compress=bool(body.get("compress", False)),
    )
    if not ok:
        return web.json_response({"error": msg}, status=400)
    return web.json_response({"ok": True, "gid": msg if msg != "ok" else ""})


_USER_BOOL_KEYS = frozenset(
    {
        "AS_DOCUMENT",
        "MEDIA_GROUP",
        "EQUAL_SPLITS",
        "STOP_DUPLICATE",
        "USER_TOKENS",
        "USE_DEFAULT_COOKIE",
        "IOS_H264",
        "STREAM_LINKS",
        "HIDE_LEECH_REPORT",
        "DELETE_LINKS",
        "CLIP_MODE",
        "CLIP_FAST",
        "SUBS_MODE",
    }
)
_USER_STR_KEYS = frozenset(
    {
        "DEFAULT_UPLOAD",
        "RCLONE_PATH",
        "GDRIVE_ID",
        "LEECH_PREFIX",
        "LEECH_SUFFIX",
        "LEECH_CAPTION",
        "LEECH_DUMP_CHAT",
        "SMART_DEFAULT_QUALITY",
        "LANG",
        "UPHOSTER_SERVICE",
        "GOFILE_TOKEN",
        "GOFILE_FOLDER_ID",
        "PIXELDRAIN_KEY",
        "BUZZHEAVIER_TOKEN",
        "BUZZHEAVIER_FOLDER_ID",
        "DEVUPLOADS_KEY",
        "DEVUPLOADS_FOLDER",
        "VIKINGFILE_HASH",
        "VIKINGFILE_FOLDER",
    }
)
_USER_INT_KEYS = frozenset({"LEECH_SPLIT_SIZE"})

_BOT_BOOL_KEYS = frozenset(
    {
        "AS_DOCUMENT",
        "STOP_DUPLICATE",
        "SHOW_CLOUD_LINK",
        "USE_SERVICE_ACCOUNTS",
        "IS_TEAM_DRIVE",
        "BOT_PM",
        "DELETE_LINKS",
        "DISABLE_YTDLP",
        "DISABLE_LEECH",
        "DISABLE_MIRROR",
        "DISABLE_TORRENTS",
    }
)
_BOT_STR_KEYS = frozenset(
    {
        "DEFAULT_UPLOAD",
        "RCLONE_PATH",
        "RCLONE_SERVE_URL",
        "GDRIVE_ID",
    }
)
_BOT_INT_KEYS = frozenset(
    {
        "RCLONE_SERVE_PORT",
        "BOT_MAX_TASKS",
        "USER_MAX_TASKS",
        "STATUS_LIMIT",
        "LEECH_SPLIT_SIZE",
        "YTDLP_LIMIT",
    }
)


async def _build_users_overview() -> list[dict]:
    now_ts = time()
    activity = bot_cache.get("user_activity") or {}
    active_counts: dict[int, int] = {}
    for tk in list(task_dict.values()):
        uid = getattr(getattr(tk, "listener", None), "user_id", 0)
        if uid:
            active_counts[uid] = active_counts.get(uid, 0) + 1

    uids = set(active_counts.keys()) | set(activity.keys())
    for uid, u_dict in user_data.items():
        if isinstance(uid, int) and uid > 0 and (
            uid == Config.OWNER_ID
            or u_dict.get("AUTH")
            or u_dict.get("SUDO")
            or "maxtask" in u_dict
            or u_dict.get("TOTAL_TASKS")
        ):
            uids.add(uid)
    if Config.OWNER_ID:
        uids.add(Config.OWNER_ID)

    profiles = bot_cache.setdefault("user_profiles", {})
    missing = [u for u in uids if u not in profiles]
    if missing and TgClient.bot:
        for m_uid in missing[:25]:
            try:
                u_obj = await TgClient.bot.get_users(m_uid)
                if u_obj:
                    profiles[m_uid] = {
                        "username": getattr(u_obj, "username", "") or "",
                        "name": getattr(u_obj, "full_name", "")
                        or getattr(u_obj, "first_name", "")
                        or "",
                    }
            except Exception:
                profiles[m_uid] = {"username": "", "name": ""}

    rows = []
    for uid in uids:
        u_dict = user_data.get(uid) or {}
        act = activity.get(uid) or {}
        ts_list = [t for t in act.get("timestamps", []) if now_ts - t < 900]
        active = active_counts.get(uid, 0)
        recent = len(ts_list)
        total = max(int(act.get("total", 0)), int(u_dict.get("TOTAL_TASKS", 0) or 0))
        role = (
            "owner"
            if uid == Config.OWNER_ID
            else "sudo"
            if u_dict.get("SUDO")
            else "auth"
            if u_dict.get("AUTH")
            else "user"
        )
        prof = (bot_cache.get("user_profiles") or {}).get(uid) or {}
        uname = prof.get("username") or ""
        disp_name = prof.get("name") or act.get("tag") or u_dict.get("LAST_TAG") or f"ID {uid}"
        profile_url = f"https://t.me/{uname}" if uname else f"tg://user?id={uid}"
        rows.append(
            {
                "uid": uid,
                "tag": str(disp_name),
                "username": str(uname),
                "profile_url": profile_url,
                "role": role,
                "maxtask": int(u_dict.get("maxtask", 0) or 0),
                "active": active,
                "recent_15m": recent,
                "total": total,
                "heavy": active >= 3 or recent >= 5,
            }
        )
    rows.sort(key=lambda r: (-r["active"], -r["recent_15m"], -r["total"], r["uid"]))
    return rows


async def handle_save_user_limit(request: web.Request):
    body = await request.json()
    uid = int(body.get("uid") or 0)
    if uid != Config.OWNER_ID:
        return web.json_response({"error": "Owner only"}, status=403)
    try:
        target_uid = int(body.get("target_uid") or 0)
        maxtask = max(0, int(body.get("maxtask") or 0))
    except (TypeError, ValueError):
        return web.json_response({"error": "Invalid parameters"}, status=400)
    if not target_uid:
        return web.json_response({"error": "Missing target_uid"}, status=400)

    update_user_ldata(target_uid, "maxtask", maxtask)
    await database.update_user_data(target_uid)
    return web.json_response({"ok": True, "target_uid": target_uid, "maxtask": maxtask})


async def handle_get_settings(request: web.Request):
    uid = int(request.query.get("uid") or 0)
    if not _is_uid_allowed(uid):
        return web.json_response({"error": "Unauthorized user"}, status=403)
    u_dict = user_data.get(uid) or {}
    user_settings = {
        **{k: bool(u_dict.get(k, False)) for k in _USER_BOOL_KEYS},
        **{k: str(u_dict.get(k, "") or "") for k in _USER_STR_KEYS},
        **{k: int(u_dict.get(k, 0) or 0) for k in _USER_INT_KEYS},
    }
    if not user_settings["SMART_DEFAULT_QUALITY"]:
        user_settings["SMART_DEFAULT_QUALITY"] = get_user_preset(uid) or "1080p"

    bot_settings = None
    users_overview = None
    if uid == Config.OWNER_ID:
        bot_settings = {
            **{k: bool(getattr(Config, k, False)) for k in _BOT_BOOL_KEYS},
            **{k: str(getattr(Config, k, "") or "") for k in _BOT_STR_KEYS},
            **{k: int(getattr(Config, k, 0) or 0) for k in _BOT_INT_KEYS},
        }
        users_overview = await _build_users_overview()

    user_files = {
        "USER_COOKIE_FILE": ospath.exists(f"cookies/{uid}/cookies.txt"),
        "USER_COOKIE_DOMAINS": _extract_cookie_domains(f"cookies/{uid}/cookies.txt"),
        "RCLONE_CONFIG": ospath.exists(f"rclone/{uid}.conf"),
        "TOKEN_PICKLE": ospath.exists(f"tokens/{uid}.pickle"),
        "THUMBNAIL": ospath.exists(f"thumbnails/{uid}.jpg"),
    }

    return web.json_response(
        {
            "is_owner": uid == Config.OWNER_ID,
            "user_settings": user_settings,
            "user_files": user_files,
            "bot_settings": bot_settings,
            "users_overview": users_overview,
        }
    )


def _parse_cookie_lines(raw: bytes) -> dict[tuple[str, str, str], str]:
    entries: dict[tuple[str, str, str], str] = {}
    text = raw.decode("utf-8", errors="replace")
    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue
        if s.startswith("#") and not s.startswith("#HttpOnly_"):
            continue
        cols = s.split("\t")
        if len(cols) < 7:
            continue
        dom = cols[0].removeprefix("#HttpOnly_").lower()
        entries[(dom, cols[2], cols[5])] = s
    return entries


def _merge_netscape_cookies(existing_raw: bytes, new_raw: bytes) -> bytes:
    merged = _parse_cookie_lines(existing_raw)
    merged.update(_parse_cookie_lines(new_raw))
    lines = ["# Netscape HTTP Cookie File", *merged.values()]
    return ("\n".join(lines) + "\n").encode("utf-8")


def _extract_cookie_domains(path: str) -> list[str]:
    if not ospath.exists(path):
        return []
    try:
        with open(path, "rb") as f:
            entries = _parse_cookie_lines(f.read())
    except Exception:
        return []
    seen = []
    for dom, _, _ in entries:
        root = ".".join(dom.lstrip(".").split(".")[-2:])
        if root and root not in seen:
            seen.append(root)
        if len(seen) >= 5:
            break
    return seen


async def handle_user_file(request: web.Request):
    body = await request.json()
    uid = int(body.get("uid") or 0)
    if not _is_uid_allowed(uid):
        return web.json_response({"error": "Unauthorized user"}, status=403)
    kind = str(body.get("kind") or "").strip()
    action = str(body.get("action") or "upload").strip()
    path_map = {
        "USER_COOKIE_FILE": f"cookies/{uid}/cookies.txt",
        "RCLONE_CONFIG": f"rclone/{uid}.conf",
        "TOKEN_PICKLE": f"tokens/{uid}.pickle",
        "THUMBNAIL": f"thumbnails/{uid}.jpg",
    }
    target = path_map.get(kind)
    if not target:
        return web.json_response({"error": "Invalid file kind"}, status=400)

    if action == "delete":
        if ospath.exists(target):
            os_remove(target)
        update_user_ldata(uid, kind, "")
        if kind == "RCLONE_CONFIG":
            update_user_ldata(uid, "USER_TOKENS", False)
            update_user_ldata(uid, "RCLONE_PATH", "")
        await database.update_user_data(uid)
        return web.json_response({"ok": True, "exists": False})

    b64 = str(body.get("content_b64") or "").strip()
    if not b64:
        return web.json_response({"error": "Empty file"}, status=400)
    try:
        raw = b64decode(b64, validate=True)
    except Exception:
        return web.json_response({"error": "Invalid file encoding"}, status=400)
    if len(raw) > 2 * 1024 * 1024:
        return web.json_response({"error": "File too large (max 2MB)"}, status=400)

    parent = ospath.dirname(target)
    if parent:
        makedirs(parent, exist_ok=True)
    if kind == "USER_COOKIE_FILE" and action == "merge" and ospath.exists(target):
        with open(target, "rb") as f:
            existing_raw = f.read()
        raw = _merge_netscape_cookies(existing_raw, raw)
    with open(target, "wb") as f:
        f.write(raw)
    update_user_ldata(uid, kind, target)
    await database.update_user_data(uid)
    return web.json_response({"ok": True, "exists": True})


async def handle_save_user_settings(request: web.Request):
    body = await request.json()
    uid = int(body.get("uid") or 0)
    if not _is_uid_allowed(uid):
        return web.json_response({"error": "Unauthorized user"}, status=403)
    values = body.get("values") or {}
    if not isinstance(values, dict):
        return web.json_response({"error": "Invalid values"}, status=400)

    for k, v in values.items():
        if k == "LEECH_DUMP_CHAT" and uid != Config.OWNER_ID:
            continue
        if k in _USER_BOOL_KEYS:
            update_user_ldata(uid, k, bool(v))
        elif k in _USER_STR_KEYS:
            if k == "SMART_DEFAULT_QUALITY" and v not in QUALITY_PRESETS:
                continue
            if k == "LANG" and v not in ("ru", "en"):
                continue
            update_user_ldata(uid, k, str(v or "").strip())
        elif k in _USER_INT_KEYS:
            try:
                update_user_ldata(uid, k, max(0, int(v or 0)))
            except (TypeError, ValueError):
                continue

    await database.update_user_data(uid)
    return web.json_response({"ok": True})


async def handle_save_bot_settings(request: web.Request):
    body = await request.json()
    uid = int(body.get("uid") or 0)
    if uid != Config.OWNER_ID:
        return web.json_response({"error": "Owner only"}, status=403)
    values = body.get("values") or {}
    if not isinstance(values, dict):
        return web.json_response({"error": "Invalid values"}, status=400)

    updates = {}
    for k, v in values.items():
        if k in _BOT_BOOL_KEYS:
            val = bool(v)
            Config.set(k, val)
            updates[k] = val
        elif k in _BOT_STR_KEYS:
            val = str(v or "").strip()
            Config.set(k, val)
            updates[k] = val
        elif k in _BOT_INT_KEYS:
            try:
                val = max(0, int(v or 0))
            except (TypeError, ValueError):
                continue
            Config.set(k, val)
            updates[k] = val

    if updates:
        await database.update_config(updates)
    return web.json_response({"ok": True})


async def handle_tor_session(request: web.Request):
    tsid = request.match_info.get("tsid", "")
    uid = int(request.query.get("uid") or 0)
    if not _is_uid_allowed(uid):
        return web.json_response({"error": "Unauthorized user"}, status=403)
    data = serialize_torrent_session(tsid)
    if not data:
        return web.json_response({"error": "Torrent session not found"}, status=404)
    u_dict = user_data.get(uid) or {}
    data["default_rclone_path"] = u_dict.get("RCLONE_PATH") or Config.RCLONE_PATH or ""
    return web.json_response(data)


async def handle_tor_start(request: web.Request):
    body = await request.json()
    uid = int(body.get("uid") or 0)
    if not _is_uid_allowed(uid):
        return web.json_response({"error": "Unauthorized user"}, status=403)
    tsid = (body.get("tsid") or "").strip() or None
    direct_link = (body.get("link") or "").strip() or None
    mode = str(body.get("mode") or "leech").strip()
    engine = str(body.get("engine") or "qbit").strip()
    if mode not in ("leech", "mirror"):
        return web.json_response({"error": "Invalid mode"}, status=400)
    ok, msg = await launch_smart_torrent(
        tsid=tsid,
        mode=mode,
        engine=engine,
        select_files=bool(body.get("select_files", False)),
        extract=bool(body.get("extract", False)),
        compress=bool(body.get("compress", False)),
        as_doc=bool(body.get("as_doc", False)),
        rclone_path=(body.get("rclone_path") or "").strip() or None,
        direct_link=direct_link,
        uid=uid,
    )
    if not ok:
        return web.json_response({"error": msg}, status=400)
    return web.json_response({"ok": True, "gid": msg if msg != "ok" else ""})


async def handle_tor_files_get(request: web.Request):
    uid = int(request.query.get("uid") or 0)
    gid = (request.query.get("gid") or "").strip()
    if not _is_uid_allowed(uid):
        return web.json_response({"error": "Unauthorized user"}, status=403)
    task = await get_task_by_gid(gid)
    if not task:
        return web.json_response({"error": "Task not found"}, status=404)
    task_uid = getattr(getattr(task, "listener", None), "user_id", uid)
    if uid != Config.OWNER_ID and task_uid != uid:
        return web.json_response({"error": "Access denied"}, status=403)

    files = []
    qbit_hash = task.hash() if callable(getattr(task, "hash", None)) else ""
    if qbit_hash and TorrentManager.qbittorrent:
        res = await TorrentManager.qbittorrent.torrents.files(qbit_hash)
        for f in res:
            files.append(
                {
                    "index": int(f.index),
                    "name": str(f.name),
                    "size": int(f.size),
                    "size_str": get_readable_file_size(f.size),
                    "selected": int(f.priority) != 0,
                }
            )
    elif TorrentManager.aria2:
        res = await TorrentManager.aria2.getFiles(gid)
        for f in res:
            idx = int(f.get("index", 0))
            sz = int(f.get("length", 0))
            files.append(
                {
                    "index": idx,
                    "name": str(f.get("path", f"file_{idx}")),
                    "size": sz,
                    "size_str": get_readable_file_size(sz),
                    "selected": str(f.get("selected", "true")).lower() == "true",
                }
            )
    return web.json_response({"gid": gid, "files": files})


async def handle_tor_files_set(request: web.Request):
    body = await request.json()
    uid = int(body.get("uid") or 0)
    gid = str(body.get("gid") or "").strip()
    selected = set(int(x) for x in (body.get("selected") or []))
    if not _is_uid_allowed(uid):
        return web.json_response({"error": "Unauthorized user"}, status=403)
    task = await get_task_by_gid(gid)
    if not task:
        return web.json_response({"error": "Task not found"}, status=404)
    task_uid = getattr(getattr(task, "listener", None), "user_id", uid)
    if uid != Config.OWNER_ID and task_uid != uid:
        return web.json_response({"error": "Access denied"}, status=403)
    if not selected:
        return web.json_response({"error": "Select at least one file"}, status=400)

    qbit_hash = task.hash() if callable(getattr(task, "hash", None)) else ""
    if qbit_hash and TorrentManager.qbittorrent:
        res = await TorrentManager.qbittorrent.torrents.files(qbit_hash)
        all_idx = [int(f.index) for f in res]
        unselected = [i for i in all_idx if i not in selected]
        chosen = [i for i in all_idx if i in selected]
        if unselected:
            await TorrentManager.qbittorrent.torrents.file_prio(
                hash=qbit_hash, id=unselected, priority=0
            )
        if chosen:
            await TorrentManager.qbittorrent.torrents.file_prio(
                hash=qbit_hash, id=chosen, priority=1
            )
        try:
            await TorrentManager.qbittorrent.torrents.start([qbit_hash])
        except Exception:
            try:
                await TorrentManager.qbittorrent.torrents.resume([qbit_hash])
            except Exception:
                pass
    elif TorrentManager.aria2:
        sel_str = ",".join(str(i) for i in sorted(selected))
        await TorrentManager.aria2.changeOption(gid, {"select-file": sel_str})
        try:
            await TorrentManager.aria2.unpause(gid)
        except Exception:
            pass

    if getattr(task, "listener", None) and task.listener.message:
        try:
            await send_status_message(task.listener.message)
        except Exception:
            pass
    return web.json_response({"ok": True})


async def handle_tor_search(request: web.Request):
    uid = int(request.query.get("uid") or 0)
    query = (request.query.get("q") or "").strip()
    if not _is_uid_allowed(uid):
        return web.json_response({"error": "Unauthorized user"}, status=403)
    if not query:
        return web.json_response({"results": []})
    if Config.DISABLE_TORRENTS or Config.DISABLE_SEARCH or not TorrentManager.qbittorrent:
        return web.json_response({"error": "Torrent search disabled"}, status=400)

    search_job = await TorrentManager.qbittorrent.search.start(
        pattern=query, plugins=["all"], category="all"
    )
    sid = search_job.id
    try:
        for _ in range(30):
            st = await TorrentManager.qbittorrent.search.status(sid)
            if not st or st[0].status != "Running":
                break
            await sleep(0.5)
        res = await TorrentManager.qbittorrent.search.results(id=sid, limit=60)
        items = []
        for r in res.results:
            link = r.fileUrl or ""
            if not link:
                continue
            items.append(
                {
                    "name": str(r.fileName or "Torrent"),
                    "size": int(r.fileSize or 0),
                    "size_str": get_readable_file_size(r.fileSize or 0),
                    "seeds": int(r.nbSeeders or 0),
                    "leeches": int(r.nbLeechers or 0),
                    "link": str(link),
                    "site": str(r.siteUrl or ""),
                }
            )
        items.sort(key=lambda x: -x["seeds"])
        return web.json_response({"results": items[:40]})
    finally:
        try:
            await TorrentManager.qbittorrent.search.delete(sid)
        except Exception:
            pass


async def handle_analyze_url(request: web.Request):
    from secrets import token_hex
    from ..helper.ext_utils.links_utils import is_magnet, is_url

    body = await request.json()
    uid = int(body.get("uid") or 0)
    url = str(body.get("url") or "").strip()
    if not _is_uid_allowed(uid):
        return web.json_response({"error": "Unauthorized user"}, status=403)
    if not url:
        return web.json_response({"error": "Missing URL"}, status=400)

    if is_magnet(url):
        tsid = token_hex(6)
        status_msg = await TgClient.bot.send_message(
            chat_id=uid,
            text=f"🧲 <b>Торрент из виджета:</b>\n<code>{_extract_magnet_name(url)}</code>",
        )
        status_msg.from_user = await TgClient.bot.get_users(uid)
        SMART_TORRENT_SESSIONS[tsid] = {
            "tsid": tsid,
            "user_id": uid,
            "chat_id": uid,
            "message": status_msg,
            "status_msg": status_msg,
            "link": url,
            "name": _extract_magnet_name(url),
            "is_magnet": True,
            "created_at": time(),
        }
        return web.json_response({"kind": "torrent", "tsid": tsid})

    if not is_url(url):
        return web.json_response({"error": "Invalid URL"}, status=400)

    ok, res = await create_smart_session_from_url(uid, url)
    if ok:
        return web.json_response({"kind": "ytdl", "sid": res})
    return web.json_response({"kind": "direct", "url": url})


_VPS_FILES_ROOT = "/root/downloads"


def _user_vps_root(uid: int) -> tuple[str, str]:
    base = ospath.realpath(_VPS_FILES_ROOT)
    if uid == Config.OWNER_ID:
        return base, ""
    from ..helper.ext_utils.bot_utils import get_user_vps_folder

    ufolder = get_user_vps_folder(uid)
    user_root = ospath.realpath(ospath.join(base, ufolder))
    if not user_root.startswith(base + ospath.sep):
        return base, ""
    return user_root, ufolder


def _safe_vps_path(subpath: str, base_root: str | None = None) -> str | None:
    root = ospath.realpath(base_root or _VPS_FILES_ROOT)
    rel = (subpath or "").strip().lstrip("/\\")
    target = ospath.realpath(ospath.join(root, rel)) if rel else root
    if target != root and not target.startswith(root + ospath.sep):
        return None
    return target


async def handle_vps_files_list(request: web.Request):
    uid = int(request.query.get("uid") or 0)
    if not _is_uid_allowed(uid):
        return web.json_response({"error": "Unauthorized user"}, status=403)
    user_root, ufolder = _user_vps_root(uid)
    subpath = (request.query.get("path") or "").strip().strip("/")
    target = _safe_vps_path(subpath, user_root)
    if not target:
        return web.json_response({"error": "Invalid path"}, status=400)
    if not ospath.exists(target):
        return web.json_response(
            {
                "path": subpath,
                "prefix": ufolder,
                "items": [],
                "disk_free": "",
                "disk_total": "",
                "serve_url": (Config.RCLONE_SERVE_URL or "").rstrip("/"),
            }
        )
    try:
        du = disk_usage(target)
        disk_free = get_readable_file_size(du.free) if uid == Config.OWNER_ID else ""
        disk_total = get_readable_file_size(du.total) if uid == Config.OWNER_ID else ""
    except Exception:
        disk_free, disk_total = "", ""

    # Map VPS_FOLDER_TOKEN -> user display name (only for OWNER_ID root listing)
    token_owner: dict[str, str] = {}
    if uid == Config.OWNER_ID and not subpath:
        profiles = bot_cache.get("user_profiles") or {}
        for u_id, u_dict in user_data.items():
            tok = (u_dict or {}).get("VPS_FOLDER_TOKEN")
            if tok:
                p = profiles.get(u_id) or {}
                uname = p.get("username")
                label = p.get("name") or (f"@{uname}" if uname else f"ID {u_id}")
                if uname and p.get("name"):
                    label = f"{label} (@{uname})"
                token_owner[tok] = label

    items = []
    user_folders = []
    for name in listdir(target):
        full = ospath.join(target, name)
        try:
            st = os_stat(full)
            is_dir = ospath.isdir(full)
            if uid == Config.OWNER_ID and not subpath and is_dir and name.startswith("u_"):
                user_folders.append(
                    {
                        "folder": name,
                        "owner": token_owner.get(name, name),
                        "mtime": st.st_mtime,
                    }
                )
                continue
            items.append(
                {
                    "name": name,
                    "is_dir": is_dir,
                    "size": 0 if is_dir else st.st_size,
                    "size_str": "📁" if is_dir else get_readable_file_size(st.st_size),
                    "mtime": st.st_mtime,
                }
            )
        except Exception:
            continue
    items.sort(key=lambda x: (not x["is_dir"], -x["mtime"], x["name"].lower()))
    user_folders.sort(key=lambda x: (-x["mtime"], x["owner"].lower()))
    return web.json_response(
        {
            "path": subpath,
            "prefix": ufolder,
            "items": items,
            "user_folders": user_folders if (uid == Config.OWNER_ID and not subpath) else None,
            "disk_free": disk_free,
            "disk_total": disk_total,
            "serve_url": (Config.RCLONE_SERVE_URL or "").rstrip("/"),
        }
    )


async def handle_vps_files_delete(request: web.Request):
    body = await request.json()
    uid = int(body.get("uid") or 0)
    if not _is_uid_allowed(uid):
        return web.json_response({"error": "Unauthorized user"}, status=403)
    user_root, _ = _user_vps_root(uid)

    if body.get("all"):
        if uid != Config.OWNER_ID:
            return web.json_response({"error": "Owner only"}, status=403)
        root = _safe_vps_path("", user_root)
        if root and ospath.exists(root):
            for name in listdir(root):
                full = ospath.join(root, name)
                if ospath.isdir(full):
                    rmtree(full, ignore_errors=True)
                else:
                    try:
                        os_remove(full)
                    except Exception:
                        pass
        for item in await database.pop_vps_link_msgs(all_items=True):
            try:
                await TgClient.bot.delete_messages(item["chat_id"], item["msg_id"])
            except Exception:
                pass
        return web.json_response({"ok": True})

    subpath = str(body.get("path") or "").strip().strip("/")
    if not subpath:
        return web.json_response({"error": "Missing path"}, status=400)
    target = _safe_vps_path(subpath, user_root)
    root = _safe_vps_path("", user_root)
    if not target or target == root:
        return web.json_response({"error": "Invalid path"}, status=400)
    if not ospath.exists(target):
        return web.json_response({"error": "Not found"}, status=404)
    base_root = ospath.realpath(_VPS_FILES_ROOT)
    rel_from_base = ospath.relpath(target, base_root).replace("\\", "/").strip("/")
    if ospath.isdir(target):
        rmtree(target, ignore_errors=True)
    else:
        os_remove(target)
    for item in await database.pop_vps_link_msgs(rel_path=rel_from_base):
        try:
            await TgClient.bot.delete_messages(item["chat_id"], item["msg_id"])
        except Exception:
            pass
    return web.json_response({"ok": True})


async def handle_tg_files_list(request: web.Request):
    uid = int(request.query.get("uid") or 0)
    if not _is_uid_allowed(uid):
        return web.json_response({"error": "Unauthorized user"}, status=403)
    is_owner = uid == Config.OWNER_ID
    docs = await database.get_leech_history(uid, is_owner=False)
    items = []
    for d in docs:
        items.append(
            {
                "id": str(d.get("_id", "")),
                "user_id": int(d.get("user_id", 0)),
                "chat_id": int(d.get("chat_id", 0)),
                "msg_id": int(d.get("msg_id", 0)),
                "file_name": str(d.get("file_name", "File")),
                "size_str": get_readable_file_size(int(d.get("size", 0) or 0)),
                "link": str(d.get("link", "")),
                "created_at": float(d.get("created_at", 0) or 0),
            }
        )
    return web.json_response({"items": items, "is_owner": is_owner})


async def handle_tg_files_delete(request: web.Request):
    body = await request.json()
    uid = int(body.get("uid") or 0)
    doc_id = str(body.get("id") or "").strip()
    if not _is_uid_allowed(uid):
        return web.json_response({"error": "Unauthorized user"}, status=403)
    if not doc_id:
        return web.json_response({"error": "Missing id"}, status=400)
    res = await database.delete_leech_history(doc_id, uid, is_owner=(uid == Config.OWNER_ID))
    if res is False:
        return web.json_response({"error": "Access denied"}, status=403)
    if res is None:
        return web.json_response({"error": "Not found"}, status=404)
    chat_id, msg_id = res
    if chat_id and msg_id and TgClient.bot:
        try:
            await TgClient.bot.delete_messages(chat_id=chat_id, message_ids=msg_id)
        except Exception as e:
            LOGGER.warning(f"Could not delete TG message {chat_id}/{msg_id}: {e}")
    return web.json_response({"ok": True})


_OWNER_ONLY_CMDS = frozenset({"/bsetting", "/log", "/restart", "/del"})


async def handle_run_command(request: web.Request):
    body = await request.json()
    uid = int(body.get("uid") or 0)
    cmd = str(body.get("cmd") or "").strip().lower()
    arg = str(body.get("arg") or "").strip()
    if not _is_uid_allowed(uid):
        return web.json_response({"error": "Unauthorized user"}, status=403)
    if not cmd.startswith("/"):
        return web.json_response({"error": "Invalid command"}, status=400)
    if cmd in _OWNER_ONLY_CMDS and uid != Config.OWNER_ID:
        return web.json_response({"error": "Owner only command"}, status=403)

    from ..modules import (
        bot_help,
        bot_stats,
        cancel_all_buttons,
        clone_node,
        count_node,
        delete_file,
        drive_clean,
        gdrive_search,
        get_rss_menu,
        leech,
        log,
        mirror,
        ping,
        qb_leech,
        qb_mirror,
        restart_bot,
        send_bot_settings,
        send_user_settings,
        task_status,
        ytdl,
        ytdl_leech,
    )

    cmd_map = {
        "/leech": leech,
        "/qbleech": qb_leech,
        "/ytdlleech": ytdl_leech,
        "/mirror": mirror,
        "/qbmirror": qb_mirror,
        "/ytdl": ytdl,
        "/clone": clone_node,
        "/list": gdrive_search,
        "/count": count_node,
        "/del": delete_file,
        "/gdclean": drive_clean,
        "/status": task_status,
        "/cancelall": cancel_all_buttons,
        "/usetting": send_user_settings,
        "/bsetting": send_bot_settings,
        "/stats": bot_stats,
        "/rss": get_rss_menu,
        "/restart": restart_bot,
        "/log": log,
        "/ping": ping,
        "/help": bot_help,
    }
    handler = cmd_map.get(cmd)
    if not handler:
        return web.json_response(
            {"error": f"Команда {cmd} выполняется только ответом на сообщение в чате"},
            status=400,
        )

    full_text = f"{cmd} {arg}".strip()
    msg = await TgClient.bot.send_message(chat_id=uid, text=full_text)
    msg.from_user = await TgClient.bot.get_users(uid)
    msg.command = [cmd.lstrip("/")] + (arg.split() if arg else [])
    await handler(TgClient.bot, msg)
    return web.json_response({"ok": True})


async def handle_user_mention(request: web.Request):
    body = await request.json()
    uid = int(body.get("uid") or 0)
    target_uid = int(body.get("target_uid") or 0)
    if uid != Config.OWNER_ID:
        return web.json_response({"error": "Owner only"}, status=403)
    if not target_uid or not TgClient.bot:
        return web.json_response({"error": "Missing target_uid"}, status=400)
    prof = (bot_cache.get("user_profiles") or {}).get(target_uid) or {}
    name = prof.get("name") or f"ID {target_uid}"
    uname = f" (@{prof['username']})" if prof.get("username") else ""
    from html import escape

    await TgClient.bot.send_message(
        chat_id=uid,
        text=(
            f"👤 <b>Профиль пользователя:</b> "
            f"<a href='tg://user?id={target_uid}'>{escape(name)}</a>{uname}\n"
            f"🆔 <code>{target_uid}</code>"
        ),
    )
    return web.json_response({"ok": True})


async def handle_bot_restart(request: web.Request):
    body = await request.json()
    uid = int(body.get("uid") or 0)
    if uid != Config.OWNER_ID:
        return web.json_response({"error": "Owner only"}, status=403)
    mode = "soft" if body.get("mode") == "soft" else "hard"

    async def _delayed_restart():
        from asyncio import sleep
        from ..modules.restart import execute_restart

        await sleep(0.4)
        await execute_restart(uid, mode=mode)

    bot_loop.create_task(_delayed_restart())
    return web.json_response({"ok": True, "mode": mode})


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
    app.router.add_get("/internal/settings", handle_get_settings)
    app.router.add_post("/internal/settings/user", handle_save_user_settings)
    app.router.add_post("/internal/settings/user_file", handle_user_file)
    app.router.add_post("/internal/settings/bot", handle_save_bot_settings)
    app.router.add_post("/internal/settings/user_limit", handle_save_user_limit)
    app.router.add_get("/internal/torrent/session/{tsid}", handle_tor_session)
    app.router.add_post("/internal/torrent/start", handle_tor_start)
    app.router.add_get("/internal/torrent/files", handle_tor_files_get)
    app.router.add_post("/internal/torrent/files", handle_tor_files_set)
    app.router.add_get("/internal/torrent/search", handle_tor_search)
    app.router.add_post("/internal/analyze", handle_analyze_url)
    app.router.add_get("/internal/vps_files", handle_vps_files_list)
    app.router.add_post("/internal/vps_files/delete", handle_vps_files_delete)
    app.router.add_get("/internal/tg_files", handle_tg_files_list)
    app.router.add_post("/internal/tg_files/delete", handle_tg_files_delete)
    app.router.add_post("/internal/command", handle_run_command)
    app.router.add_post("/internal/user_mention", handle_user_mention)
    app.router.add_post("/internal/bot/restart", handle_bot_restart)

    _runner = web.AppRunner(app)
    await _runner.setup()
    site = web.TCPSite(_runner, "127.0.0.1", port)
    await site.start()
    LOGGER.info(f"Internal TMA API server listening on 127.0.0.1:{port}")
