# Fastly CDN · Telegram bot

Управление Fastly CDN прямо из Telegram: создание сервиса в пару шагов, клонирование версий,
смена порта хоста, VCL-сниппеты, активация и откат, несколько аккаунтов, доступ только по разрешению админа.

## Установка на сервер — одна команда

```bash
curl -fsSL https://raw.githubusercontent.com/k9032431-cmd/Fastly_Bot/main/install.sh | sudo bash
```

Скрипт спросит токен бота (@BotFather) и ваш Telegram ID (@userinfobot), поставит всё нужное
в `/opt/fastly-bot` и запустит бота как службу systemd (автозапуск и перезапуск при сбоях).

- **Обновить** — запустить ту же команду ещё раз (настройки и база сохраняются).
- **Сменить токен или админа** — `... | sudo RECONFIGURE=1 bash`
- **Без вопросов** — `... | sudo BOT_TOKEN=123:abc ADMIN_ID=111 bash`
- Логи: `journalctl -u fastly-bot -f` · перезапуск: `systemctl restart fastly-bot`

Подходит Ubuntu / Debian / CentOS / Rocky / Fedora с Python 3.9+.

## Что умеет

| Раздел | Возможности |
|---|---|
| **Новый CDN** | название → домен (`arsi` → `arsi.global.ssl.fastly.net`) → хост. Бот создаёт сервис, домен, хост (443 + TLS по умолчанию) и активирует версию. При ошибке недоделанный сервис удаляется |
| **Версии** | список, просмотр, «Клонировать и изменить», активация, откат на старую версию |
| **Хост** | смена порта (80 / 443 / 8080 / 8443 / свой), TLS вкл/выкл, override host |
| **VCL сниппеты** | название → placement (`recv` по умолчанию) → код; есть кнопка со стандартным кодом `h3.alt_svc(); return(pass);`. Просмотр и удаление |
| **Сервис** | очистка кэша (purge all), удаление (с деактивацией) |
| **Аккаунты** | вход по email + пароль (+ 2FA) или по API-токену, переключение, удаление |
| **Доступ** | бот приватный: чужие отправляют заявку, админ одобряет/отклоняет, выдаёт доступ по ID или пересланному сообщению, забирает доступ |

### Про вход по email и паролю
Бот отправляет email и пароль в Fastly (`POST /tokens`) и получает API-токен. **Пароль нигде не сохраняется**,
а сообщение с ним сразу удаляется из чата. Если у аккаунта включена 2FA, бот спросит код.
Аккаунты, в которые входят через Google/SSO, пароля не имеют. Для них используйте API-токен
(Account → API tokens → Create token, scope **Global**).

### Безопасность
- API-токены хранятся в SQLite в зашифрованном виде (Fernet, ключ `SECRET_KEY` в `.env` с правами 600).
- Бот работает от отдельного системного пользователя `fastlybot`.
- Работает только в личных сообщениях; группы игнорируются.

## PasarGuard · подписки через Google Drive (googleapis.com)

Отдельный скрипт для сервера с панелью PasarGuard. Каждый пользователь получает ссылку подписки вида
`https://www.googleapis.com/drive/v3/files/<ID>?key=<API_KEY>&alt=media`.

```bash
bash <(curl -fsSL https://raw.githubusercontent.com/k9032431-cmd/Fastly_Bot/main/google-sub.sh)
```

Скрипт сам: ставит gcloud → вход в Google (ссылка + код) → проект + Drive API + API-ключ (оплата не нужна) →
служба `pg-gdrive`, которая каждые 5 минут кладёт подписку каждого пользователя в файл на вашем Google Drive.
Ссылка пишется в «Заметку» пользователя в панели (только ссылка) и в `/opt/pg-gdrive/links.txt`.

- `pg-gdrive link USER` — ссылка пользователя · `pg-gdrive links` — все · `pg-gdrive sync` — сейчас
- Логи: `journalctl -u pg-gdrive` · другой период: `SYNC_MIN=10 bash <(curl …)`

## Локальный запуск

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.example .env   # заполнить BOT_TOKEN, ADMIN_ID, SECRET_KEY
.venv/bin/python -m fastly_bot
```

## Структура

```
fastly_bot/
  __main__.py        запуск
  config.py          .env
  db.py              SQLite: пользователи, заявки, аккаунты
  fastly.py          клиент Fastly API
  ui.py              экраны, клавиатуры, состояния
  handlers/
    common.py        /start, меню, контроль доступа, ошибки
    accounts.py      аккаунты и вход
    create.py        мастер «Новый CDN»
    services.py      сервисы, версии, хост, VCL, purge, удаление
    admin.py         администрирование
install.sh           установка/обновление одной командой
```
