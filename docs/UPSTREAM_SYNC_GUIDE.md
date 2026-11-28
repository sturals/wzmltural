# Инструкция для AI-агента: безопасное обновление форка от оригинального WZML-X (upstream)

Этот репозиторий (`sturals/wzmltural`) является форком **WZML-X (`v3.1.11-x`)** с собственными доработками (перехват ссылок без команд, пресеты качества, Telegram Mini App, многопользовательская авторизация по заявке, лимиты нагрузки на VPS).

## Цель
Подтянуть багфиксы и обновления из оригинального репозитория WZML-X, **не потеряв и не сломав** наши кастомные модули и точки интеграции.

---

## Карта наших доработок (что НЕЛЬЗЯ затереть)

### Новые файлы (конфликтов при merge быть не должно)
- `bot/modules/smart_ytdl.py` — перехват ссылок без команд, пресеты качества (`360p`..`4k`, `audio`), режим «🤓 Я Дотошный», команда `/webapp`.
- `bot/core/tma_server.py` — внутренний aiohttp-сервер (`127.0.0.1:8092`) для Mini App: сессии, rclone-папки, очередь, настройки `/usetting` и `/bsetting`, сводка нагрузки и лимиты пользователей.
- `web/tma_routes.py` — FastAPI-роуты `/webapp` и `/api/tma/*` с валидацией подписи Telegram `initData`.
- `web/templates/webapp.html` — двуязычный (RU/EN) интерфейс Telegram Mini App.
- `docs/CLOUDFLARE_RCLONE_SETUP.md` — инструкция по Named Cloudflare Tunnel + Rclone Serve.

### Точки интеграции в оригинальных файлах (возможны merge-конфликты)
1. `bot/modules/__init__.py`:
   - Экспорт `smart_link_handler`, `smart_init_cb`, `smart_quality_cb`, `smart_action_cb`, `webapp_cmd` из `.smart_ytdl`.
   - Экспорт `request_auth_cb`, `admin_auth_cb` из `.services`.
2. `bot/core/handlers.py`:
   - Импорт `text` из `pyrogram.filters`.
   - Регистрация `webapp_cmd`, `smartinit`, `smartq`, `smartdl`, `smart_link_handler` (`group=1`).
   - Регистрация `reqauth` и `authreq` (`CustomFilters.sudo`).
   - Вызов `await sync_menu_button()` в конце `add_handlers()`.
3. `bot/core/startup.py`:
   - Передача `OWNER_ID={Config.OWNER_ID}` в `env` перед запуском `gunicorn`.
   - Вызов `await start_tma_server()`.
4. `bot/helper/ext_utils/tunnel_monitor.py`:
   - Функция `sync_menu_button(url, chat_id)` и её вызов при смене `BASE_URL`.
5. `bot/modules/services.py`:
   - Ветка `else` в `start()` с кнопкой `reqauth` и хендлеры `request_auth_cb`, `admin_auth_cb`.
6. `bot/helper/listeners/task_listener.py`:
   - Учёт активности в `bot_cache["user_activity"]` в начале `on_download_start()`.
7. `web/wserver.py`:
   - Подключение `app.include_router(tma_router)` после создания `app = FastAPI(...)`.

---

## Пошаговый алгоритм обновления для бота-исполнителя

1. **Проверить чистоту рабочего дерева:**
   ```bash
   git status
   ```
   Если есть незакоммиченные изменения — сначала сохранить их.

2. **Добавить upstream (если ещё не добавлен) и получить изменения:**
   ```bash
   git remote get-url upstream || git remote add upstream https://github.com/SilentDemonSD/WZML-X.git
   git fetch upstream
   ```
   *(Уточни у пользователя ветку upstream, по умолчанию `wzv3`).*

3. **Создать резервную ветку перед слиянием:**
   ```bash
   git branch backup-before-upstream
   ```

4. **Выполнить слияние:**
   ```bash
   git merge upstream/wzv3
   ```

5. **Разрешение конфликтов (если возникли):**
   - Для файлов из списка **«Точки интеграции»** выше: **сохранить обе части** — принять фикс/код из `upstream` и аккуратно оставить наши вызовы/импорты/хендлеры.
   - Никогда не удалять наши новые файлы (`smart_ytdl.py`, `tma_server.py`, `tma_routes.py`, `webapp.html`).

6. **Проверка после слияния:**
   - Проверить синтаксис всех изменённых файлов:
     ```bash
     python -m py_compile bot/modules/smart_ytdl.py bot/core/tma_server.py bot/core/handlers.py bot/core/startup.py bot/modules/__init__.py bot/helper/ext_utils/tunnel_monitor.py bot/helper/listeners/task_listener.py web/tma_routes.py web/wserver.py
     ```
   - Если в `config_sample.py` появились новые обязательные переменные, проверить их наличие по умолчанию в `bot/core/config_manager.py`.

7. **Запушить и обновить VPS:**
   ```bash
   git push origin HEAD
   ```
   На VPS выполнить: `git pull && docker compose up -d --build`.
