#!/usr/bin/env python3
"""Telegram-бот: админка сайта Perez для самого Переза (тексты бота на французском).

Перез кидает фото и выбирает раздел, листает свои фото, удаляет и двигает их.
Бот кладёт фото в photos/<раздел>/, запускает build.py, коммитит в main
и выкладывает site/ в ветку gh-pages (как deploy.sh). Сайт обновляется за 1-2 минуты.

Живёт на сервере 195.133.21.95: папка /root/bots/perez-site, служба systemd perez-site-bot.
Рядом config.json (не в git):
  {"token": "...", "repo": "/root/bots/perez-site/repo",
   "usernames": ["Perez098765"], "admin_ids": [314258014]}
Доступ: admin_ids и ники из usernames (при первом сообщении ник запоминается по id).
"""
import json
import re
import shutil
import subprocess
import sys
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

from PIL import Image, ImageOps

try:
    import pillow_heif  # фото с iPhone, присланные файлом (HEIC)
    pillow_heif.register_heif_opener()
except ImportError:
    pass

BASE = Path(__file__).resolve().parent
CFG = json.loads((BASE / "config.json").read_text())
TOKEN = CFG["token"]
REPO = Path(CFG["repo"])
ADMIN_IDS = set(CFG.get("admin_ids", []))
USERNAMES = {u.lower().lstrip("@") for u in CFG.get("usernames", [])}
STATE_FILE = BASE / "state.json"
INCOMING = BASE / "incoming"
SITE = "https://dolmyan.github.io/perez-model/"
EXT = {".jpg", ".jpeg", ".png", ".webp", ".heic"}
MAX_SIDE = 2560

CATS = {"fashion": "👔 Fashion", "body": "💪 Body", "image": "🙂 Image"}
HERO = "⭐ Photo principale"
CAT_HINT = {"fashion": "vêtements", "body": "corps", "image": "visage"}

BTN_ADD = "📷 Ajouter des photos"
BTN_LIST = "🗂 Mes photos"
BTN_SITE = "🌐 Voir mon site"
BTN_HELP = "❓ Aide"
KEYBOARD = {"keyboard": [[{"text": BTN_ADD}, {"text": BTN_LIST}],
                         [{"text": BTN_SITE}, {"text": BTN_HELP}]],
            "resize_keyboard": True, "is_persistent": True}
DONE = "Le site change dans 1-2 minutes ⏱"

WELCOME = (
    "Bonjour Perez ! 👋\n\n"
    "Ici, tu changes les photos de ton site.\n\n"
    "📷 AJOUTER : envoie-moi tes photos.\n"
    "🗂 VOIR ou SUPPRIMER : appuie sur « Mes photos ».\n\n"
    "Les boutons sont en bas 👇"
)
HELP = (
    "❓ Aide\n\n"
    "📷 AJOUTER une photo :\n"
    "1. Appuie sur 📎 (en bas)\n"
    "2. Choisis tes photos\n"
    "3. Envoie\n"
    "4. Choisis la catégorie\n\n"
    "🗑 SUPPRIMER une photo :\n"
    "1. Appuie sur « 🗂 Mes photos »\n"
    "2. Choisis la catégorie\n"
    "3. Cherche la photo avec ⬅️ ➡️\n"
    "4. Appuie sur 🗑 Supprimer\n\n"
    "⬆️ Monter = la photo passe avant.\n"
    "⏫ En premier = la photo est la première.\n\n"
    + DONE + "\n\nUn problème ? Écris à Valera."
)
ADD_HINT = (
    "📷 Envoie-moi tes photos ici.\n\n"
    "Appuie sur 📎 (en bas), choisis une ou plusieurs photos, puis envoie."
)


def log(*a):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), *a, flush=True)


# ---------- состояние ----------

def load_state():
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text())
    return {}


state = load_state()
state.setdefault("offset", 0)
state.setdefault("allowed_ids", [])
state.setdefault("batches", {})
state.setdefault("fid", {})


def save_state():
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1))
    tmp.replace(STATE_FILE)


# ---------- Telegram ----------

def api(method, data=None, files=None, timeout=70):
    url = f"https://api.telegram.org/bot{TOKEN}/{method}"
    data = {k: (v if isinstance(v, str) else json.dumps(v, ensure_ascii=False))
            for k, v in (data or {}).items() if v is not None}
    if files:
        b = uuid.uuid4().hex
        body = b""
        for k, v in data.items():
            body += (f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n').encode()
        for k, path in files.items():
            body += (f'--{b}\r\nContent-Disposition: form-data; name="{k}"; filename="photo.jpg"\r\n'
                     f"Content-Type: image/jpeg\r\n\r\n").encode() + Path(path).read_bytes() + b"\r\n"
        body += f"--{b}--\r\n".encode()
        req = urllib.request.Request(url, data=body,
                                     headers={"Content-Type": f"multipart/form-data; boundary={b}"})
    else:
        req = urllib.request.Request(url, data=urllib.parse.urlencode(data).encode())
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        try:
            res = json.loads(e.read() or b"{}")
        except ValueError:
            res = {"ok": False, "description": str(e)}
        if "not modified" not in res.get("description", ""):
            log("API", method, res.get("description"))
        return res


def send(chat, text, markup=None):
    return api("sendMessage", {"chat_id": chat, "text": text,
                               "reply_markup": markup or KEYBOARD,
                               "disable_web_page_preview": True})


def edit_text(chat, msg, text, markup=None):
    return api("editMessageText", {"chat_id": chat, "message_id": msg, "text": text,
                                   "reply_markup": markup or {"inline_keyboard": []},
                                   "disable_web_page_preview": True})


def ikb(rows):
    return {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in row] for row in rows]}


def site_button():
    return {"inline_keyboard": [[{"text": "🌐 Voir le site", "url": SITE}]]}


def notify_admins(text):
    for a in ADMIN_IDS:
        api("sendMessage", {"chat_id": a, "text": text[:4000]})


# ---------- git и сборка сайта ----------

def git(*args, check=True):
    r = subprocess.run(["git", "-C", str(REPO), *args], capture_output=True, text=True)
    if check and r.returncode:
        raise RuntimeError(f"git {' '.join(args)}: {r.stderr.strip()}")
    return r


def sync():
    git("fetch", "-q", "origin", "main")
    git("reset", "-q", "--hard", "origin/main")
    git("clean", "-qfd", "photos", "site")


def publish(message, mutate):
    """Свежий main -> mutate() -> build.py -> commit -> push main и gh-pages. Повтор при гонке."""
    for attempt in (1, 2, 3):
        sync()
        result = mutate()
        if not git("status", "--porcelain", "photos").stdout.strip():
            return result
        subprocess.run([sys.executable, "build.py"], cwd=REPO, check=True,
                       capture_output=True, text=True)
        git("add", "-A", "photos", "site")
        git("commit", "-qm", f"Bot: {message}")
        if git("push", "-q", "origin", "HEAD:main", check=False).returncode == 0:
            break
        log("push rejected, retry", attempt)
        time.sleep(2)
    else:
        raise RuntimeError("push main failed 3 times")
    # gh-pages = содержимое site/ (как deploy.sh, но без долгого subtree split)
    tree = git("rev-parse", "HEAD:site").stdout.strip()
    commit = git("commit-tree", tree, "-m", f"Site: {message}").stdout.strip()
    git("push", "-qf", "origin", f"{commit}:refs/heads/gh-pages")
    log("published:", message)
    return result


def section_dir(cat):
    return REPO / "photos" / cat


def section_files(cat):
    d = section_dir(cat)
    return sorted(p for p in d.glob("*") if p.suffix.lower() in EXT and not p.name.startswith(".")) \
        if d.exists() else []


def rest(p):
    return re.sub(r"^\d+-", "", p.name)


def write_order(cat, paths):
    """Переименовывает файлы раздела в 01-, 02-... в заданном порядке (build.py берёт порядок по имени)."""
    d = section_dir(cat)
    tmp = []
    for p in paths:
        t = d / (".tmp-" + rest(p))
        p.rename(t)
        tmp.append(t)
    for i, t in enumerate(tmp, 1):
        t.rename(d / f"{i:02d}-{t.name[5:]}")


def find(cat, r):
    files = section_files(cat)
    for i, p in enumerate(files):
        if rest(p) == r:
            return i, files
    return None, files


def op_add(cat, uids):
    def mutate():
        if cat == "hero":
            d = section_dir("hero")
            d.mkdir(parents=True, exist_ok=True)
            for p in d.glob("*"):
                p.unlink()
            shutil.copy2(INCOMING / f"{uids[0]}.jpg", d / f"hero-{uids[0]}.jpg")
            return
        d = section_dir(cat)
        d.mkdir(parents=True, exist_ok=True)
        old = section_files(cat)
        new = []
        for u in uids:
            dst = d / f"00-{u}.jpg"
            shutil.copy2(INCOMING / f"{u}.jpg", dst)
            new.append(dst)
        write_order(cat, new + old)  # новые фото встают первыми
    what = "main photo" if cat == "hero" else f"{len(uids)} photo(s) to {cat}"
    publish(f"add {what}", mutate)
    for u in uids:
        (INCOMING / f"{u}.jpg").unlink(missing_ok=True)


def op_delete(cat, r):
    def mutate():
        i, files = find(cat, r)
        if i is None:
            return False
        files.pop(i).unlink()
        write_order(cat, files)
        return True
    return publish(f"delete {cat}/{r}", mutate)


def op_move(cat, r, top):
    def mutate():
        i, files = find(cat, r)
        if i is None or i == 0:
            return i
        p = files.pop(i)
        j = 0 if top else i - 1
        files.insert(j, p)
        write_order(cat, files)
        return j
    return publish(f"move {cat}/{r} {'to top' if top else 'up'}", mutate)


# ---------- приём фото ----------

def download(file_id, dst):
    r = api("getFile", {"file_id": file_id})
    if not r.get("ok"):
        raise ValueError(r.get("description", "getFile failed"))
    url = f"https://api.telegram.org/file/bot{TOKEN}/{r['result']['file_path']}"
    with urllib.request.urlopen(url, timeout=120) as resp:
        dst.write_bytes(resp.read())


def normalize(src, dst):
    im = ImageOps.exif_transpose(Image.open(src)).convert("RGB")
    im.thumbnail((MAX_SIDE, MAX_SIDE))
    im.save(dst, "JPEG", quality=90, optimize=True)


def ask_rows(n):
    rows = [[(f"{CATS[c]} ({CAT_HINT[c]})", f"c:{c}")] for c in CATS]
    if n == 1:
        rows.append([(f"{HERO} (en haut du site)", "c:hero")])
    rows.append([("❌ Annuler", "c:x")])
    return ikb(rows)


def ask_text(n):
    if n == 1:
        return "📷 1 photo reçue.\n\nOù la mettre sur le site ? 👇"
    return f"📷 {n} photos reçues.\n\nOù les mettre sur le site ? 👇"


def on_photo(chat, file_id):
    INCOMING.mkdir(exist_ok=True)
    u = uuid.uuid4().hex[:10]
    raw = INCOMING / f"{u}.raw"
    try:
        download(file_id, raw)
        normalize(raw, INCOMING / f"{u}.jpg")
    except Exception as e:
        log("photo error:", e)
        too_big = "too big" in str(e)
        send(chat, "😕 Photo trop grande. Envoie-la comme photo normale, pas comme fichier."
             if too_big else "😕 Je n'arrive pas à lire cette photo. Essaie encore.")
        return
    finally:
        raw.unlink(missing_ok=True)
    key = str(chat)
    b = state["batches"].get(key)
    if b and time.time() - b.get("ts", 0) > 1800:  # старый вопрос без ответа: задаём заново внизу
        edit_text(chat, b["msg"], "⬇️")
        r = api("sendMessage", {"chat_id": chat, "text": ask_text(len(b["files"]) + 1),
                                "reply_markup": ask_rows(len(b["files"]) + 1)})
        b["msg"] = r.get("result", {}).get("message_id")
        b["files"].append(u)
        b["ts"] = time.time()
    elif b:
        b["files"].append(u)
        b["ts"] = time.time()
        n = len(b["files"])
        edit_text(chat, b["msg"], ask_text(n), ask_rows(n))
    else:
        r = api("sendMessage", {"chat_id": chat, "text": ask_text(1), "reply_markup": ask_rows(1)})
        state["batches"][key] = {"files": [u], "msg": r.get("result", {}).get("message_id"),
                                 "ts": time.time()}
    save_state()


def on_choose(chat, msg, cat):
    b = state["batches"].pop(str(chat), None)
    save_state()
    if not b or b.get("msg") != msg:
        if b:  # нажали кнопку под старым вопросом, а ждёт другой
            state["batches"][str(chat)] = b
            save_state()
        edit_text(chat, msg, "✅ Déjà fait.")
        return
    uids = b["files"]
    if cat == "x":
        for u in uids:
            (INCOMING / f"{u}.jpg").unlink(missing_ok=True)
        edit_text(chat, msg, "❌ Annulé. Rien n'a changé sur le site.")
        return
    n = len(uids)
    edit_text(chat, msg, "⏳ Je mets " + ("la photo" if n == 1 else f"les {n} photos")
              + " sur le site... Attends un peu.")
    op_add(cat, uids)
    if cat == "hero":
        text = f"✅ C'est fait !\nC'est la nouvelle {HERO.lower()[2:]} (en haut du site).\n\n{DONE}"
    else:
        what = "1 photo ajoutée" if n == 1 else f"{n} photos ajoutées"
        text = f"✅ C'est fait !\n{what} dans {CATS[cat]}.\nElles sont en premier.\n\n{DONE}"
        if n == 1:
            text = text.replace("Elles sont en premier", "Elle est en premier")
    edit_text(chat, msg, text, site_button())


# ---------- просмотр, удаление, порядок ----------

def menu_markup():
    rows = []
    for c in CATS:
        n = len(section_files(c))
        rows.append([(f"{CATS[c]} · {n} photo" + ("s" if n != 1 else ""), f"s:{c}")])
    rows.append([(HERO, "s:hero")])
    return ikb(rows)


def show_menu(chat):
    sync()
    api("sendMessage", {"chat_id": chat, "text": "🗂 Tes photos sur le site.\n\nChoisis une catégorie 👇",
                        "reply_markup": menu_markup()})


def photo_markup(cat, idx, n, r):
    if cat == "hero":
        return ikb([[("🔙 Menu", "m")]])
    nav = [("⬅️", f"v:{cat}:{(idx - 1) % n}"), (f"{idx + 1} / {n}", "noop"),
           ("➡️", f"v:{cat}:{(idx + 1) % n}")]
    rows = [nav]
    if idx > 0:
        rows.append([("⬆️ Monter", f"u:{cat}:{r}"), ("⏫ En premier", f"t:{cat}:{r}")])
    rows.append([("🗑 Supprimer", f"d:{cat}:{r}")])
    rows.append([("🔙 Menu", "m")])
    return ikb(rows)


def files_of(cat):
    return section_files("hero")[:1] if cat == "hero" else section_files(cat)


def caption(cat, idx, n, note=""):
    if cat == "hero":
        c = (f"{HERO} (en haut du site).\n\n"
             "Pour la changer : envoie une nouvelle photo et choisis ⭐.")
    else:
        c = f"{CATS[cat]}\nPhoto {idx + 1} sur {n}"
    return (note + "\n\n" + c) if note else c


def show_photo(chat, msg, cat, idx, note=""):
    """msg=None: новое сообщение с фото; иначе меняем фото в этом сообщении."""
    files = files_of(cat)
    if not files:
        if msg:
            api("deleteMessage", {"chat_id": chat, "message_id": msg})
        name = HERO if cat == "hero" else CATS[cat]
        api("sendMessage", {"chat_id": chat, "text": (note + "\n\n" if note else "")
                            + f"Il n'y a pas de photos dans {name}.\n\nPour en ajouter, envoie-moi des photos 📷",
                            "reply_markup": menu_markup()})
        return
    idx = max(0, min(idx, len(files) - 1))
    p = files[idx]
    r = rest(p)
    cap = caption(cat, idx, len(files), note)
    markup = photo_markup(cat, idx, len(files), r)
    fid = state["fid"].get(r)
    if msg:
        media = {"type": "photo", "media": fid or "attach://f", "caption": cap}
        res = api("editMessageMedia", {"chat_id": chat, "message_id": msg, "media": media,
                                       "reply_markup": markup}, files=None if fid else {"f": p})
        if not res.get("ok") and fid and "not modified" not in res.get("description", ""):
            media["media"] = "attach://f"  # file_id устарел: грузим заново
            res = api("editMessageMedia", {"chat_id": chat, "message_id": msg, "media": media,
                                           "reply_markup": markup}, files={"f": p})
    else:
        data = {"chat_id": chat, "caption": cap, "reply_markup": markup}
        res = api("sendPhoto", {**data, "photo": fid}) if fid else {"ok": False}
        if not res.get("ok"):
            res = api("sendPhoto", data, files={"photo": p})
    photos = (res.get("result") or {}).get("photo") if isinstance(res.get("result"), dict) else None
    if photos:
        state["fid"][r] = photos[-1]["file_id"]
        save_state()


def on_callback(q):
    chat = q["message"]["chat"]["id"]
    msg = q["message"]["message_id"]
    d = q.get("data", "")
    api("answerCallbackQuery", {"callback_query_id": q["id"]})
    if not allowed(q["from"]):
        return
    parts = d.split(":", 2)
    kind = parts[0]
    if kind == "noop":
        return
    if len(parts) > 1 and parts[1] not in (*CATS, "hero", "x"):
        return
    if kind == "c":
        on_choose(chat, msg, parts[1])
    elif kind == "m":
        api("deleteMessage", {"chat_id": chat, "message_id": msg})
        show_menu(chat)
    elif kind == "s":
        sync()
        api("deleteMessage", {"chat_id": chat, "message_id": msg})
        show_photo(chat, None, parts[1], 0)
    elif kind == "v":
        show_photo(chat, msg, parts[1], int(parts[2]))
    elif kind == "d":
        cat, r = parts[1], parts[2]
        api("editMessageCaption", {"chat_id": chat, "message_id": msg,
                                   "caption": "🗑 Supprimer cette photo du site ?",
                                   "reply_markup": ikb([[("✅ Oui, supprimer", f"y:{cat}:{r}")],
                                                        [("❌ Non, garder", f"n:{cat}:{r}")]])})
    elif kind == "n":
        cat, r = parts[1], parts[2]
        i, _ = find(cat, r)
        show_photo(chat, msg, cat, i or 0)
    elif kind == "y":
        cat, r = parts[1], parts[2]
        i, _ = find(cat, r)
        api("editMessageCaption", {"chat_id": chat, "message_id": msg,
                                   "caption": "⏳ Je supprime la photo... Attends un peu."})
        ok = op_delete(cat, r)
        note = f"✅ Photo supprimée !\n{DONE}" if ok else "Cette photo n'est déjà plus sur le site."
        show_photo(chat, msg, cat, i or 0, note)
    elif kind in ("u", "t"):
        cat, r = parts[1], parts[2]
        api("editMessageCaption", {"chat_id": chat, "message_id": msg,
                                   "caption": "⏳ Je change l'ordre... Attends un peu."})
        j = op_move(cat, r, kind == "t")
        show_photo(chat, msg, cat, j or 0, f"✅ C'est fait !\n{DONE}")


# ---------- сообщения ----------

def allowed(user):
    uid = user["id"]
    if uid in ADMIN_IDS or uid in state["allowed_ids"]:
        return True
    if (user.get("username") or "").lower() in USERNAMES:
        state["allowed_ids"].append(uid)
        save_state()
        log("allowed new id", uid, user.get("username"))
        return True
    return False


def on_message(m):
    if m["chat"].get("type") != "private":
        return
    chat = m["chat"]["id"]
    if not allowed(m["from"]):
        log("rejected", m["from"].get("id"), m["from"].get("username"))
        api("sendMessage", {"chat_id": chat, "text": "🔒 Ce bot est privé."})
        return
    doc = m.get("document") or {}
    if m.get("photo"):
        on_photo(chat, m["photo"][-1]["file_id"])
    elif doc.get("mime_type", "").startswith("image/") or \
            Path(doc.get("file_name", "")).suffix.lower() in EXT:
        on_photo(chat, doc["file_id"])
    elif any(k in m for k in ("video", "animation", "video_note", "document", "audio", "voice", "sticker")):
        send(chat, "📷 Ici, seulement des photos.")
    else:
        t = (m.get("text") or "").strip()
        if t == BTN_ADD:
            send(chat, ADD_HINT)
        elif t == BTN_LIST:
            show_menu(chat)
        elif t == BTN_SITE:
            api("sendMessage", {"chat_id": chat, "text": "🌐 Ton site :", "reply_markup": site_button()})
        elif t == BTN_HELP:
            send(chat, HELP)
        elif t.startswith("/start"):
            send(chat, WELCOME)
        else:
            send(chat, "🙂 Utilise les boutons en bas 👇\n\nPour ajouter : envoie une photo 📷")


def handle(u):
    if "callback_query" in u:
        q = u["callback_query"]
        if "message" in q:
            on_callback(q)
    elif "message" in u:
        on_message(u["message"])


def chat_of(u):
    if "callback_query" in u:
        return u["callback_query"].get("message", {}).get("chat", {}).get("id")
    return u.get("message", {}).get("chat", {}).get("id")


def setup():
    api("setMyCommands", {"commands": [{"command": "start", "description": "Menu"}]})
    api("setMyDescription", {"description": "Ici, Perez change les photos de son site. Appuie sur DÉMARRER 👇"})
    api("setMyShortDescription", {"short_description": "Les photos du site de Perez"})


def poll():
    setup()
    log("started")
    while True:
        r = api("getUpdates", {"offset": state["offset"], "timeout": 50,
                               "allowed_updates": ["message", "callback_query"]}, timeout=70)
        if not r.get("ok"):
            time.sleep(5)
            continue
        for u in r["result"]:
            state["offset"] = u["update_id"] + 1
            save_state()
            try:
                handle(u)
            except Exception:
                tb = traceback.format_exc()
                log("ERROR", tb)
                c = chat_of(u)
                if c:
                    api("sendMessage", {"chat_id": c, "text": "😕 Il y a un problème. Réessaie dans 5 minutes.\n"
                                        "Valera est prévenu.", "reply_markup": KEYBOARD})
                notify_admins("Perez bot error:\n" + tb[-3000:])


if __name__ == "__main__":
    poll()
