from asyncio import Lock
from html import escape
from re import search as re_search
from secrets import token_hex
from time import time

from pyrogram.enums import ButtonStyle, ChatType

from .. import DOWNLOAD_DIR, LOGGER, bot_loop, user_data
from ..core.config_manager import Config
from ..core.tg_client import TgClient
from ..helper.ext_utils.bot_utils import get_upload_dest_info, new_task, sync_to_async, update_user_ldata
from ..helper.ext_utils.db_handler import database
from ..helper.ext_utils.links_utils import (
    is_gdrive_link,
    is_magnet,
    is_mega_link,
    is_telegram_link,
)
from ..helper.ext_utils.status_utils import get_readable_file_size, get_readable_time
from ..helper.ext_utils.task_manager import pre_task_check
from ..helper.mirror_leech_utils.download_utils.yt_dlp_download import (
    YoutubeDLHelper,
    get_cookie_file,
)
from ..helper.telegram_helper.button_build import ButtonMaker
from ..helper.telegram_helper.message_utils import (
    auto_delete_message,
    delete_message,
    edit_message,
    send_message,
)
from .ytdlp import YtDlp, extract_info

_URL_RE = r"https?://[^\s<>\"']+"
_CLIP_RE = r"(?:^|\s)(\d{1,2}(?::\d{1,2}){1,2})\s*[-–—]\s*(\d{1,2}(?::\d{1,2}){1,2})(?=\s|$)"
_SESSION_TTL = 7200


def _parse_timecode(val: str | None) -> float | None:
    if not val:
        return None
    s = str(val).strip()
    if not s:
        return None
    parts = s.split(":")
    try:
        if len(parts) == 1:
            sec = float(parts[0])
            return sec if sec >= 0 else None
        if len(parts) == 2:
            m, sec = int(parts[0]), float(parts[1])
            return m * 60 + sec if m >= 0 and 0 <= sec < 60 else None
        if len(parts) == 3:
            h, m, sec = int(parts[0]), int(parts[1]), float(parts[2])
            return h * 3600 + m * 60 + sec if h >= 0 and 0 <= m < 60 and 0 <= sec < 60 else None
    except (TypeError, ValueError):
        return None
    return None


def _extract_clip_range(text: str, url: str) -> tuple[str | None, str | None, str]:
    rest = text.replace(url, " ", 1)
    m = re_search(_CLIP_RE, rest)
    if not m:
        return None, None, text
    s_str, e_str = m.group(1), m.group(2)
    s_sec, e_sec = _parse_timecode(s_str), _parse_timecode(e_str)
    if s_sec is None or e_sec is None or e_sec <= s_sec:
        return None, None, text
    cleaned = text.replace(m.group(0), " ", 1).strip()
    return s_str, e_str, cleaned

QUALITY_PRESETS = {
    "360p": {"label": "360p SD", "height": 360},
    "480p": {"label": "480p SD", "height": 480},
    "720p": {"label": "720p HD", "height": 720},
    "1080p": {"label": "1080p FHD", "height": 1080},
    "2k": {"label": "2K (1440p)", "height": 1440},
    "4k": {"label": "4K (2160p)", "height": 2160},
    "audio": {"label": "🎵 Аудио (MP3)", "height": 0},
}

SMART_SESSIONS: dict[str, dict] = {}
_SESSIONS_LOCK = Lock()


def _cleanup_sessions():
    now = time()
    expired = [
        sid
        for sid, sess in SMART_SESSIONS.items()
        if now - sess.get("created_at", 0) > _SESSION_TTL
    ]
    for sid in expired:
        SMART_SESSIONS.pop(sid, None)


def get_user_preset(user_id: int) -> str | None:
    preset = (user_data.get(user_id) or {}).get("SMART_DEFAULT_QUALITY")
    return preset if preset in QUALITY_PRESETS else None


def _build_ytdl_format(
    preset_key: str,
    audio_format_id: str | None = None,
    embed_subs: bool = False,
    subs_langs: list[str] | None = None,
    base_opt: dict | None = None,
    prefer_h264: bool = False,
) -> tuple[str, dict]:
    opt = dict(base_opt) if isinstance(base_opt, dict) else {}
    info = QUALITY_PRESETS.get(preset_key) or QUALITY_PRESETS["1080p"]
    height = info["height"]
    use_avc = prefer_h264 and 0 < height <= 1080

    if preset_key == "audio":
        qual = audio_format_id or "ba/b"
        postprocessors = list(opt.get("postprocessors") or [])
        postprocessors.append(
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "320",
            }
        )
        opt["postprocessors"] = postprocessors
    elif audio_format_id:
        if use_avc:
            qual = (
                f"bv*[height<={height}][vcodec^=avc1]+{audio_format_id}"
                f"/bv*[height<={height}]+{audio_format_id}"
                f"/bv*+{audio_format_id}/b[height<={height}]/bv*+ba/b"
            )
            opt.setdefault("merge_output_format", "mp4")
        else:
            qual = (
                f"bv*[height<={height}]+{audio_format_id}"
                f"/bv*+{audio_format_id}/b[height<={height}]/bv*+ba/b"
            )
    elif use_avc:
        qual = (
            f"bv*[height<={height}][vcodec^=avc1][ext=mp4]+ba[ext=m4a]"
            f"/bv*[vcodec^=avc1][ext=mp4]+ba[ext=m4a]"
            f"/bv*[vcodec^=avc1]+ba"
            f"/bv*[height<={height}][ext=mp4]+ba[ext=m4a]"
            f"/bv*[height<={height}]+ba/b[height<={height}]/bv*+ba/b"
        )
        opt.setdefault("merge_output_format", "mp4")
    else:
        qual = (
            f"bv*[height<={height}][ext=mp4]+ba[ext=m4a]"
            f"/bv*[height<={height}]+ba/b[height<={height}]/bv*+ba/b"
        )

    if subs_langs:
        opt["writesubtitles"] = True
        opt["writeautomaticsub"] = True
        opt["subtitleslangs"] = subs_langs
        opt.setdefault("sleep_interval_subtitles", 5)
        opt.setdefault("sleep_interval_requests", 1)
        opt.setdefault("subtitlesformat", "srt/vtt/best")
        if embed_subs and preset_key != "audio":
            opt["embedsubtitles"] = True
            postprocessors = list(opt.get("postprocessors") or [])
            postprocessors.append({"key": "FFmpegSubtitlesConvertor", "format": "srt"})
            postprocessors.append({"key": "FFmpegEmbedSubtitle", "already_have_subtitle": False})
            opt["postprocessors"] = postprocessors

    return qual, opt


def _extract_audio_tracks(info: dict) -> list[dict]:
    formats = info.get("formats") or []
    tracks = []
    seen = set()
    for f in formats:
        acodec = f.get("acodec")
        vcodec = f.get("vcodec")
        if not acodec or acodec == "none":
            continue
        if vcodec and vcodec != "none":
            continue
        fid = str(f.get("format_id") or "")
        if not fid or fid in seen:
            continue
        seen.add(fid)
        lang = f.get("language") or "und"
        abr = f.get("abr") or f.get("tbr") or 0
        ext = f.get("ext") or ""
        note = f.get("format_note") or ""
        size = f.get("filesize") or f.get("filesize_approx") or 0
        tracks.append(
            {
                "id": fid,
                "lang": lang,
                "ext": ext,
                "abr": round(abr) if abr else 0,
                "note": note,
                "size": get_readable_file_size(size) if size else "",
            }
        )
    tracks.sort(key=lambda x: (x["lang"] == "und", -x["abr"]))
    return tracks


def _extract_subtitles(info: dict) -> list[dict]:
    subs = {}
    for src_key, is_auto in (("subtitles", False), ("automatic_captions", True)):
        raw = info.get(src_key) or {}
        if not isinstance(raw, dict):
            continue
        for lang, items in raw.items():
            if lang not in subs:
                name = ""
                if isinstance(items, list) and items:
                    name = items[0].get("name") or ""
                subs[lang] = {
                    "lang": lang,
                    "name": name or lang,
                    "auto": is_auto,
                }
    result = list(subs.values())
    priority = {"ru": 0, "en": 1}
    result.sort(key=lambda x: (x["auto"], priority.get(x["lang"], 99), x["lang"]))
    return result[:40]


def _extract_video_qualities(info: dict) -> list[str]:
    formats = info.get("formats") or []
    heights = {int(f["height"]) for f in formats if f.get("height")}
    available = []
    for key, meta in QUALITY_PRESETS.items():
        if key == "audio":
            available.append(key)
        elif any(h <= meta["height"] for h in heights) or not heights:
            available.append(key)
    return available or list(QUALITY_PRESETS.keys())


def _extract_all_formats(info: dict) -> list[dict]:
    formats = info.get("formats") or []
    out = []
    for f in formats:
        fid = str(f.get("format_id") or "").strip()
        if not fid:
            continue
        vcodec = f.get("vcodec") or "none"
        acodec = f.get("acodec") or "none"
        if vcodec == "none" and acodec == "none":
            continue
        ext = f.get("ext") or ""
        size = f.get("filesize") or f.get("filesize_approx") or 0
        size_s = get_readable_file_size(size) if size else ""
        if vcodec == "none":
            kind = "audio"
            abr = f.get("abr") or f.get("tbr") or 0
            lang = f.get("language") or ""
            codec_s = acodec.split(".")[0]
            parts = ["🎵", lang.upper() if lang else "audio", ext, f"{round(abr)}k" if abr else "", codec_s, size_s]
            qual_expr = fid
        else:
            has_audio = acodec != "none"
            kind = "muxed" if has_audio else "video"
            h = f.get("height") or 0
            fps = f.get("fps") or 0
            res = f"{h}p{int(fps) if fps and fps > 30 else ''}" if h else (f.get("resolution") or "video")
            codec_s = vcodec.split(".")[0]
            icon = "🎬" if has_audio else "🎞"
            parts = [icon, res, ext, codec_s, size_s]
            qual_expr = fid if has_audio else f"{fid}+ba[ext=m4a]/{fid}+ba/{fid}"
        label = " ".join(p for p in parts if p)
        out.append(
            {
                "id": fid,
                "kind": kind,
                "label": label,
                "qual_expr": qual_expr,
                "height": int(f.get("height") or 0),
            }
        )
    out.sort(key=lambda x: (x["kind"] == "audio", -x["height"], x["id"]))
    return out


def serialize_session_for_tma(sid: str) -> dict | None:
    sess = SMART_SESSIONS.get(sid)
    if not sess:
        return None
    info = sess["info"]
    uid = sess["user_id"]
    preset = get_user_preset(uid) or "1080p"
    active_q = sess.get("temp_quality") or preset
    u_dict = user_data.get(uid) or {}
    return {
        "sid": sid,
        "url": sess["url"],
        "title": info.get("title") or "Без названия",
        "uploader": info.get("uploader") or info.get("channel") or "",
        "duration": info.get("duration") or 0,
        "duration_str": get_readable_time(info.get("duration") or 0)
        if info.get("duration")
        else "",
        "thumbnail": info.get("thumbnail") or "",
        "is_playlist": "entries" in info,
        "default_quality": preset,
        "selected_quality": active_q,
        "available_qualities": _extract_video_qualities(info),
        "all_formats": _extract_all_formats(info),
        "audio_tracks": _extract_audio_tracks(info),
        "subtitles": _extract_subtitles(info),
        "default_rclone_path": u_dict.get("RCLONE_PATH") or Config.RCLONE_PATH or "",
        "clip_mode": bool(u_dict.get("CLIP_MODE", False)),
        "clip_start": sess.get("clip_start") or "",
        "clip_end": sess.get("clip_end") or "",
        "subs_mode": bool(u_dict.get("SUBS_MODE", False)),
    }


def _card_text(sess: dict, first_time: bool = False) -> str:
    info = sess["info"]
    title = escape(str(info.get("title") or "Видео"))
    uploader = escape(str(info.get("uploader") or info.get("channel") or ""))
    dur = info.get("duration")
    dur_str = get_readable_time(dur) if dur else "—"
    is_pl = "entries" in info

    lines = [f"🎬 <b>{title}</b>"]
    meta_parts = []
    if uploader:
        meta_parts.append(f"👤 {uploader}")
    if dur:
        meta_parts.append(f"⏱ {dur_str}")
    if is_pl:
        meta_parts.append("📑 Плейлист")
    if meta_parts:
        lines.append(" • ".join(meta_parts))
    lines.append("")

    if first_time:
        lines.append(
            "👋 <b>Первый запуск!</b> Выберите качество по умолчанию.\n"
            "Оно сохранится в базу, и в следующий раз загрузка будет в один тап."
        )
    else:
        preset = get_user_preset(sess["user_id"]) or "1080p"
        raw_label = sess.get("temp_raw_label")
        temp_q = sess.get("temp_quality")
        if raw_label:
            lines.append(f"🤓 <b>Выбран точный формат:</b> <code>{escape(raw_label)}</code>")
        elif temp_q:
            lines.append(f"🎯 <b>Разовое качество:</b> {QUALITY_PRESETS[temp_q]['label']}")
        else:
            lines.append(f"⚡ <b>Пресет по умолчанию:</b> {QUALITY_PRESETS[preset]['label']}")
        if sess.get("clip_start") or sess.get("clip_end"):
            cs = escape(str(sess.get("clip_start") or "00:00"))
            ce = escape(str(sess.get("clip_end") or "конец"))
            lines.append(f"✂️ <b>Отрезок:</b> <code>{cs} — {ce}</code>")
        lines.append("Выберите действие:")

    return "\n".join(lines)


def _card_buttons(sess: dict, first_time: bool = False):
    sid = sess["sid"]
    buttons = ButtonMaker()
    if first_time:
        for key, meta in QUALITY_PRESETS.items():
            buttons.data_button(meta["label"], f"smartinit {sid} {key}")
        buttons.data_button("❌ Отмена", f"smartdl {sid} cancel", "footer")
        return buttons.build_menu(2)

    is_vps, dest_label = get_upload_dest_info(sess.get("user_id", 0))
    cloud_btn = f"☁️ Скачать и залить {'на' if is_vps else 'в'} {dest_label}"
    buttons.data_button(
        "📥 Скачать и прислать в Telegram",
        f"smartdl {sid} leech",
        style=ButtonStyle.PRIMARY,
    )
    buttons.data_button(
        cloud_btn,
        f"smartdl {sid} mirror",
        style=ButtonStyle.SUCCESS,
    )
    buttons.data_button("🎚 Качество (разово)", f"smartq {sid} menu", "f_body")
    base_url = (Config.BASE_URL or "").strip().rstrip("/")
    if base_url.startswith("https://"):
        buttons.web_app_button(
            "⚙️ Виджет (аудио/субт/папка)",
            f"{base_url}/webapp?sid={sid}",
            "f_body",
        )
    buttons.data_button("❌ Отмена", f"smartdl {sid} cancel", "footer")
    return buttons.build_menu(1, fb_cols=1)


def _quality_once_buttons(sid: str):
    buttons = ButtonMaker()
    for key, meta in QUALITY_PRESETS.items():
        buttons.data_button(meta["label"], f"smartq {sid} set {key}")
    buttons.data_button("🤓 Я Дотошный", f"smartq {sid} nerd 0", "f_body")
    buttons.data_button("⬅️ Назад", f"smartq {sid} back", "footer")
    return buttons.build_menu(2, fb_cols=1)


def _nerd_format_buttons(sess: dict, page: int = 0):
    sid = sess["sid"]
    all_fmts = sess.get("all_formats")
    if all_fmts is None:
        all_fmts = _extract_all_formats(sess["info"])
        sess["all_formats"] = all_fmts
    per_page = 10
    total = len(all_fmts)
    start = max(0, page * per_page)
    chunk = all_fmts[start : start + per_page]
    buttons = ButtonMaker()
    for fmt in chunk:
        buttons.data_button(fmt["label"][:52], f"smartq {sid} raw {fmt['id']}")
    if page > 0:
        buttons.data_button("⬅️ Пред.", f"smartq {sid} nerd {page - 1}", "f_body")
    if start + per_page < total:
        buttons.data_button("След. ➡️", f"smartq {sid} nerd {page + 1}", "f_body")
    buttons.data_button("⬅️ Назад", f"smartq {sid} menu", "footer")
    return buttons.build_menu(1, fb_cols=2)


async def launch_smart_ytdl(
    sid: str,
    mode: str,
    quality: str | None = None,
    audio_format_id: str | None = None,
    subs_langs: list[str] | None = None,
    embed_subs: bool = False,
    rclone_path: str | None = None,
    raw_format: str | None = None,
    clip_start: str | None = None,
    clip_end: str | None = None,
    compress: bool = False,
) -> tuple[bool, str]:
    sess = SMART_SESSIONS.get(sid)
    if not sess:
        return False, "Сессия ссылки истекла. Отправьте ссылку заново."

    is_leech = mode == "leech"
    if is_leech and Config.DISABLE_LEECH:
        return False, "Leech отключён владельцем бота."
    if not is_leech and Config.DISABLE_MIRROR:
        return False, "Mirror отключён владельцем бота."

    message = sess["message"]
    status_msg = sess["status_msg"]
    url = sess["url"]
    info = sess["info"]
    uid = sess["user_id"]

    preset_key = quality or sess.get("temp_quality") or get_user_preset(uid) or "1080p"
    if preset_key not in QUALITY_PRESETS:
        preset_key = "1080p"

    task = YtDlp(TgClient.bot, message, is_leech=is_leech)
    task.select = False
    task.name = ""
    task.up_dest = rclone_path if (not is_leech and rclone_path) else ""
    task.dump_dest = ""
    task.category = ""
    task.rc_flags = ""
    task.link = url
    task.source_url = url
    task.compress = bool(compress)
    task.thumb = ""
    task.split_size = 0
    task.sample_video = False
    task.screen_shots = False
    task.force_run = False
    task.force_download = False
    task.force_upload = False
    task.convert_audio = ""
    task.convert_video = ""
    task.name_swap = ""
    task.hybrid_leech = False
    task.thumbnail_layout = ""
    task.as_doc = False
    task.as_med = False
    task.folder_name = ""
    task.bot_trans = False
    task.user_trans = False

    check_msg, check_button = await pre_task_check(message)
    if check_msg:
        await auto_delete_message(await send_message(message, check_msg, check_button))
        return False, "Проверка перед запуском не пройдена."

    path = f"{DOWNLOAD_DIR}{task.mid}"
    await task.get_tag([""])

    base_opt = task.user_dict.get("YT_DLP_OPTIONS") or Config.YT_DLP_OPTIONS
    chosen_raw = raw_format or sess.get("temp_raw_format")
    if chosen_raw:
        qual = chosen_raw
        opt = dict(base_opt) if isinstance(base_opt, dict) else {}
        if subs_langs:
            opt["writesubtitles"] = True
            opt["writeautomaticsub"] = True
            opt["subtitleslangs"] = subs_langs
            opt.setdefault("sleep_interval_subtitles", 5)
            opt.setdefault("sleep_interval_requests", 1)
            opt.setdefault("subtitlesformat", "srt/vtt/best")
            if embed_subs:
                opt["embedsubtitles"] = True
                pp = list(opt.get("postprocessors") or [])
                pp.append({"key": "FFmpegSubtitlesConvertor", "format": "srt"})
                pp.append({"key": "FFmpegEmbedSubtitle", "already_have_subtitle": False})
                opt["postprocessors"] = pp
    else:
        qual, opt = _build_ytdl_format(
            preset_key,
            audio_format_id=audio_format_id,
            embed_subs=embed_subs,
            subs_langs=subs_langs,
            base_opt=base_opt if isinstance(base_opt, dict) else None,
            prefer_h264=is_leech,
        )

    c_start = clip_start if clip_start is not None else sess.get("clip_start")
    c_end = clip_end if clip_end is not None else sess.get("clip_end")
    clip_label = ""
    if task.user_dict.get("CLIP_MODE", False) and (c_start or c_end):
        s_sec = _parse_timecode(c_start) if c_start else 0.0
        e_sec = _parse_timecode(c_end) if c_end else float(info.get("duration") or 0)
        if s_sec is None or e_sec is None or e_sec <= s_sec:
            return False, "Некорректный диапазон таймкодов (проверьте От и До)."
        opt["download_ranges"] = [{"start_time": s_sec, "end_time": e_sec}]
        if not task.user_dict.get("CLIP_FAST", False):
            opt["force_keyframes_at_cuts"] = True
        clip_label = f"\n<b>Отрезок:</b> ✂️ {escape(str(c_start or '00:00'))} — {escape(str(c_end or 'конец'))}"

    try:
        await task.before_start()
    except Exception as e:
        err = str(e)
        await send_message(message, f"{task.tag} {err}")
        return False, err

    task._set_mode_engine()
    playlist = "entries" in info

    mode_label = "📥 Скачиваю и отправлю в Telegram" if is_leech else "☁️ Скачиваю и залью в облако"
    q_label = sess.get("temp_raw_label") or QUALITY_PRESETS[preset_key]["label"]
    try:
        await edit_message(
            status_msg,
            f"🚀 <b>Задача запущена</b>\n"
            f"<b>Режим:</b> {mode_label}\n"
            f"<b>Качество:</b> {q_label}{clip_label}",
        )
    except Exception:
        pass

    ydl = YoutubeDLHelper(task)
    bot_loop.create_task(
        ydl.add_download(
            path, qual, playlist, opt, pre_info=None if playlist else info
        )
    )
    SMART_SESSIONS.pop(sid, None)
    return True, "ok"


async def create_smart_session_from_url(uid: int, url: str) -> tuple[bool, str]:
    u_dict = user_data.get(uid) or {}
    cookie_to_use = get_cookie_file(u_dict)
    options = {
        "usenetrc": True,
        "cookiefile": cookie_to_use,
        "playlist_items": "0",
    }
    try:
        info = await sync_to_async(extract_info, url, options)
    except Exception as e:
        return False, str(e)[:250]
    if not isinstance(info, dict):
        return False, "Не удалось получить информацию о видео"

    status_msg = await TgClient.bot.send_message(
        chat_id=uid,
        text=f"🔍 <b>Подготовлено через виджет:</b>\n<code>{escape(url[:120])}</code>",
    )
    user_obj = await TgClient.bot.get_users(uid)
    status_msg.from_user = user_obj

    async with _SESSIONS_LOCK:
        _cleanup_sessions()
        sid = token_hex(6)
        SMART_SESSIONS[sid] = {
            "sid": sid,
            "user_id": uid,
            "chat_id": uid,
            "message": status_msg,
            "status_msg": status_msg,
            "url": url,
            "info": info,
            "temp_quality": None,
            "clip_start": None,
            "clip_end": None,
            "created_at": time(),
        }
    return True, sid


@new_task
async def smart_link_handler(client, message):
    if Config.DISABLE_YTDLP:
        return
    text = (message.text or "").strip()
    if not text or text.startswith("/"):
        return

    match = re_search(_URL_RE, text)
    if not match:
        return

    url = match.group(0).rstrip(").,;]")
    if (
        is_telegram_link(url)
        or is_magnet(url)
        or is_gdrive_link(url)
        or is_mega_link(url)
    ):
        return

    user = message.from_user or message.sender_chat
    if not user:
        return
    uid = user.id
    u_dict = user_data.get(uid) or {}

    clip_start = None
    clip_end = None
    check_text = text
    if u_dict.get("CLIP_MODE", False):
        clip_start, clip_end, check_text = _extract_clip_range(text, url)

    # В групповых чатах не перехватываем случайные ссылки, только в ЛС
    # (или можно оставить и в авторизованных чатах, если сообщение состоит в основном из ссылки)
    if message.chat.type != ChatType.PRIVATE and len(check_text) > len(url) + 20:
        return

    status_msg = await send_message(message, "🔍 <b>Анализирую ссылку...</b>")
    if not isinstance(status_msg, type(message)):
        return

    cookie_to_use = get_cookie_file(u_dict)
    options = {
        "usenetrc": True,
        "cookiefile": cookie_to_use,
        "playlist_items": "0",
    }

    try:
        info = await sync_to_async(extract_info, url, options)
    except Exception as e:
        err = escape(str(e)[:250])
        await edit_message(
            status_msg,
            f"❌ <b>Не удалось получить видео по ссылке:</b>\n<code>{err}</code>",
        )
        return

    if not isinstance(info, dict):
        await delete_message(status_msg)
        return

    async with _SESSIONS_LOCK:
        _cleanup_sessions()
        sid = token_hex(6)
        sess = {
            "sid": sid,
            "user_id": uid,
            "chat_id": message.chat.id,
            "message": message,
            "status_msg": status_msg,
            "url": url,
            "info": info,
            "temp_quality": None,
            "clip_start": clip_start,
            "clip_end": clip_end,
            "created_at": time(),
        }
        SMART_SESSIONS[sid] = sess

    first_time = get_user_preset(uid) is None
    await edit_message(
        status_msg,
        _card_text(sess, first_time=first_time),
        _card_buttons(sess, first_time=first_time),
    )


@new_task
async def smart_init_cb(client, query):
    data = query.data.split()
    if len(data) < 3:
        await query.answer()
        return
    _, sid, qual_key = data[0], data[1], data[2]
    sess = SMART_SESSIONS.get(sid)
    if not sess:
        await query.answer("Сессия истекла, отправьте ссылку заново.", show_alert=True)
        return
    if query.from_user.id != sess["user_id"]:
        await query.answer("Это меню не для вас.", show_alert=True)
        return
    if qual_key not in QUALITY_PRESETS:
        await query.answer("Неизвестное качество.", show_alert=True)
        return

    update_user_ldata(sess["user_id"], "SMART_DEFAULT_QUALITY", qual_key)
    await database.update_user_data(sess["user_id"])
    await query.answer(f"Сохранено по умолчанию: {QUALITY_PRESETS[qual_key]['label']}")
    await edit_message(
        query.message,
        _card_text(sess, first_time=False),
        _card_buttons(sess, first_time=False),
    )


@new_task
async def smart_quality_cb(client, query):
    data = query.data.split()
    if len(data) < 3:
        await query.answer()
        return
    _, sid, action = data[0], data[1], data[2]
    sess = SMART_SESSIONS.get(sid)
    if not sess:
        await query.answer("Сессия истекла, отправьте ссылку заново.", show_alert=True)
        return
    if query.from_user.id != sess["user_id"]:
        await query.answer("Это меню не для вас.", show_alert=True)
        return

    await query.answer()
    if action == "menu":
        await edit_message(
            query.message,
            "🎚 <b>Выберите качество только для этой ссылки</b>\n"
            "<i>Основной пресет при этом не изменится:</i>",
            _quality_once_buttons(sid),
        )
    elif action == "set" and len(data) >= 4:
        qual_key = data[3]
        if qual_key in QUALITY_PRESETS:
            sess["temp_quality"] = qual_key
            sess.pop("temp_raw_format", None)
            sess.pop("temp_raw_label", None)
        await edit_message(
            query.message,
            _card_text(sess, first_time=False),
            _card_buttons(sess, first_time=False),
        )
    elif action == "nerd":
        page = int(data[3]) if len(data) >= 4 and data[3].isdigit() else 0
        all_fmts = sess.get("all_formats") or _extract_all_formats(sess["info"])
        sess["all_formats"] = all_fmts
        total_pages = max(1, (len(all_fmts) + 9) // 10)
        await edit_message(
            query.message,
            f"🤓 <b>Режим «Я Дотошный»</b> (стр. {page + 1}/{total_pages})\n"
            f"<i>Всего форматов: {len(all_fmts)}. Выберите точный поток (для видео без звука аудио подклеится автоматически):</i>",
            _nerd_format_buttons(sess, page),
        )
    elif action == "raw" and len(data) >= 4:
        fid = data[3]
        all_fmts = sess.get("all_formats") or _extract_all_formats(sess["info"])
        picked = next((f for f in all_fmts if f["id"] == fid), None)
        if picked:
            sess["temp_raw_format"] = picked["qual_expr"]
            sess["temp_raw_label"] = picked["label"]
        await edit_message(
            query.message,
            _card_text(sess, first_time=False),
            _card_buttons(sess, first_time=False),
        )
    elif action == "back":
        await edit_message(
            query.message,
            _card_text(sess, first_time=False),
            _card_buttons(sess, first_time=False),
        )


@new_task
async def smart_action_cb(client, query):
    data = query.data.split()
    if len(data) < 3:
        await query.answer()
        return
    _, sid, action = data[0], data[1], data[2]
    sess = SMART_SESSIONS.get(sid)
    if not sess:
        await query.answer("Сессия истекла, отправьте ссылку заново.", show_alert=True)
        return
    if query.from_user.id != sess["user_id"]:
        await query.answer("Это меню не для вас.", show_alert=True)
        return

    if action == "cancel":
        SMART_SESSIONS.pop(sid, None)
        await query.answer("Отменено")
        await edit_message(query.message, "❌ Загрузка отменена.")
        return

    if action in ("leech", "mirror"):
        await query.answer("Запускаю загрузку...")
        ok, err = await launch_smart_ytdl(sid, action)
        if not ok:
            await edit_message(query.message, f"❌ <b>Ошибка запуска:</b> {escape(err)}")


@new_task
async def webapp_cmd(client, message):
    base_url = (Config.BASE_URL or "").strip().rstrip("/")
    if not base_url.startswith("https://"):
        await send_message(
            message,
            "⚠️ <b>Telegram Mini App требует HTTPS.</b>\n"
            "Настройте <code>BASE_URL</code> с <code>https://</code> (например, через Cloudflare Tunnel или Nginx).",
        )
        return
    buttons = ButtonMaker()
    buttons.web_app_button(
        "🚀 Открыть панель управления",
        f"{base_url}/webapp",
        style=ButtonStyle.PRIMARY,
    )
    await send_message(
        message,
        "🎛 <b>Панель управления загрузками</b>\n"
        "Очередь задач, пресеты качества и настройки облака:",
        buttons.build_menu(1),
    )
