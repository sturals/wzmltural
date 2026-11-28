# Инструкция по настройке постоянного Cloudflare Tunnel + Rclone Serve для WZML-X

> Этот документ предназначен для AI-агента или администратора, который будет переводить бота с временного `trycloudflare.com` на постоянный домен и настраивать HTTPS-доступ к Rclone Serve.

## Входные данные от пользователя
Перед началом работы запроси у пользователя:
1. Домен, подключённый к Cloudflare (например, `example.com`).
2. `CLOUDFLARE_TUNNEL_TOKEN` (токен Named Tunnel из Cloudflare Zero Trust → Networks → Tunnels, начинается с `eyJ...`).
3. Выбранные поддомены:
   - Для веб-сервера и Telegram Mini App: например, `bot.example.com` (проксирует на `http://localhost:8080`).
   - (Опционально) Для Rclone Serve: например, `files.example.com` (проксирует на `http://localhost:8089`).

---

## Шаг 1. Настройка Public Hostname в Cloudflare Zero Trust
В панели Cloudflare Zero Trust → Tunnels → созданный туннель → **Public Hostname**:
1. Добавить hostname `bot.example.com` → Service: `HTTP`, URL: `localhost:8080`.
2. (Опционально) Добавить hostname `files.example.com` → Service: `HTTP`, URL: `localhost:8089`.

---

## Шаг 2. Обновление `docker-compose.yml`
Заменить сборку временного туннеля (`tunnel.Dockerfile`) на официальный образ `cloudflare/cloudflared:latest` с токеном:

```yaml
services:
  app:
    build: .
    command: bash start.sh
    restart: unless-stopped
    volumes:
      - ./config.py:/usr/src/app/config.py:ro
      - ./accounts:/usr/src/app/accounts
      - ./rclone.conf:/usr/src/app/rclone.conf
      - ./cookies/cookies.txt:/usr/src/app/cookies.txt
      - ./downloads:/usr/src/app/downloads
    expose:
      - "8080"
    ports:
      - "8089:8089" # Можно убрать, если Rclone Serve проксируется через files.example.com

  tunnel:
    image: cloudflare/cloudflared:latest
    restart: unless-stopped
    command: tunnel --no-autoupdate run --token <CLOUDFLARE_TUNNEL_TOKEN>
    network_mode: "service:app"
```

---

## Шаг 3. Обновление `config.py` (и БД при необходимости)
1. Прописать постоянный `BASE_URL` с `https://`:
   ```python
   BASE_URL = "https://bot.example.com"
   ```
2. Настроить Rclone Serve:
   ```python
   RCLONE_SERVE_URL = "https://files.example.com" # либо "http://<VPS_IP>:8089"
   RCLONE_SERVE_PORT = 8089
   SHOW_CLOUD_LINK = True
   ```
3. Если ранее использовался временный туннель, убедиться, что `config.py` перезаписал значения в MongoDB (WZML-X при изменении `config.py` автоматически обновляет настройки, либо обновить `BASE_URL` через `/bsetting`).

---

## Шаг 4. Применение и проверка
Выполнить на VPS в папке проекта:
```bash
docker compose up -d --build
docker compose logs -f app
```
Проверить:
1. В логах `app` должно быть `MenuButtonWebApp updated -> https://bot.example.com/webapp`.
2. По адресу `https://bot.example.com/webapp` открывается страница Mini App.
3. При нажатии кнопки «Студия» в Telegram открывается Mini App с постоянным URL.
4. (Опционально) В `@BotFather` можно прописать `https://bot.example.com/webapp` в настройках **Main Mini App** (кнопка «Open App» в профиле бота), так как URL больше не меняется.
