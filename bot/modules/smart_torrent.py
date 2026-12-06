from asyncio import Lock, sleep
from html import escape
from os import makedirs
from re import search as re_search
from secrets import token_hex
from time import time
from urllib.parse import parse_qs, unquote_plus, urlparse

from pyrogram.enums import ButtonStyle, ChatType

from .. import DOWNLOAD_DIR, LOGGER, bot_loop, task_dict, task_dict_lock
from ..core.config_manager import Config
from ..core.tg_client import TgClient
from ..helper.ext_utils.bot_utils import get_upload_dest_info, new_task
from ..helper.ext_utils.links_utils import is_magnet
from ..helper.ext_utils.task_manager import pre_task_check
from ..helper.mirror_leech_utils.download_utils.aria2_download import add_aria2_download
from ..helper.mirror_leech_utils.download_utils.qbit_download import add_qb_torrent
from ..helper.telegram_helper.button_build import ButtonMaker
from ..helper.telegram_helper.message_utils import (
    auto_delete_message,
    edit_message,
    send_message,
)
from .mirror_leech import Mirror

_MAGNET_RE = r"magnet:\?xt=urn:[^\s<>\"']+"
_SESSION_TTL = 7200

SMART_TORRENT_SESSIONS: dict[str, dict] = {}
_TOR_LOCK = Lock()


def _cleanup_tor_sessions():
    now = time()
    expired = [
        tsid
        for tsid, sess in SMART_TORRENT_SESSIONS.items()
        if now - sess.get("created_at", 0) > _SESSION_TTL
    ]
    for tsid in expired:
        SMART_TORRENT_SESSIONS.pop(tsid, None)


def _extract_magnet_name(magnet: str) -> str:
    try:
        qs = parse_qs(urlparse(magnet).query)
        dn = qs.get("dn", [])
        if dn:
            return unquote_plus(dn[0])
    except Exception:
        pass
    return "Magnet Torrent"


def _tor_card_text(sess: dict) -> str:
    name = escape(sess.get("name") or "Торрент")
    kind = "🧲 Magnet" if sess.get("is_magnet") else "📄 .torrent файл"
    is_vps, _ = get_upload_dest_info(sess.get("user_id", 0))
    text = (
        f"<b>{kind}</b>\n"
        f"📦 <b>Название:</b> <code>{name}</code>\n\n"
        "Выберите действие или откройте виджет для выбора файлов и опций:"
    )
    if is_vps:
        text += (
            "\n\n💡 <i>Если внутри папка с несколькими файлами — включите "
            "<b>📦 Сжать в ZIP</b> кнопкой ниже, чтобы получить одну ссылку на архив. "
            "Иначе файлы будут доступны в разделе «☁️ Файлы на VPS».</i>"
        )
    return text


def _tor_card_buttons(sess: dict):
    tsid = sess["tsid"]
    is_vps, dest_label = get_upload_dest_info(sess.get("user_id", 0))
    cloud_btn = f"☁️ Скачать и залить {'на' if is_vps else 'в'} {dest_label}"
    zip_on = bool(sess.get("compress"))
    zip_label = "📦 Сжать в ZIP: ✅ Вкл" if zip_on else "📦 Сжать в ZIP: ⬜ Выкл"
    buttons = ButtonMaker()
    buttons.data_button(
        "📥 Скачать и прислать в Telegram",
        f"smarttor {tsid} leech",
        style=ButtonStyle.PRIMARY,
    )
    buttons.data_button(
        cloud_btn,
        f"smarttor {tsid} mirror",
        style=ButtonStyle.SUCCESS,
    )
    buttons.data_button(zip_label, f"smarttor {tsid} toggle_zip", "f_body")
    base_url = (Config.BASE_URL or "").strip().rstrip("/")
    if base_url.startswith("https://"):
        buttons.web_app_button(
            "⚙️ Опции / Файлы (Виджет)",
            f"{base_url}/webapp?tsid={tsid}",
            "f_body",
        )
    buttons.data_button("❌ Отмена", f"smarttor {tsid} cancel", "footer")
    return buttons.build_menu(1, fb_cols=1)


def serialize_torrent_session(tsid: str) -> dict | None:
    sess = SMART_TORRENT_SESSIONS.get(tsid)
    if not sess:
        return None
    return {
        "tsid": tsid,
        "name": sess.get("name") or "Torrent",
        "is_magnet": bool(sess.get("is_magnet")),
        "link": sess.get("link") or "",
    }


async def launch_smart_torrent(
    tsid: str | None = None,
    mode: str = "leech",
    engine: str = "qbit",
    select_files: bool = False,
    extract: bool = False,
    compress: bool = False,
    as_doc: bool = False,
    rclone_path: str | None = None,
    direct_link: str | None = None,
    uid: int = 0,
) -> tuple[bool, str]:
    sess = SMART_TORRENT_SESSIONS.get(tsid) if tsid else None
    if tsid and not sess:
        return False, "Сессия торрента истекла. Отправьте ссылку заново."

    is_leech = mode == "leech"
    if is_leech and Config.DISABLE_LEECH:
        return False, "Leech отключён владельцем бота."
    if not is_leech and Config.DISABLE_MIRROR:
        return False, "Mirror отключён владельцем бота."
    if Config.DISABLE_TORRENTS:
        return False, "Торренты отключены владельцем бота."

    use_qbit = engine != "aria2"
    if sess:
        message = sess["message"]
        status_msg = sess["status_msg"]
        link = sess["link"]
        tor_name = sess.get("name") or "Torrent"
    else:
        if not direct_link or not uid:
            return False, "Missing link or user"
        link = direct_link
        tor_name = _extract_magnet_name(link) if is_magnet(link) else "Torrent"
        status_msg = await TgClient.bot.send_message(
            chat_id=uid,
            text=f"🚀 <b>Запускаю торрент:</b>\n<code>{escape(tor_name)}</code>",
        )
        message = status_msg
        # Ensure Mirror attributes resolve to the real user, not the bot
        message.from_user = await TgClient.bot.get_users(uid)

    task = Mirror(TgClient.bot, message, is_qbit=use_qbit, is_leech=is_leech)
    task.user_id = uid or task.user_id
    task.select = bool(select_files)
    task.extract = bool(extract)
    task.compress = bool(compress)
    task.as_doc = bool(as_doc)
    task.as_med = False
    task.name = ""
    task.up_dest = rclone_path if (not is_leech and rclone_path) else ""
    task.dump_dest = ""
    task.category = ""
    task.rc_flags = ""
    task.link = link
    task.source_url = link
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
    task.folder_name = ""
    task.bot_trans = False
    task.user_trans = False
    task.multi = 0
    task.join = False
    task.seed = False

    check_msg, check_button = await pre_task_check(message)
    if check_msg:
        await auto_delete_message(await send_message(message, check_msg, check_button))
        return False, "Проверка перед запуском не пройдена."

    path = f"{DOWNLOAD_DIR}{task.mid}"
    await task.get_tag([""])

    try:
        await task.before_start()
    except Exception as e:
        err = str(e)
        await send_message(message, f"{task.tag} {err}")
        return False, err

    task._set_mode_engine()
    mode_lbl = "📥 В Telegram" if is_leech else "☁️ В облако"
    eng_lbl = "qBittorrent" if use_qbit else "Aria2"
    try:
        await edit_message(
            status_msg,
            f"🚀 <b>Торрент запущен</b>\n"
            f"<b>Режим:</b> {mode_lbl} • <b>Движок:</b> {eng_lbl}\n"
            f"<b>Имя:</b> <code>{escape(tor_name)}</code>",
        )
    except Exception:
        pass

    if use_qbit:
        bot_loop.create_task(add_qb_torrent(task, path, None, None))
    else:
        bot_loop.create_task(add_aria2_download(task, path, "", None, None))

    if tsid:
        SMART_TORRENT_SESSIONS.pop(tsid, None)

    gid = ""
    if select_files:
        for _ in range(25):
            async with task_dict_lock:
                tk = task_dict.get(task.mid)
            if tk is not None:
                try:
                    if hasattr(tk, "update"):
                        await tk.update()
                    gid = str(tk.gid() or "")
                except Exception:
                    gid = ""
                if gid:
                    break
            await sleep(0.4)

    return True, gid or "ok"


@new_task
async def smart_magnet_handler(client, message):
    if Config.DISABLE_TORRENTS:
        return
    text = (message.text or "").strip()
    if not text or text.startswith("/"):
        return
    match = re_search(_MAGNET_RE, text)
    if not match:
        return
    if message.chat.type != ChatType.PRIVATE and len(text) > len(match.group(0)) + 20:
        return

    magnet = match.group(0)
    user = message.from_user or message.sender_chat
    if not user:
        return

    async with _TOR_LOCK:
        _cleanup_tor_sessions()
        tsid = token_hex(6)
        sess = {
            "tsid": tsid,
            "user_id": user.id,
            "chat_id": message.chat.id,
            "message": message,
            "status_msg": None,
            "link": magnet,
            "name": _extract_magnet_name(magnet),
            "is_magnet": True,
            "created_at": time(),
        }
        SMART_TORRENT_SESSIONS[tsid] = sess

    status_msg = await send_message(
        message, _tor_card_text(sess), _tor_card_buttons(sess)
    )
    sess["status_msg"] = status_msg


@new_task
async def smart_torrent_file_handler(client, message):
    if Config.DISABLE_TORRENTS:
        return
    doc = message.document
    if not doc or not (doc.file_name or "").lower().endswith(".torrent"):
        return
    if message.caption and message.caption.strip().startswith("/"):
        return

    user = message.from_user or message.sender_chat
    if not user:
        return

    makedirs(DOWNLOAD_DIR, exist_ok=True)
    tsid = token_hex(6)
    local_path = f"{DOWNLOAD_DIR}tor_{tsid}.torrent"
    await message.download(file_name=local_path)

    async with _TOR_LOCK:
        _cleanup_tor_sessions()
        sess = {
            "tsid": tsid,
            "user_id": user.id,
            "chat_id": message.chat.id,
            "message": message,
            "status_msg": None,
            "link": local_path,
            "name": doc.file_name or "file.torrent",
            "is_magnet": False,
            "created_at": time(),
        }
        SMART_TORRENT_SESSIONS[tsid] = sess

    status_msg = await send_message(
        message, _tor_card_text(sess), _tor_card_buttons(sess)
    )
    sess["status_msg"] = status_msg


@new_task
async def smart_torrent_cb(client, query):
    data = query.data.split()
    if len(data) < 3:
        return await query.answer()
    _, tsid, action = data[0], data[1], data[2]
    sess = SMART_TORRENT_SESSIONS.get(tsid)
    if not sess:
        return await query.answer("Сессия истекла, отправьте заново.", show_alert=True)
    if query.from_user.id != sess["user_id"]:
        return await query.answer("Это меню не для вас.", show_alert=True)

    if action == "cancel":
        SMART_TORRENT_SESSIONS.pop(tsid, None)
        await query.answer("Отменено")
        return await edit_message(query.message, "❌ Торрент отменён.")

    if action == "toggle_zip":
        sess["compress"] = not bool(sess.get("compress"))
        await query.answer(
            "📦 ZIP: Включено" if sess["compress"] else "📦 ZIP: Выключено"
        )
        return await edit_message(
            query.message, _tor_card_text(sess), _tor_card_buttons(sess)
        )

    if action in ("leech", "mirror"):
        await query.answer("Запускаю торрент...")
        ok, err = await launch_smart_torrent(
            tsid=tsid, mode=action, compress=bool(sess.get("compress"))
        )
        if not ok:
            await edit_message(query.message, f"❌ <b>Ошибка:</b> {escape(err)}")
