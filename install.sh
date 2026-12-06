#!/usr/bin/env bash
# Fastly CDN Telegram bot — установка и обновление одной командой.
#
#   curl -fsSL https://raw.githubusercontent.com/k9032431-cmd/Fastly_Bot/main/install.sh | sudo bash
#
# Без вопросов:  ... | sudo BOT_TOKEN=123:abc ADMIN_ID=111 bash
# Повторный запуск = обновление (настройки и база сохраняются).
# Сменить токен/админа:  ... | sudo RECONFIGURE=1 bash
set -euo pipefail

REPO="${REPO:-https://github.com/k9032431-cmd/Fastly_Bot.git}"
BRANCH="${BRANCH:-main}"
DIR="${DIR:-/opt/fastly-bot}"
SERVICE="fastly-bot"
RUN_USER="fastlybot"
UNIT_DIR="${UNIT_DIR:-/etc/systemd/system}"

c()    { printf '\033[%sm%s\033[0m' "$1" "$2"; }
step() { echo; echo "$(c '1;36' '›') $(c 1 "$*")"; }
ok()   { echo "  $(c 32 '✓') $*"; }
die()  { echo "  $(c 31 '✕') $*" >&2; exit 1; }

ask() { # ask VAR "Вопрос" [regex]
  local var="$1" prompt="$2" re="${3:-.+}" val="${!1:-}"
  while ! [[ "$val" =~ $re ]]; do
    [ -r /dev/tty ] || die "Нет терминала — передайте $var=... в переменных окружения"
    read -r -p "  $prompt: " val < /dev/tty || true
  done
  printf -v "$var" '%s' "$val"
}

echo
echo "  $(c '1' 'Fastly CDN · Telegram bot')  $(c 2 'установка')"

[ "$(id -u)" -eq 0 ] || die "Нужен root: запустите через sudo"

# ---------------------------------------------------------------- пакеты
step "Системные пакеты"
if command -v apt-get >/dev/null; then
  export DEBIAN_FRONTEND=noninteractive
  apt-get update -qq >/dev/null
  apt-get install -y -qq python3 python3-venv python3-pip git curl ca-certificates >/dev/null
elif command -v dnf >/dev/null; then
  dnf install -y -q python3 python3-pip git curl ca-certificates >/dev/null
elif command -v yum >/dev/null; then
  yum install -y -q python3 python3-pip git curl ca-certificates >/dev/null
else
  die "Неизвестный дистрибутив: установите python3 (>=3.9), venv и git вручную"
fi
python3 -c 'import sys; sys.exit(sys.version_info < (3, 9))' || die "Нужен Python 3.9+"
ok "python $(python3 -c 'import platform; print(platform.python_version())'), git"

# ---------------------------------------------------------------- код
step "Код бота → $DIR"
if [ -d "$DIR/.git" ]; then
  git -c safe.directory="$DIR" -C "$DIR" fetch -q --depth 1 origin "$BRANCH"
  git -c safe.directory="$DIR" -C "$DIR" reset -q --hard FETCH_HEAD
  ok "обновлён до $(git -c safe.directory="$DIR" -C "$DIR" rev-parse --short HEAD)"
else
  git clone -q --depth 1 -b "$BRANCH" "$REPO" "$DIR"
  ok "загружен $(git -c safe.directory="$DIR" -C "$DIR" rev-parse --short HEAD)"
fi

# ---------------------------------------------------------------- venv
step "Зависимости Python"
[ -x "$DIR/.venv/bin/python" ] || python3 -m venv "$DIR/.venv"
"$DIR/.venv/bin/pip" install -q --upgrade pip >/dev/null
"$DIR/.venv/bin/pip" install -q -r "$DIR/requirements.txt"
ok "установлены"

# ---------------------------------------------------------------- .env
step "Настройки"
ENV_FILE="$DIR/.env"
if [ -f "$ENV_FILE" ] && [ -z "${RECONFIGURE:-}" ] && [ -z "${BOT_TOKEN:-}" ]; then
  ok "найдены, оставляю как есть  $(c 2 '(RECONFIGURE=1 — изменить)')"
else
  OLD_SECRET=""
  [ -f "$ENV_FILE" ] && OLD_SECRET="$(grep -E '^SECRET_KEY=' "$ENV_FILE" | cut -d= -f2- || true)"
  echo "  $(c 2 'Токен бота — у @BotFather, ваш Telegram ID — у @userinfobot')"
  ask BOT_TOKEN "Токен бота" '^[0-9]+:[A-Za-z0-9_-]{20,}$'
  ME="$(curl -fsS "https://api.telegram.org/bot${BOT_TOKEN}/getMe" || true)"
  echo "$ME" | grep -q '"ok":true' || die "Telegram не принял токен"
  ok "бот @$(echo "$ME" | sed -E 's/.*"username":"([^"]+)".*/\1/')"
  ask ADMIN_ID "Telegram ID администратора" '^[0-9]+(,[0-9]+)*$'
  SECRET_KEY="${OLD_SECRET:-$("$DIR/.venv/bin/python" -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())')}"
  umask 077
  cat > "$ENV_FILE" <<EOF
BOT_TOKEN=$BOT_TOKEN
ADMIN_ID=$ADMIN_ID
SECRET_KEY=$SECRET_KEY
DB_PATH=data/bot.db
EOF
  ok "сохранены в $ENV_FILE"
fi

# ---------------------------------------------------------------- пользователь и права
id -u "$RUN_USER" >/dev/null 2>&1 || useradd --system --home-dir "$DIR" --shell /usr/sbin/nologin "$RUN_USER"
mkdir -p "$DIR/data"
chown -R "$RUN_USER:$RUN_USER" "$DIR"
chmod 600 "$ENV_FILE"

# ---------------------------------------------------------------- systemd
step "Служба $SERVICE"
cat > "$UNIT_DIR/$SERVICE.service" <<EOF
[Unit]
Description=Fastly CDN Telegram bot
After=network-online.target
Wants=network-online.target

[Service]
User=$RUN_USER
WorkingDirectory=$DIR
ExecStart=$DIR/.venv/bin/python -m fastly_bot
Restart=always
RestartSec=5
NoNewPrivileges=true
ProtectSystem=full
PrivateTmp=true

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable -q "$SERVICE"
systemctl restart "$SERVICE"
sleep 3
if systemctl is-active -q "$SERVICE"; then
  ok "запущена"
else
  journalctl -u "$SERVICE" -n 20 --no-pager || true
  die "служба не запустилась — смотрите лог выше"
fi

echo
echo "  $(c '1;32' 'Готово.') Откройте бота в Telegram и нажмите /start"
echo
echo "  $(c 2 'Логи')        journalctl -u $SERVICE -f"
echo "  $(c 2 'Перезапуск')  systemctl restart $SERVICE"
echo "  $(c 2 'Обновить')    повторите команду установки"
echo
