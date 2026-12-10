#!/usr/bin/env bash
# PasarGuard → подписки на Google Drive. Ссылки вида
#   https://www.googleapis.com/drive/v3/files/<ID>?key=<API_KEY>&alt=media
#
#   bash <(curl -fsSL https://raw.githubusercontent.com/k9032431-cmd/Fastly_Bot/main/google-sub.sh)
#
# Что делает:
#   1. ставит gcloud CLI и просит войти в Google-аккаунт (ссылка + код);
#   2. создаёт проект Google Cloud (без оплаты), включает Drive API, делает API-ключ;
#   3. ставит службу /opt/pg-gdrive: каждые N минут берёт подписку каждого пользователя
#      из панели и кладёт её в файл на вашем Google Drive (доступ «всем по ссылке»);
#   4. ссылку пишет в «Заметку» пользователя в панели (только ссылка)
#      и в /opt/pg-gdrive/links.txt.
#
# Повторный запуск = обновление (настройки сохраняются). Команды после установки:
#   pg-gdrive sync          — синхронизировать сейчас
#   pg-gdrive link USER     — показать ссылку пользователя
#   pg-gdrive links         — все ссылки
set -Eeuo pipefail
trap 'printf "  \033[31m✕\033[0m Ошибка (строка %s): %s\n" "$LINENO" "$BASH_COMMAND" >&2' ERR

DIR=/opt/pg-gdrive
CFG="$DIR/config.json"
GCLOUD_DIR=/opt/google-cloud-sdk
: "${SYNC_MIN:=5}"   # период синхронизации, минут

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
cfg_get() { [ -f "$CFG" ] && python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get(sys.argv[2],""))' "$CFG" "$1" 2>/dev/null || true; }

write_sync() {
mkdir -p "$DIR"; chmod 700 "$DIR"
cat > "$DIR/sync.py" <<'PYEOF'
#!/usr/bin/env python3
"""PasarGuard → Google Drive: зеркалирует подписки пользователей в файлы на Drive."""
import base64, binascii, fcntl, hashlib, json, os, re, ssl, subprocess, sys, time
import threading, urllib.error, urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor

DIR = os.path.dirname(os.path.realpath(__file__))
CFG_PATH, STATE_PATH, LINKS_PATH = (os.path.join(DIR, n) for n in ("config.json", "state.json", "links.txt"))
DRIVE, UPLOAD = "https://www.googleapis.com/drive/v3", "https://www.googleapis.com/upload/drive/v3"
NOTE_MARK = "GDrive: "
INSECURE = ssl.create_default_context(); INSECURE.check_hostname = False; INSECURE.verify_mode = ssl.CERT_NONE

cfg = json.load(open(CFG_PATH))

def load_state():
    try:
        return json.load(open(STATE_PATH))
    except (OSError, ValueError):
        return {"folder": None, "users": {}}

_state_lock = threading.RLock()
def save_state(st):
    with _state_lock:
        tmp = STATE_PATH + ".tmp"
        with open(tmp, "w") as f:
            json.dump(st, f)
        os.replace(tmp, STATE_PATH)

def http(method, url, data=None, headers=None, ctx=None, timeout=60):
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    with urllib.request.urlopen(req, context=ctx, timeout=timeout) as r:
        return r.status, dict(r.headers), r.read()

# ---------------------------------------------------------------- Google
_tok = {"v": None, "t": 0}
_tok_lock = threading.Lock()
def g_token():
    with _tok_lock:
        return _g_token()

def _g_token():
    if _tok["v"] and time.time() - _tok["t"] < 1800:
        return _tok["v"]
    if cfg.get("refresh_token"):
        body = urllib.parse.urlencode({"client_id": cfg["client_id"], "client_secret": cfg["client_secret"],
                                       "refresh_token": cfg["refresh_token"], "grant_type": "refresh_token"}).encode()
        _, _, raw = http("POST", "https://oauth2.googleapis.com/token", body,
                         {"Content-Type": "application/x-www-form-urlencoded"})
        _tok["v"] = json.loads(raw)["access_token"]
    else:
        _tok["v"] = subprocess.check_output(["gcloud", "auth", "print-access-token"], text=True).strip()
    _tok["t"] = time.time()
    return _tok["v"]

def g(method, url, body=None, raw=None, ctype=None):
    h = {"Authorization": "Bearer " + g_token()}
    if cfg.get("project") and not cfg.get("refresh_token"):
        h["x-goog-user-project"] = cfg["project"]
    data = None
    if body is not None:
        data = json.dumps(body).encode(); h["Content-Type"] = "application/json"
    elif raw is not None:
        data = raw; h["Content-Type"] = ctype
    for attempt in range(6):
        try:
            _, _, out = http(method, url, data, h)
            return json.loads(out) if out else None
        except urllib.error.HTTPError as e:
            msg = e.read().decode(errors="replace")[:300]
            limited = e.code in (429, 500, 502, 503, 504) or (e.code == 403 and "ateLimit" in msg)
            if limited and attempt < 5:
                time.sleep(2 ** attempt + os.urandom(1)[0] / 255)  # Google просит притормозить
                continue
            raise RuntimeError(f"Drive {method} {url.split('?')[0]}: {e.code} {msg}")
        except (urllib.error.URLError, TimeoutError) as e:
            if attempt < 5:
                time.sleep(2 ** attempt); continue
            raise RuntimeError(f"Drive {method}: {e}")

def multipart(meta, content):
    b = "pgb" + os.urandom(8).hex()
    data = (f"--{b}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n{json.dumps(meta)}\r\n"
            f"--{b}\r\nContent-Type: text/plain\r\n\r\n").encode() + content + f"\r\n--{b}--".encode()
    return data, f"multipart/related; boundary={b}"

def drive_folder(st):
    if st.get("folder"):
        return st["folder"]
    f = g("POST", f"{DRIVE}/files?fields=id", {"name": cfg.get("folder_name", "PasarGuard subs"),
                                               "mimeType": "application/vnd.google-apps.folder"})
    st["folder"] = f["id"]; save_state(st)
    return f["id"]

def drive_create(name, content, folder):
    data, ct = multipart({"name": name, "parents": [folder], "mimeType": "text/plain"}, content)
    fid = g("POST", f"{UPLOAD}/files?uploadType=multipart&fields=id", raw=data, ctype=ct)["id"]
    g("POST", f"{DRIVE}/files/{fid}/permissions", {"role": "reader", "type": "anyone"})
    return fid

def drive_update(fid, content):
    g("PATCH", f"{UPLOAD}/files/{fid}?uploadType=media&fields=id", raw=content, ctype="text/plain")

def drive_delete(fid):
    try:
        g("DELETE", f"{DRIVE}/files/{fid}")
    except RuntimeError as e:
        if " 404 " not in str(e):
            raise

def link(fid):
    return f"https://www.googleapis.com/drive/v3/files/{fid}?key={cfg['api_key']}&alt=media"

# ---------------------------------------------------------------- PasarGuard
_ptok = {"v": None}
_ptok_lock = threading.RLock()
def p(method, path, body=None, form=None):
    for attempt in (0, 1):
        with _ptok_lock:
            if not _ptok["v"] and form is None:
                _ptok["v"] = p("POST", "/api/admin/token", form={"username": cfg["panel_user"],
                                                                "password": cfg["panel_pass"]})["access_token"]
        h = {"Accept": "application/json"}
        data = None
        if form is not None:
            data = urllib.parse.urlencode(form).encode(); h["Content-Type"] = "application/x-www-form-urlencoded"
        elif body is not None:
            data = json.dumps(body).encode(); h["Content-Type"] = "application/json"
        if _ptok["v"] and form is None:
            h["Authorization"] = "Bearer " + _ptok["v"]
        try:
            _, _, out = http(method, cfg["panel_url"].rstrip("/") + path, data, h, INSECURE)
            return json.loads(out) if out else None
        except urllib.error.HTTPError as e:
            if e.code == 401 and form is None and attempt == 0:
                _ptok["v"] = None; continue
            raise RuntimeError(f"Панель {method} {path}: {e.code} {e.read().decode(errors='replace')[:300]}")

def panel_users():
    users, off = [], 0
    while True:
        r = p("GET", f"/api/users?offset={off}&limit=200")
        users += r["users"]; off += 200
        if off >= r["total"] or not r["users"]:
            return users

def p_raw(path):
    """GET в API панели с админским токеном, возвращает (код, заголовки, текст)."""
    for attempt in (0, 1):
        with _ptok_lock:
            if not _ptok["v"]:
                p("GET", "/api/admin")  # войдёт и сохранит токен
            tok = _ptok["v"]
        try:
            code, hdr, raw = http("GET", cfg["panel_url"].rstrip("/") + path, None,
                                  {"Authorization": "Bearer " + tok, "Accept": "*/*"}, INSECURE, timeout=30)
            return code, hdr, raw.decode("utf-8", "replace").strip()
        except urllib.error.HTTPError as e:
            if e.code == 401 and attempt == 0:
                with _ptok_lock:
                    if _ptok["v"] == tok:
                        _ptok["v"] = None
                continue
            return e.code, {}, e.read().decode("utf-8", "replace")[:200]
        except Exception as e:
            return "ERR", {}, str(e)

def is_html(text):
    return text.lstrip().lower().startswith(("<!doctype", "<html"))

def fetch_sub(user, debug=False):
    fmt = cfg.get("sub_format", "links")
    # 1) админский API: конфиги пользователя без ссылки подписки и без HTML-страницы
    path = f"/api/user/{user['id']}/subscription/{fmt}"
    code, hdr, text = p_raw(path)
    if debug:
        print(f"{path}\n  → {code}, {'HTML' if is_html(text) else repr(text[:150])}")
    if code == 200 and text and not is_html(text):
        return hdr, text
    last = f"{path} → {code}"
    # 2) запасной путь: ссылка подписки, как у клиентов
    sub_url = (user.get("subscription_url") or "").rstrip("/")
    if not sub_url:
        try:
            sub_url = (p("GET", f"/api/user/{urllib.parse.quote(user['username'])}").get("subscription_url") or "").rstrip("/")
        except RuntimeError:
            pass
    if debug:
        print("subscription_url:", sub_url or "(пусто)")
    urls = []
    if sub_url.startswith("http"):
        urls += [sub_url + "/" + fmt, sub_url]
    if sub_url:
        local = cfg["panel_url"].rstrip("/") + urllib.parse.urlparse(sub_url).path
        urls += [local + "/" + fmt, local]
    headers = {"User-Agent": cfg.get("user_agent", "v2rayNG/1.9.0"), "Accept": "*/*"}
    for url in urls:
        try:
            code, hdr, raw = http("GET", url, None, headers, INSECURE, timeout=30)
            text = raw.decode("utf-8", "replace").strip()
        except Exception as e:
            code, hdr, text = getattr(e, "code", "ERR"), {}, str(e)
        if debug:
            print(f"{url}\n  → {code}, {'HTML' if is_html(text) else repr(text[:150])}")
        if code == 200 and text and not is_html(text):
            return hdr, text
        last = f"{url} → {'HTML-страница' if is_html(text) else code}"
    raise RuntimeError(f"не удалось получить конфиги ({last}) — файл не обновлён")

def sub_content(user):
    """Подписка пользователя как текст: ссылки + заголовки в виде #комментариев (Happ, v2RayTun, Hiddify)."""
    hdr, text = fetch_sub(user)
    if not re.search(r"^[a-z0-9]+://", text, re.M):  # похоже на base64 — раскодируем
        try:
            text = base64.b64decode(text + "=" * (-len(text) % 4)).decode("utf-8").strip()
        except (binascii.Error, UnicodeDecodeError):
            pass
    hdr = {k.lower(): v for k, v in hdr.items()}
    head = [f"#{k}: {hdr[k]}" for k in ("profile-title", "profile-update-interval", "subscription-userinfo",
                                        "support-url", "announce", "profile-web-page-url") if hdr.get(k)]
    links = [l for l in text.splitlines() if l and not l.startswith("#")]
    if not any("://" in l for l in links):
        raise RuntimeError("в подписке нет конфигов — файл не обновлён")
    # хэш только по конфигам: трафик в заголовке меняется постоянно, его обновляем раз в refresh_min
    key = hashlib.sha256("\n".join(links).encode()).hexdigest()
    return ("\n".join(head + links) + "\n").encode(), key

def _ours(line):
    return line.startswith(NOTE_MARK) or line.startswith("https://www.googleapis.com/drive/v3/files/")

def set_note(user, url):
    note = (user.get("note") or "").strip()
    other = [l for l in note.splitlines() if l.strip() and not _ours(l)]
    new = "\n".join(other + [url]) if other else url
    if len(new) > 500:
        new = url
    if new != note:
        p("PUT", f"/api/user/{urllib.parse.quote(user['username'])}", {"note": new})

# ---------------------------------------------------------------- команды
def sync():
    st = load_state()
    folder = drive_folder(st)
    users = panel_users()
    refresh = cfg.get("refresh_min", 30) * 60
    stats = {"created": 0, "updated": 0, "errors": 0, "done": 0}
    lock = _state_lock
    t0 = time.time()

    def one(u):
        uid = str(u["id"])
        rec = st["users"].get(uid)
        try:
            content, h = sub_content(u)
            kind = None
            if not rec:
                rec = {"file": drive_create(f"{u['username']}.txt", content, folder), "hash": h, "at": time.time()}
                kind = "created"
            elif rec.get("hash") != h or time.time() - rec.get("at", 0) > refresh:
                try:
                    drive_update(rec["file"], content)
                except RuntimeError as e:
                    if " 404 " not in str(e):
                        raise
                    rec["file"] = drive_create(f"{u['username']}.txt", content, folder)
                rec["hash"], rec["at"] = h, time.time()
                kind = "updated"
            rec["username"] = u["username"]
            with lock:
                st["users"][uid] = rec
                if kind:
                    stats[kind] += 1
                    save_state(st)
            if cfg.get("write_note", True):
                set_note(u, link(rec["file"]))
        except Exception as e:  # один пользователь не должен ломать остальных
            with lock:
                stats["errors"] += 1
            print(f"  {u.get('username')}: {e}", file=sys.stderr, flush=True)
        with lock:
            stats["done"] += 1
            if stats["done"] % 50 == 0 and sys.stdout.isatty():
                print(f"  {stats['done']}/{len(users)} · {int(time.time() - t0)} с", flush=True)

    with ThreadPoolExecutor(max_workers=cfg.get("workers", 6)) as ex:
        list(ex.map(one, users))

    seen = {str(u["id"]) for u in users}
    for uid in [k for k in st["users"] if k not in seen]:
        try:
            drive_delete(st["users"][uid]["file"])
            del st["users"][uid]
        except Exception as e:
            print(f"удаление {uid}: {e}", file=sys.stderr)
    save_state(st)
    with open(LINKS_PATH, "w") as f:
        for r in sorted(st["users"].values(), key=lambda r: r.get("username", "")):
            f.write(f"{r.get('username')}\t{link(r['file'])}\n")
    print(f"пользователей {len(users)}: новых {stats['created']}, обновлено {stats['updated']}, "
          f"ошибок {stats['errors']}, {int(time.time() - t0)} с")
    return stats["errors"]

def find_link(name):
    for r in load_state()["users"].values():
        if r.get("username") == name:
            return link(r["file"])
    sys.exit(f"{name}: нет в синхронизации (запустите: pg-gdrive sync)")

def oauth():
    """Вход через свой OAuth-клиент (если gcloud не получил доступ к Drive)."""
    q = urllib.parse.urlencode({"client_id": cfg["client_id"], "redirect_uri": "http://localhost",
                                "response_type": "code", "access_type": "offline", "prompt": "consent",
                                "scope": "https://www.googleapis.com/auth/drive.file"})
    print("\n  Откройте ссылку, войдите и разрешите доступ:\n\n  https://accounts.google.com/o/oauth2/v2/auth?" + q)
    print("\n  Браузер откроет пустую страницу localhost — скопируйте её адрес целиком.")
    url = open("/dev/tty").readline().strip() if not sys.stdin.isatty() else input("  Адрес: ").strip()
    code = urllib.parse.parse_qs(urllib.parse.urlparse(url).query).get("code", [url])[0]
    body = urllib.parse.urlencode({"client_id": cfg["client_id"], "client_secret": cfg["client_secret"],
                                   "code": code, "redirect_uri": "http://localhost",
                                   "grant_type": "authorization_code"}).encode()
    _, _, raw = http("POST", "https://oauth2.googleapis.com/token", body,
                     {"Content-Type": "application/x-www-form-urlencoded"})
    tok = json.loads(raw)
    if "refresh_token" not in tok:
        sys.exit("Google не вернул refresh_token")
    cfg["refresh_token"] = tok["refresh_token"]
    json.dump(cfg, open(CFG_PATH, "w"), indent=1)
    print("  ✓ доступ к Drive получен")

def check():
    """Проверка доступа к Drive: создаёт и удаляет тестовый файл."""
    data, ct = multipart({"name": "pg-gdrive-test.txt", "mimeType": "text/plain"}, b"ok")
    fid = g("POST", f"{UPLOAD}/files?uploadType=multipart&fields=id", raw=data, ctype=ct)["id"]
    drive_delete(fid)
    print("ok")

if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "sync"
    if cmd == "sync":
        lock = open(os.path.join(DIR, ".lock"), "w")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("  жду: уже идёт другая синхронизация (systemctl status pg-gdrive)", flush=True)
            fcntl.flock(lock, fcntl.LOCK_EX)
        sys.exit(1 if sync() else 0)
    elif cmd == "link" and len(sys.argv) > 2:
        print(find_link(sys.argv[2]))
    elif cmd == "links":
        print(open(LINKS_PATH).read() if os.path.exists(LINKS_PATH) else "пусто — запустите pg-gdrive sync", end="")
    elif cmd == "oauth":
        oauth()
    elif cmd == "debug" and len(sys.argv) > 2:
        u = [x for x in panel_users() if x["username"] == sys.argv[2]]
        if not u:
            sys.exit("нет такого пользователя")
        try:
            fetch_sub(u[0], debug=True)
        except RuntimeError as e:
            print(e)
    elif cmd == "check":
        check()
    else:
        print("pg-gdrive sync | link USER | links | debug USER | check | oauth")
PYEOF
chmod 700 "$DIR/sync.py"
}

save_cfg() { # пишет config.json из переменных окружения (сохраняя прочие ключи)
  umask 077
  python3 - "$CFG" <<'EOF'
import json, os, sys
path = sys.argv[1]
try: cfg = json.load(open(path))
except Exception: cfg = {}
for k in ("panel_url", "panel_user", "panel_pass", "project", "api_key", "client_id", "client_secret"):
    v = os.environ.get("C_" + k.upper())
    if v: cfg[k] = v
if os.environ.get("C_DROP_OAUTH"): cfg.pop("refresh_token", None)
cfg.setdefault("user_agent", "v2rayNG/1.9.0"); cfg.setdefault("write_note", True)
cfg.setdefault("workers", 6); cfg.setdefault("refresh_min", 30)
json.dump(cfg, open(path, "w"), indent=1)
EOF
}

main() {
  echo
  echo "  $(c 1 'PasarGuard → Google Drive')  $(c 2 'подписки по ссылке googleapis.com')"
  [ "$(id -u)" -eq 0 ] || die "Нужен root: запустите через sudo"

  step "Системные пакеты"
  if ! command -v python3 >/dev/null || ! command -v curl >/dev/null; then
    if command -v apt-get >/dev/null; then
      DEBIAN_FRONTEND=noninteractive apt-get update -qq >/dev/null
      DEBIAN_FRONTEND=noninteractive apt-get install -y -qq python3 curl tar ca-certificates >/dev/null
    elif command -v dnf >/dev/null; then dnf install -y -q python3 curl tar ca-certificates >/dev/null
    else die "Установите python3 и curl вручную"; fi
  fi
  ok "python3, curl"
  write_sync
  ln -sf "$DIR/sync.py" /usr/local/bin/pg-gdrive

  # -------------------------------------------------------------- gcloud
  step "Google-аккаунт"
  export PATH="$GCLOUD_DIR/bin:$PATH"
  if ! command -v gcloud >/dev/null; then
    case "$(uname -m)" in x86_64) arch=x86_64 ;; aarch64|arm64) arch=arm ;; *) die "Архитектура $(uname -m) не поддерживается" ;; esac
    curl -fsSL "https://dl.google.com/dl/cloudsdk/channels/rapid/downloads/google-cloud-cli-linux-${arch}.tar.gz" | tar -xz -C /opt
    "$GCLOUD_DIR/install.sh" --quiet --usage-reporting=false --path-update=false >/dev/null 2>&1 || true
    ln -sf "$GCLOUD_DIR/bin/gcloud" /usr/local/bin/gcloud
  fi
  ACCOUNT="$(gcloud auth list --filter=status:ACTIVE --format='value(account)' 2>/dev/null | head -1 || true)"
  if [ -z "$ACCOUNT" ] || [ -n "${RELOGIN:-}" ]; then
    echo "  $(c 2 'Откройте ссылку на телефоне/ПК, войдите в Google, разрешите доступ (в т.ч. к Google Диску)')"
    echo "  $(c 2 'и вставьте код сюда. Если Google пишет «приложение заблокировано» — просто нажмите Enter.')"
    if ! gcloud auth login --no-launch-browser --brief --enable-gdrive-access < /dev/tty; then
      warn "вход с доступом к Drive не удался — войдём без него, Drive подключим отдельно"
      gcloud auth login --no-launch-browser --brief < /dev/tty || die "Вход в Google не выполнен"
    fi
    ACCOUNT="$(gcloud auth list --filter=status:ACTIVE --format='value(account)' 2>/dev/null | head -1 || true)"
  fi
  [ -n "$ACCOUNT" ] || die "Вход в Google не выполнен"
  ok "аккаунт $ACCOUNT"

  # -------------------------------------------------------------- проект и ключ
  step "Проект и API-ключ"
  GCP_PROJECT="${GCP_PROJECT:-$(cfg_get project)}"
  if [ -z "$GCP_PROJECT" ]; then
    GCP_PROJECT="pg-sub-$(printf '%04x%04x' $RANDOM $RANDOM)"
    if ! out="$(gcloud projects create "$GCP_PROJECT" --name="PasarGuard subs" --quiet 2>&1)"; then
      if grep -q "Terms of Service" <<<"$out"; then
        die "Google просит принять условия Cloud: откройте https://console.cloud.google.com под $ACCOUNT, примите условия и запустите скрипт снова"
      fi
      die "Не удалось создать проект: $(tail -3 <<<"$out")"
    fi
    ok "создан проект $GCP_PROJECT"
  fi
  gcloud config set project "$GCP_PROJECT" --quiet >/dev/null 2>&1
  gcloud services enable drive.googleapis.com apikeys.googleapis.com --project "$GCP_PROJECT" --quiet >/dev/null
  ok "проект $GCP_PROJECT, Drive API включён"

  API_KEY="${API_KEY:-$(cfg_get api_key)}"
  if [ -z "$API_KEY" ]; then
    kname="$(gcloud services api-keys create --project "$GCP_PROJECT" --display-name=pg-sub \
              --api-target=service=drive.googleapis.com --format='value(response.name)' 2>/dev/null | tail -1 || true)"
    [ -n "$kname" ] || kname="$(gcloud services api-keys list --project "$GCP_PROJECT" --filter='displayName=pg-sub' --format='value(name)' 2>/dev/null | head -1 || true)"
    [ -n "$kname" ] || die "Не удалось создать API-ключ"
    API_KEY="$(gcloud services api-keys get-key-string "$kname" --format='value(keyString)')"
  fi
  [[ "$API_KEY" =~ ^AIza ]] || die "Странный API-ключ: $API_KEY"
  ok "ключ ${API_KEY:0:10}…"

  # -------------------------------------------------------------- панель
  step "Панель PasarGuard"
  PANEL_URL="${PANEL_URL:-$(cfg_get panel_url)}"
  PANEL_USER="${PANEL_USER:-$(cfg_get panel_user)}"
  PANEL_PASS="${PANEL_PASS:-$(cfg_get panel_pass)}"
  if [ -z "$PANEL_URL" ]; then
    port=8000 scheme=http
    if [ -f /opt/pasarguard/.env ]; then
      p="$(grep -E '^\s*UVICORN_PORT\s*=' /opt/pasarguard/.env | tail -1 | cut -d= -f2 | tr -d ' "'\''' || true)"
      [ -n "$p" ] && port="$p"
      grep -qE '^\s*UVICORN_SSL_CERTFILE\s*=\s*\S' /opt/pasarguard/.env && scheme=https
    fi
    ask PANEL_URL "Адрес панели" "$scheme://127.0.0.1:$port"
  fi
  ask PANEL_USER "Логин sudo-админа"
  ask_secret PANEL_PASS "Пароль админа"
  C_PANEL_URL="$PANEL_URL" C_PANEL_USER="$PANEL_USER" C_PANEL_PASS="$PANEL_PASS" \
  C_PROJECT="$GCP_PROJECT" C_API_KEY="$API_KEY" save_cfg
  ok "настройки → $CFG (только root)"

  # -------------------------------------------------------------- доступ к Drive
  step "Доступ к Google Drive"
  if ! pg-gdrive check >/dev/null 2>/tmp/pg-gdrive-check.err; then
    warn "gcloud не может писать в Drive: $(tail -c 200 /tmp/pg-gdrive-check.err)"
    echo "  $(c 2 'Нужен свой OAuth-клиент (один раз, ~2 минуты):')"
    echo "   1) https://console.cloud.google.com/auth/overview?project=$GCP_PROJECT → Get started:"
    echo "      любое имя, ваш email, Audience: External → Create"
    echo "   2) Audience → Publish app (чтобы доступ не слетал через 7 дней)"
    echo "   3) Clients → Create client → тип «Desktop app» → Create"
    echo "      скопируйте Client ID и Client secret"
    ask CLIENT_ID "Client ID" "" '\.apps\.googleusercontent\.com$'
    ask_secret CLIENT_SECRET "Client secret"
    C_CLIENT_ID="$CLIENT_ID" C_CLIENT_SECRET="$CLIENT_SECRET" C_DROP_OAUTH=1 save_cfg
    pg-gdrive oauth < /dev/tty
    pg-gdrive check >/dev/null || die "Доступа к Drive всё ещё нет: $(pg-gdrive check 2>&1 | tail -1)"
  fi
  rm -f /tmp/pg-gdrive-check.err
  ok "запись в Drive работает"

  # -------------------------------------------------------------- служба
  step "Синхронизация каждые $SYNC_MIN мин"
  cat > /etc/systemd/system/pg-gdrive.service <<EOF
[Unit]
Description=PasarGuard subscriptions -> Google Drive
After=network-online.target

[Service]
Type=oneshot
Environment=PATH=$GCLOUD_DIR/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
ExecStart=/usr/bin/python3 $DIR/sync.py sync
EOF
  cat > /etc/systemd/system/pg-gdrive.timer <<EOF
[Unit]
Description=PasarGuard -> Google Drive every $SYNC_MIN min

[Timer]
OnBootSec=1min
OnUnitActiveSec=${SYNC_MIN}min

[Install]
WantedBy=timers.target
EOF
  systemctl daemon-reload
  systemctl enable --now pg-gdrive.timer >/dev/null 2>&1
  ok "таймер pg-gdrive.timer включён"

  step "Первая синхронизация"
  systemctl stop pg-gdrive.service 2>/dev/null || true   # старая фоновая синхронизация не должна мешать
  pg-gdrive sync || warn "были ошибки — см. выше"

  n="$(wc -l < "$DIR/links.txt" 2>/dev/null || echo 0)"
  echo
  echo "  $(c '1;32' 'Готово.') Ссылок: $n. Пример:"
  head -3 "$DIR/links.txt" 2>/dev/null | sed 's/^/    /'
  echo
  echo "  $(c 2 'Ссылка также в «Заметке» каждого пользователя в панели (только ссылка).')"
  echo "  $(c 2 'pg-gdrive link USER · pg-gdrive links · pg-gdrive sync · journalctl -u pg-gdrive')"
}

main "$@"; exit $?
