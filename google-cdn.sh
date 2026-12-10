#!/usr/bin/env bash
# PasarGuard · Google CDN (Cloud Run) — настройка одной командой.
#
#   bash <(curl -fsSL https://raw.githubusercontent.com/k9032431-cmd/Fastly_Bot/main/google-cdn.sh)
#
# Что делает:
#   1. ставит gcloud CLI и просит войти в Google-аккаунт (ссылка + код);
#   2. выбирает/создаёт проект Google Cloud, включает Cloud Run;
#   3. в PasarGuard добавляет инбаунд VLESS+WS (без TLS) и подключает его к группам;
#   4. разворачивает в Cloud Run прокси (Caddy) → ваш сервер;
#   5. создаёт в панели хост: адрес/SNI www.googleapis.com, Host = *.run.app.
# В итоге в подписках появляются ссылки вида
#   vless://uuid@www.googleapis.com:443?type=ws&security=tls&sni=www.googleapis.com&host=xxx.run.app&path=/...
#
# Повторный запуск безопасен: ничего не дублируется, обновляется прокси и хост.
# Все вопросы можно заранее ответить переменными окружения (см. блок ниже).
set -euo pipefail

CONF=/etc/pg-google.env
[ -f "$CONF" ] && . "$CONF"

: "${PANEL_URL:=}"              # адрес API панели, по умолчанию берётся из /opt/pasarguard/.env
: "${PANEL_USER:=}"             # логин админа (sudo-админ)
: "${PANEL_PASS:=}"             # пароль админа (не сохраняется)
: "${GCP_PROJECT:=}"            # ID проекта Google Cloud
: "${GCP_REGION:=europe-west1}" # регион Cloud Run
: "${SERVICE:=pg-google}"       # имя сервиса Cloud Run
: "${UPSTREAM_IP:=}"            # IP сервера с нодой (Xray), по умолчанию IP этого сервера
: "${WS_PORT:=20880}"           # порт нового инбаунда
: "${INBOUND_TAG:=GOOGLE-WS}"   # тег нового инбаунда
: "${FRONT:=www.googleapis.com}" # адрес и SNI в ссылках
: "${REMARK:=Google CDN}"        # название хоста в панели
: "${IMAGE:=docker.io/library/caddy:2-alpine}"

GCLOUD_DIR=/opt/google-cloud-sdk

c()    { printf '\033[%sm%s\033[0m' "$1" "$2"; }
step() { echo; echo "$(c '1;36' '›') $(c 1 "$*")"; }
ok()   { echo "  $(c 32 '✓') $*"; }
warn() { echo "  $(c 33 '!') $*"; }
die()  { echo "  $(c 31 '✕') $*" >&2; exit 1; }

ask() { # ask VAR "Вопрос" [по умолчанию] [regex]
  local var="$1" prompt="$2" def="${3:-}" re="${4:-.+}" val="${!1:-}"
  while ! [[ "$val" =~ $re ]]; do
    [ -r /dev/tty ] || die "Нет терминала — передайте $var=... в переменных окружения"
    if [ -n "$def" ]; then read -r -p "  $prompt [$def]: " val < /dev/tty || true; val="${val:-$def}"
    else read -r -p "  $prompt: " val < /dev/tty || true; fi
  done
  printf -v "$var" '%s' "$val"
}
ask_secret() {
  local var="$1" prompt="$2" val="${!1:-}"
  while [ -z "$val" ]; do
    [ -r /dev/tty ] || die "Нет терминала — передайте $var=... в переменных окружения"
    read -r -s -p "  $prompt: " val < /dev/tty || true; echo
  done
  printf -v "$var" '%s' "$val"
}
yes_no() { # yes_no "Вопрос" (по умолчанию да)
  local a=""; [ -r /dev/tty ] || return 0
  read -r -p "  $1 [Y/n]: " a < /dev/tty || true
  [[ ! "$a" =~ ^[NnНн] ]]
}

# ---------------------------------------------------------------- Python-помощник для API панели
PY=""
write_helper() {
  PY="$(mktemp -d)/pg_api.py"
  cat > "$PY" <<'PYEOF'
import json, os, ssl, sys, urllib.parse, urllib.request, urllib.error

BASE = os.environ["PANEL_URL"].rstrip("/")
CTX = ssl.create_default_context(); CTX.check_hostname = False; CTX.verify_mode = ssl.CERT_NONE
TOKEN = os.environ.get("PANEL_TOKEN", "")

def call(method, path, body=None, form=None):
    headers = {"Accept": "application/json"}
    data = None
    if form is not None:
        data = urllib.parse.urlencode(form).encode(); headers["Content-Type"] = "application/x-www-form-urlencoded"
    elif body is not None:
        data = json.dumps(body).encode(); headers["Content-Type"] = "application/json"
    if TOKEN:
        headers["Authorization"] = "Bearer " + TOKEN
    req = urllib.request.Request(BASE + path, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, context=CTX, timeout=60) as r:
            raw = r.read()
            return json.loads(raw) if raw else None
    except urllib.error.HTTPError as e:
        sys.exit(f"API {method} {path}: HTTP {e.code} {e.read().decode(errors='replace')[:400]}")
    except urllib.error.URLError as e:
        sys.exit(f"Панель недоступна по {BASE}: {e.reason}")

def login():
    r = call("POST", "/api/admin/token", form={"username": os.environ["PANEL_USER"],
                                               "password": os.environ["PANEL_PASS"], "grant_type": "password"})
    print(r["access_token"])

def inbound():
    """Добавляет VLESS+WS инбаунд во все ядра Xray и в группы. Печатает path."""
    tag, port = os.environ["INBOUND_TAG"], int(os.environ["WS_PORT"])
    path = "/" + os.urandom(6).hex()
    cores = call("GET", "/api/cores?limit=100").get("cores", [])
    cores = [c for c in cores if (c.get("type") or "xray") == "xray"]
    if not cores:
        sys.exit("В панели нет ни одного ядра Xray")
    for core in cores:
        full = call("GET", f"/api/core/{core['id']}")
        cfg = full["config"]
        inbounds = cfg.setdefault("inbounds", [])
        found = next((i for i in inbounds if i.get("tag") == tag), None)
        if found:
            path = found.get("streamSettings", {}).get("wsSettings", {}).get("path") or path
            print(f"  ядро «{full['name']}»: инбаунд {tag} уже есть", file=sys.stderr)
            continue
        busy = next((i for i in inbounds if i.get("port") == port), None)
        if busy:
            sys.exit(f"Порт {port} уже занят инбаундом {busy.get('tag')} — задайте другой WS_PORT")
        inbounds.append({
            "tag": tag, "listen": "0.0.0.0", "port": port, "protocol": "vless",
            "settings": {"clients": [], "decryption": "none"},
            "streamSettings": {"network": "ws", "security": "none", "wsSettings": {"path": path}},
            "sniffing": {"enabled": True, "destOverride": ["http", "tls", "quic"]},
        })
        body = {"name": full["name"], "config": cfg, "type": full.get("type"),
                "exclude_inbound_tags": full.get("exclude_inbound_tags") or [],
                "fallbacks_inbound_tags": full.get("fallbacks_inbound_tags") or []}
        call("PUT", f"/api/core/{core['id']}?restart_nodes=true", body)
        print(f"  ядро «{full['name']}»: добавлен инбаунд {tag}, ноды перезапущены", file=sys.stderr)
    print(path)

def groups():
    tag = os.environ["INBOUND_TAG"]
    for g in call("GET", "/api/groups?limit=1000").get("groups", []):
        tags = g.get("inbound_tags") or []
        if tag in tags:
            continue
        call("PUT", f"/api/group/{g['id']}", {"name": g["name"], "inbound_tags": tags + [tag],
                                             "is_disabled": g.get("is_disabled", False)})
        print(f"  группа «{g['name']}»: добавлен {tag}", file=sys.stderr)

def node_ip():
    nodes = call("GET", "/api/nodes?limit=100").get("nodes", [])
    for n in nodes:
        print(f"{n.get('name')}\t{n.get('address')}")

def host():
    tag, remark = os.environ["INBOUND_TAG"], os.environ["REMARK"]
    front, run_host, path = os.environ["FRONT"], os.environ["RUN_HOST"], os.environ["WS_PATH"]
    body = {
        "remark": remark, "address": [front], "inbound_tag": tag, "port": 443,
        "sni": [front], "host": [run_host], "path": path, "security": "tls",
        "alpn": ["http/1.1"], "fingerprint": "chrome", "priority": 0, "is_disabled": False,
    }
    existing = next((h for h in call("GET", "/api/hosts?limit=1000")
                     if h.get("remark") == remark and h.get("inbound_tag") == tag), None)
    if existing:
        body["priority"] = existing.get("priority", 0)
        call("PUT", f"/api/host/{existing['id']}", body)
        print("обновлён")
    else:
        call("POST", "/api/host/", body)
        print("создан")

{"login": login, "inbound": inbound, "groups": groups, "nodes": node_ip, "host": host}[sys.argv[1]]()
PYEOF
}
api() { PANEL_URL="$PANEL_URL" PANEL_USER="$PANEL_USER" PANEL_PASS="$PANEL_PASS" PANEL_TOKEN="${PANEL_TOKEN:-}" \
        INBOUND_TAG="$INBOUND_TAG" WS_PORT="$WS_PORT" REMARK="$REMARK" FRONT="$FRONT" \
        RUN_HOST="${RUN_HOST:-}" WS_PATH="${WS_PATH:-}" python3 "$PY" "$@"; }

main() {
  echo
  echo "  $(c 1 'PasarGuard · Google CDN')  $(c 2 'Cloud Run → ваш сервер')"
  [ "$(id -u)" -eq 0 ] || die "Нужен root: запустите через sudo"

  # -------------------------------------------------------------- пакеты
  step "Системные пакеты"
  if ! command -v python3 >/dev/null || ! command -v curl >/dev/null; then
    if command -v apt-get >/dev/null; then
      DEBIAN_FRONTEND=noninteractive apt-get update -qq >/dev/null
      DEBIAN_FRONTEND=noninteractive apt-get install -y -qq python3 curl tar ca-certificates >/dev/null
    elif command -v dnf >/dev/null; then dnf install -y -q python3 curl tar ca-certificates >/dev/null
    else die "Установите python3 и curl вручную"; fi
  fi
  ok "python3, curl"
  write_helper

  # -------------------------------------------------------------- gcloud
  step "Google Cloud CLI"
  export PATH="$GCLOUD_DIR/bin:$PATH"
  if ! command -v gcloud >/dev/null; then
    case "$(uname -m)" in x86_64) arch=x86_64 ;; aarch64|arm64) arch=arm ;; *) die "Архитектура $(uname -m) не поддерживается" ;; esac
    curl -fsSL "https://dl.google.com/dl/cloudsdk/channels/rapid/downloads/google-cloud-cli-linux-${arch}.tar.gz" \
      | tar -xz -C /opt
    "$GCLOUD_DIR/install.sh" --quiet --usage-reporting=false --path-update=false >/dev/null 2>&1 || true
    ln -sf "$GCLOUD_DIR/bin/gcloud" /usr/local/bin/gcloud
  fi
  ok "$(gcloud --version 2>/dev/null | head -1)"

  ACCOUNT="$(gcloud auth list --filter=status:ACTIVE --format='value(account)' 2>/dev/null | head -1)"
  if [ -z "$ACCOUNT" ]; then
    echo "  $(c 2 'Откройте ссылку ниже на телефоне/ПК, войдите в Google и вставьте код сюда.')"
    gcloud auth login --no-launch-browser --brief < /dev/tty
    ACCOUNT="$(gcloud auth list --filter=status:ACTIVE --format='value(account)' | head -1)"
  fi
  [ -n "$ACCOUNT" ] || die "Вход в Google не выполнен"
  ok "аккаунт $ACCOUNT"

  # -------------------------------------------------------------- проект
  step "Проект Google Cloud"
  if [ -z "$GCP_PROJECT" ]; then
    mapfile -t projects < <(gcloud projects list --format='value(projectId)' 2>/dev/null)
    if [ "${#projects[@]}" -gt 0 ]; then
      echo "  Ваши проекты:"; for i in "${!projects[@]}"; do echo "    $((i+1))) ${projects[$i]}"; done
      echo "    0) создать новый"
      ask pick "Номер" "1" '^[0-9]+$'
      [ "$pick" -gt 0 ] && [ "$pick" -le "${#projects[@]}" ] && GCP_PROJECT="${projects[$((pick-1))]}"
    fi
    if [ -z "$GCP_PROJECT" ]; then
      GCP_PROJECT="pg-google-$(tr -dc a-z0-9 </dev/urandom | head -c 6)"
      gcloud projects create "$GCP_PROJECT" --name="PasarGuard Google CDN" --quiet >/dev/null
      ok "создан $GCP_PROJECT"
    fi
  fi
  gcloud config set project "$GCP_PROJECT" --quiet >/dev/null 2>&1
  ok "проект $GCP_PROJECT"

  billing="$(gcloud billing projects describe "$GCP_PROJECT" --format='value(billingEnabled)' 2>/dev/null || true)"
  if [ "$billing" != "True" ]; then
    mapfile -t bills < <(gcloud billing accounts list --filter=open=true --format='value(name)' 2>/dev/null)
    [ "${#bills[@]}" -gt 0 ] || die "Нет платёжного аккаунта. Создайте его: https://console.cloud.google.com/billing (нужна карта, есть бесплатный лимит) и запустите скрипт снова"
    BILL="${bills[0]#billingAccounts/}"
    gcloud billing projects link "$GCP_PROJECT" --billing-account="$BILL" --quiet >/dev/null
    ok "привязан платёжный аккаунт $BILL"
  else
    ok "оплата подключена"
  fi

  gcloud services enable run.googleapis.com --quiet >/dev/null
  ok "Cloud Run включён"

  # -------------------------------------------------------------- панель
  step "Панель PasarGuard"
  if [ -z "$PANEL_URL" ]; then
    port=8000 scheme=http
    if [ -f /opt/pasarguard/.env ]; then
      p="$(grep -E '^\s*UVICORN_PORT\s*=' /opt/pasarguard/.env | tail -1 | cut -d= -f2 | tr -d ' "'\''')"
      [ -n "$p" ] && port="$p"
      grep -qE '^\s*UVICORN_SSL_CERTFILE\s*=\s*\S' /opt/pasarguard/.env && scheme=https
    fi
    ask PANEL_URL "Адрес панели" "$scheme://127.0.0.1:$port"
  fi
  ask PANEL_USER "Логин админа"
  ask_secret PANEL_PASS "Пароль админа"
  PANEL_TOKEN="$(api login)" || die "Не удалось войти в панель"
  ok "вход выполнен"

  WS_PATH="$(api inbound)" || die "Не удалось добавить инбаунд"
  ok "инбаунд $INBOUND_TAG: порт $WS_PORT, path $WS_PATH"
  if yes_no "Добавить $INBOUND_TAG во все группы пользователей?"; then
    api groups || die "Не удалось обновить группы"
    ok "группы обновлены"
  fi

  if [ -z "$UPSTREAM_IP" ]; then
    echo "  $(c 2 'Ноды в панели:')"; api nodes | sed 's/^/    /' || true
    def_ip="$(curl -fsS4 --max-time 5 https://api.ipify.org 2>/dev/null || hostname -I | awk '{print $1}')"
    ask UPSTREAM_IP "IP сервера, где работает нода (Xray)" "$def_ip"
  fi

  if command -v ufw >/dev/null && ufw status 2>/dev/null | grep -q 'Status: active'; then
    ufw allow "$WS_PORT"/tcp >/dev/null && ok "ufw: открыт порт $WS_PORT (на этом сервере)"
  fi
  if ! curl -s -o /dev/null --max-time 5 "http://$UPSTREAM_IP:$WS_PORT$WS_PATH"; then
    warn "порт $UPSTREAM_IP:$WS_PORT пока не отвечает — нода могла ещё не перезапуститься, или порт закрыт фаерволом"
  fi

  # -------------------------------------------------------------- Cloud Run
  step "Cloud Run: $SERVICE ($GCP_REGION) → http://$UPSTREAM_IP:$WS_PORT"
  gcloud run deploy "$SERVICE" --quiet \
    --region="$GCP_REGION" --image="$IMAGE" --port=8080 \
    --command=caddy --args="reverse-proxy,--from,:8080,--to,http://$UPSTREAM_IP:$WS_PORT" \
    --allow-unauthenticated --timeout=3600 --concurrency=1000 \
    --cpu=1 --memory=256Mi --min-instances=0 --max-instances=5 >/dev/null
  RUN_URL="$(gcloud run services describe "$SERVICE" --region="$GCP_REGION" --format='value(status.url)')"
  RUN_HOST="${RUN_URL#https://}"
  ok "$RUN_URL"

  # -------------------------------------------------------------- проверка
  step "Проверка"
  direct="$(curl -s -o /dev/null -w '%{http_code}' --max-time 15 "$RUN_URL$WS_PATH" || true)"
  front="$(curl -s -o /dev/null -w '%{http_code}' --max-time 15 -H "Host: $RUN_HOST" "https://$FRONT$WS_PATH" || true)"
  # Xray на WS-пути без Upgrade отвечает 400 — значит запрос дошёл до сервера
  [ "$direct" = 400 ] && ok "Cloud Run → Xray работает" || warn "Cloud Run → Xray: код $direct (ожидался 400). Проверьте порт $WS_PORT на $UPSTREAM_IP"
  [ "$front" = 400 ]  && ok "через $FRONT работает" || warn "через $FRONT: код $front (ожидался 400) — фронтинг может не работать с этого сервера, проверьте с клиента"

  # -------------------------------------------------------------- хост
  step "Хост в панели"
  r="$(api host)" || die "Не удалось создать хост"
  ok "хост «$REMARK» $r: $FRONT:443, sni=$FRONT, host=$RUN_HOST, path=$WS_PATH"

  umask 077
  cat > "$CONF" <<EOF
PANEL_URL='$PANEL_URL'
PANEL_USER='$PANEL_USER'
GCP_PROJECT='$GCP_PROJECT'
GCP_REGION='$GCP_REGION'
SERVICE='$SERVICE'
UPSTREAM_IP='$UPSTREAM_IP'
WS_PORT='$WS_PORT'
INBOUND_TAG='$INBOUND_TAG'
FRONT='$FRONT'
REMARK='$REMARK'
EOF

  echo
  echo "  $(c '1;32' 'Готово.') Обновите подписку в клиенте — появится конфиг «$REMARK»."
  echo "  $(c 2 "Настройки сохранены в $CONF (без пароля). Повторный запуск обновит прокси и хост.")"
  echo "  $(c 2 "Удалить прокси: gcloud run services delete $SERVICE --region $GCP_REGION")"
}

main "$@"; exit $?
