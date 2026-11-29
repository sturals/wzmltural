from asyncio import sleep
from os import environ

from aiofiles import open as aiopen
from aiofiles.os import path as aiopath

from ... import LOGGER, bot_loop
from ...core.config_manager import Config


TUNNEL_URL_FILE = environ.get("TUNNEL_URL_FILE", "/data/tunnel_url.txt")
_LAST_MENU_URL = ""


async def sync_menu_button(url: str | None = None, chat_id: int | None = None):
    global _LAST_MENU_URL
    target = (url or Config.BASE_URL or "").strip().rstrip("/")
    if not target.startswith("https://"):
        return
    try:
        from pyrogram.types import MenuButtonWebApp, WebAppInfo
        from ...core.tg_client import TgClient

        if TgClient.bot is None:
            return
        menu_btn = MenuButtonWebApp(
            text="Панель",
            web_app=WebAppInfo(url=f"{target}/webapp"),
        )
        if chat_id:
            await TgClient.bot.set_chat_menu_button(
                chat_id=chat_id, menu_button=menu_btn
            )
            return
        if _LAST_MENU_URL == target:
            return
        await TgClient.bot.set_chat_menu_button(menu_button=menu_btn)
        if Config.OWNER_ID:
            try:
                await TgClient.bot.set_chat_menu_button(
                    chat_id=Config.OWNER_ID, menu_button=menu_btn
                )
            except Exception:
                pass
        _LAST_MENU_URL = target
        LOGGER.info(f"MenuButtonWebApp updated -> {target}/webapp")
    except Exception as e:
        LOGGER.warning(f"MenuButtonWebApp update failed: {e}")


async def _read_tunnel_url():
    try:
        if not await aiopath.isfile(TUNNEL_URL_FILE):
            return None
        async with aiopen(TUNNEL_URL_FILE, "r") as f:
            url = (await f.read()).strip()
        return url or None
    except Exception as e:
        LOGGER.warning(f"tunnel_monitor: read failed: {e}")
        return None


async def _tunnel_monitor_loop():
    LOGGER.info("tunnel_monitor: started")
    while True:
        try:
            url = await _read_tunnel_url()
            if url and Config.BASE_URL != url:
                Config.BASE_URL = url
                LOGGER.info(f"tunnel_monitor: BASE_URL = {url}")
            if Config.BASE_URL and _LAST_MENU_URL != Config.BASE_URL.rstrip("/"):
                await sync_menu_button(Config.BASE_URL)
        except Exception as e:
            LOGGER.error(f"tunnel_monitor: {e}")
        await sleep(5)


async def apply_tunnel_url_once():
    url = await _read_tunnel_url()
    if url:
        Config.BASE_URL = url
        LOGGER.info(f"tunnel_monitor: initial BASE_URL = {url}")
        await sync_menu_button(url)
    return url


def start_tunnel_monitor():
    bot_loop.create_task(_tunnel_monitor_loop())
    LOGGER.info("tunnel_monitor: background monitor started")
