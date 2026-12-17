import html
import io
import json
import logging
import os
import random
import re
import sys
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

import requests
from PIL import Image, ImageEnhance

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("vinted_clearance")

# --- Configuração via Variáveis de Ambiente ---
BOT_TOKEN = os.environ["VINTED_BOT_TOKEN"].strip()
CHAT_ID = int(os.environ["TELEGRAM_CHAT_ID"].strip())
ADMIN_USER_ID = int((os.getenv("TELEGRAM_ADMIN_USER_ID") or str(CHAT_ID)).strip())
ARCHIVE_CHAT_ID = int((os.getenv("TELEGRAM_ARCHIVE_CHAT_ID") or str(CHAT_ID)).strip())
VINTED_PROFILE_URL = os.environ["VINTED_PROFILE_URL"].strip()
APIFY_TOKEN = os.environ["APIFY_API_TOKEN"].strip()
APIFY_ACTOR_ID = (
    os.getenv("APIFY_ACTOR_ID") or "epicscrapers~vinted-search-scraper"
).strip().replace("/", "~")

STATE_FILE = Path(os.getenv("STATE_FILE") or "wardrobe_state.json")
MAX_RELIST_PER_DAY = int(os.getenv("MAX_RELIST_PER_DAY") or "3")
CIRCUIT_BREAKER_DROP_RATIO = 0.50
RELIST_MATCH_THRESHOLD = 0.78
PRICE_DROP_COOLDOWN_DAYS = 3

DRY_RUN = (os.getenv("DRY_RUN") or "false").lower() == "true"
COMMANDS_ONLY = (os.getenv("COMMANDS_ONLY") or "false").lower() == "true"

TG_API = f"https://api.telegram.org/bot{BOT_TOKEN}"
TG_FILE_API = f"https://api.telegram.org/file/bot{BOT_TOKEN}"
HTTP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    )
}

# Estado global em memória para evitar repetir 50 falhas se o canal de arquivo estiver inacessível
ARCHIVE_AVAILABLE = True


# =============================================================================
# 1. PERSISTÊNCIA EM JSON
# =============================================================================
def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def iso_now() -> str:
    return now_utc().isoformat()


def parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    dt = datetime.fromisoformat(value)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def load_state() -> dict[str, Any]:
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    return {
        "last_update_id": 0,
        "next_internal_id": 1,
        "last_sync_at": None,
        "items": {},
        "action_log": [],
    }


def save_state(state: dict[str, Any]) -> None:
    # Mantém apenas os últimos 300 registos de auditoria para não engordar o JSON
    state["action_log"] = state.get("action_log", [])[-300:]
    tmp = STATE_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(STATE_FILE)


def record_log(
    state: dict[str, Any],
    internal_id: str,
    action_type: str,
    old_price: float | None = None,
    new_price: float | None = None,
    notes: str = "",
) -> None:
    state.setdefault("action_log", []).append(
        {
            "internal_id": internal_id,
            "action_type": action_type,
            "old_price": old_price,
            "new_price": new_price,
            "notes": notes,
            "executed_at": iso_now(),
        }
    )


# =============================================================================
# 2. CLIENTE TELEGRAM (MENSAGENS, ÁLBUNS, FILE_ID E GETUPDATES)
# =============================================================================
def tg_post(
    method: str,
    payload: dict[str, Any] | None = None,
    files: dict[str, Any] | None = None,
) -> Any:
    url = f"{TG_API}/{method}"
    if files:
        resp = requests.post(url, data=payload or {}, files=files, timeout=60)
    else:
        resp = requests.post(url, json=payload or {}, timeout=30)

    try:
        data = resp.json()
    except ValueError:
        data = {"ok": False, "description": resp.text[:300]}

    if not resp.ok or not data.get("ok"):
        desc = data.get("description") or resp.text[:300]
        code = data.get("error_code") or resp.status_code
        raise RuntimeError(f"Telegram {method} falhou (HTTP {code}): {desc}")

    return data["result"]


def verify_telegram_access() -> None:
    global ARCHIVE_AVAILABLE

    me = tg_post("getMe")
    bot_user = me.get("username")
    log.info("Bot Telegram autenticado: @%s (id=%s)", bot_user, me.get("id"))

    # Validar acesso ao chat principal antes de gastar créditos na Apify
    try:
        chat = tg_post("getChat", {"chat_id": CHAT_ID})
        log.info(
            "Chat principal acessível: tipo=%s | titulo/nome=%s",
            chat.get("type"),
            chat.get("title") or chat.get("first_name") or "OK",
        )
    except Exception as exc:
        log.error(
            "Chat principal (TELEGRAM_CHAT_ID) inacessível para @%s: %s",
            bot_user,
            exc,
        )
        log.error(
            "DICA: Abre @%s no Telegram e envia /start (ou confirma se o bot é membro/admin do grupo/canal). "
            "No VintedClearance.yml, usa TELEGRAM_CHAT_ID: ${{ secrets.TELEGRAM_ADMIN_USER_ID }} para chat privado.",
            bot_user,
        )
        if not DRY_RUN:
            sys.exit(1)

    # Validar acesso ao canal de arquivo de fotos
    if ARCHIVE_CHAT_ID != CHAT_ID:
        try:
            arch = tg_post("getChat", {"chat_id": ARCHIVE_CHAT_ID})
            log.info(
                "Canal de arquivo acessível: tipo=%s | titulo=%s",
                arch.get("type"),
                arch.get("title") or arch.get("first_name") or "OK",
            )
        except Exception as exc:
            ARCHIVE_AVAILABLE = False
            log.warning(
                "Canal de arquivo (TELEGRAM_ARCHIVE_CHAT_ID) inacessível (%s). "
                "O backup de fotos será ignorado nesta execução — adiciona @%s como admin do canal "
                "e confirma o prefixo -100 no ID.",
                exc,
                bot_user,
            )


def send_message(
    text: str,
    chat_id: int = CHAT_ID,
    reply_markup: dict[str, Any] | None = None,
    disable_preview: bool = True,
) -> dict[str, Any]:
    if DRY_RUN:
        log.info("[DRY_RUN] sendMessage -> %s", text[:180].replace("\n", " "))
        return {}
    payload: dict[str, Any] = {
        "chat_id": chat_id,
        "text": text[:4096],
        "parse_mode": "HTML",
        "disable_web_page_preview": disable_preview,
    }
    if reply_markup:
        payload["reply_markup"] = reply_markup
    return tg_post("sendMessage", payload)


def edit_message_text(chat_id: int, message_id: int, text: str) -> None:
    if DRY_RUN:
        return
    try:
        tg_post(
            "editMessageText",
            {
                "chat_id": chat_id,
                "message_id": message_id,
                "text": text[:4096],
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            },
        )
    except Exception as exc:
        log.debug("Falha não crítica em editMessageText: %s", exc)


def answer_callback_silent(callback_query_id: str, text: str) -> None:
    """Ignora erros de expiração (o Telegram expira callback_id após alguns minutos)."""
    if DRY_RUN:
        return
    try:
        tg_post(
            "answerCallbackQuery",
            {"callback_query_id": callback_query_id, "text": text},
        )
    except Exception:
        pass


def normalize_to_jpeg(raw_bytes: bytes) -> bytes:
    """Converte WebP/PNG/outros formatos da CDN da Vinted para JPEG padrão aceite pelo Telegram."""
    with Image.open(io.BytesIO(raw_bytes)) as img:
        rgb = img.convert("RGB")
        # Telegram rejeita fotos muito grandes ou com dimensões somadas > 10000 px
        rgb.thumbnail((2048, 2048))
        out = io.BytesIO()
        rgb.save(out, format="JPEG", quality=90, optimize=True)
        return out.getvalue()


def archive_photos_to_telegram(
    image_urls: list[str], internal_id: str, title: str
) -> list[str]:
    """Descarrega fotos da Vinted, converte para JPEG e guarda no canal de arquivo."""
    global ARCHIVE_AVAILABLE
    if DRY_RUN or not image_urls or not ARCHIVE_AVAILABLE:
        return []

    file_ids: list[str] = []
    subset = image_urls[:10]
    for idx, url in enumerate(subset, start=1):
        try:
            r = requests.get(url, headers=HTTP_HEADERS, timeout=25)
            r.raise_for_status()
            jpeg_bytes = normalize_to_jpeg(r.content)
            payload = {
                "chat_id": str(ARCHIVE_CHAT_ID),
                "caption": f"#{internal_id} ({idx}/{len(subset)}) {title[:80]}",
                "disable_notification": "true",
            }
            files = {
                "photo": (f"orig_{internal_id}_{idx:02d}.jpg", jpeg_bytes, "image/jpeg")
            }
            res = tg_post("sendPhoto", payload=payload, files=files)
            photos = res.get("photo", [])
            if photos:
                file_ids.append(photos[-1]["file_id"])
        except Exception as exc:
            msg = str(exc)
            log.warning(
                "Falha ao arquivar foto %d do artigo #%s: %s", idx, internal_id, msg
            )
            if any(
                k in msg.lower()
                for k in ("chat not found", "forbidden", "not enough rights", "kicked")
            ):
                ARCHIVE_AVAILABLE = False
                log.warning(
                    "Arquivo de fotos desativado para o resto desta execução devido a erro de acesso ao chat."
                )
                break
    return file_ids


def download_photo_from_telegram(file_id: str) -> bytes | None:
    try:
        info = tg_post("getFile", {"file_id": file_id})
        file_path = info["file_path"]
        resp = requests.get(f"{TG_FILE_API}/{file_path}", timeout=30)
        resp.raise_for_status()
        return resp.content
    except Exception as exc:
        log.warning("Falha ao descarregar file_id %s: %s", file_id[:12], exc)
        return None


def send_processed_album(images_bytes: list[bytes], chat_id: int = CHAT_ID) -> None:
    if DRY_RUN or not images_bytes:
        return
    media = []
    files: dict[str, Any] = {}
    for idx, content in enumerate(images_bytes[:10], start=1):
        key = f"photo_{idx}"
        media.append({"type": "photo", "media": f"attach://{key}"})
        files[key] = (f"relist_{idx:02d}.jpg", content, "image/jpeg")
    tg_post(
        "sendMediaGroup",
        payload={"chat_id": str(chat_id), "media": json.dumps(media)},
        files=files,
    )


# =============================================================================
# 3. PROCESSAMENTO DE IMAGENS EM MEMÓRIA (ANTI-DUPLICADO)
# =============================================================================
def process_images_in_memory(
    raw_images: list[bytes], swap_cover: bool = False
) -> list[bytes]:
    """Remove EXIF, aplica micro-recorte assimétrico (2%-4%) e ajuste fotométrico leve."""
    ordered = list(raw_images)
    if swap_cover and len(ordered) >= 2:
        ordered[0], ordered[1] = ordered[1], ordered[0]

    processed: list[bytes] = []
    for raw in ordered:
        with Image.open(io.BytesIO(raw)) as img:
            rgb = img.convert("RGB")
            w, h = rgb.size

            left = int(w * random.uniform(0.01, 0.03))
            right = int(w * (1.0 - random.uniform(0.01, 0.03)))
            top = int(h * random.uniform(0.01, 0.03))
            bottom = int(h * (1.0 - random.uniform(0.01, 0.03)))
            cropped = rgb.crop((left, top, right, bottom))

            cropped = ImageEnhance.Brightness(cropped).enhance(
                random.uniform(1.02, 1.05)
            )
            cropped = ImageEnhance.Contrast(cropped).enhance(
                random.uniform(1.02, 1.05)
            )

            out = io.BytesIO()
            cropped.save(out, format="JPEG", quality=92, optimize=True)
            processed.append(out.getvalue())
    return processed


# =============================================================================
# 4. LEITURA DE COMANDOS E BOTÕES ACUMULADOS (GETUPDATES)
# =============================================================================
def is_authorized(user_id: int | None, chat_id: int | None) -> bool:
    return user_id == ADMIN_USER_ID or chat_id == CHAT_ID


def process_telegram_updates(state: dict[str, Any]) -> None:
    if DRY_RUN:
        log.info("[DRY_RUN] Leitura de getUpdates ignorada para não alterar offsets.")
        return

    offset = state.get("last_update_id", 0) + 1
    try:
        updates = tg_post(
            "getUpdates",
            {
                "offset": offset,
                "timeout": 0,
                "allowed_updates": ["message", "callback_query"],
            },
        )
    except Exception as exc:
        log.error("Falha em getUpdates: %s", exc)
        return

    if not updates:
        log.info("Sem novos comandos/botões pendentes no Telegram.")
        return

    log.info("A processar %d updates pendentes do Telegram.", len(updates))
    items = state["items"]

    for upd in updates:
        state["last_update_id"] = max(state.get("last_update_id", 0), upd["update_id"])

        # --- Cliques em botões inline ---
        if "callback_query" in upd:
            cq = upd["callback_query"]
            sender_id = cq.get("from", {}).get("id")
            msg = cq.get("message") or {}
            msg_chat_id = msg.get("chat", {}).get("id")
            if not is_authorized(sender_id, msg_chat_id):
                continue

            data = cq.get("data", "")
            parts = data.split(":")
            action = parts[0]
            internal_id = parts[1] if len(parts) > 1 else ""
            item = items.get(internal_id)
            if not item:
                answer_callback_silent(cq["id"], "Artigo não encontrado.")
                continue

            msg_id = msg.get("message_id")
            title_safe = html.escape(item["title"])

            if action == "min" and len(parts) == 3:
                val = float(parts[2])
                item["min_price"] = val
                item["updated_at"] = iso_now()
                answer_callback_silent(cq["id"], f"Mínimo definido: {val:.2f} €")
                if msg_id:
                    edit_message_text(
                        msg_chat_id,
                        msg_id,
                        f"✅ <b>#{internal_id}</b> {title_safe}\nPreço mínimo definido: <b>{val:.2f} €</b>",
                    )

            elif action == "ignore":
                item["status"] = "IGNORED"
                item["updated_at"] = iso_now()
                answer_callback_silent(cq["id"], "Artigo ignorado.")
                if msg_id:
                    edit_message_text(
                        msg_chat_id,
                        msg_id,
                        f"🚫 <b>#{internal_id}</b> {title_safe} — Ignorado pelo motor.",
                    )

            elif action == "drop_done" and len(parts) == 3:
                new_p = float(parts[2])
                old_p = item["current_price"]
                item["current_price"] = new_p
                item["last_action_at"] = iso_now()
                item["updated_at"] = iso_now()
                record_log(
                    state, internal_id, "PRICE_DROP", old_p, new_p, "Confirmado via botão"
                )
                answer_callback_silent(cq["id"], "Redução registada.")
                if msg_id:
                    edit_message_text(
                        msg_chat_id,
                        msg_id,
                        f"✅ <b>Preço atualizado:</b> {title_safe} ({old_p:.2f} € → {new_p:.2f} €)",
                    )

            elif action == "relist_done":
                item["status"] = "AWAITING_RELIST"
                item["last_action_at"] = iso_now()
                item["updated_at"] = iso_now()
                record_log(
                    state,
                    internal_id,
                    "RELIST",
                    item["current_price"],
                    None,
                    "Aguarda emparelhamento",
                )
                answer_callback_silent(cq["id"], "Marcado para emparelhamento.")
                if msg_id:
                    edit_message_text(
                        msg_chat_id,
                        msg_id,
                        f"✅ <b>Republicação confirmada:</b> #{internal_id} {title_safe}\n"
                        "O novo ID será emparelhado na próxima sincronização.",
                    )

            elif action == "snooze":
                until = (now_utc() + timedelta(days=3)).isoformat()
                item["snooze_until"] = until
                item["updated_at"] = iso_now()
                record_log(state, internal_id, "SNOOZE", notes="Adiado 3 dias")
                answer_callback_silent(cq["id"], "Adiado 3 dias.")
                if msg_id:
                    edit_message_text(
                        msg_chat_id,
                        msg_id,
                        f"⏭️ <b>Adiado 3 dias:</b> #{internal_id} {title_safe}",
                    )

            elif action == "bundle":
                item["status"] = "BUNDLE"
                item["last_action_at"] = iso_now()
                item["updated_at"] = iso_now()
                record_log(state, internal_id, "BUNDLE_FLAG", notes="Movido para lote")
                answer_callback_silent(cq["id"], "Movido para Lotes.")
                if msg_id:
                    edit_message_text(
                        msg_chat_id,
                        msg_id,
                        f"📦 <b>Movido para Lote:</b> #{internal_id} {title_safe}",
                    )

            elif action == "sold":
                item["status"] = "SOLD"
                item["last_action_at"] = iso_now()
                item["updated_at"] = iso_now()
                record_log(
                    state,
                    internal_id,
                    "SOLD",
                    item["current_price"],
                    notes="Confirmado via botão",
                )
                answer_callback_silent(cq["id"], "Marcado como vendido.")
                if msg_id:
                    edit_message_text(
                        msg_chat_id,
                        msg_id,
                        f"💰 <b>Vendido:</b> #{internal_id} {title_safe}",
                    )

        # --- Comandos de texto ---
        elif "message" in upd:
            msg = upd["message"]
            sender_id = msg.get("from", {}).get("id")
            msg_chat_id = msg.get("chat", {}).get("id")
            if not is_authorized(sender_id, msg_chat_id):
                continue

            text = (msg.get("text") or "").strip()
            if not text.startswith("/"):
                continue

            tokens = text.split()
            cmd = tokens[0].lower().split("@")[0]

            if cmd == "/min" and len(tokens) >= 3:
                target_id = tokens[1].lstrip("#")
                try:
                    val = float(tokens[2].replace(",", "."))
                except ValueError:
                    send_message("Formato inválido. Usa: <code>/min 12 14.5</code>")
                    continue
                if target_id in items:
                    items[target_id]["min_price"] = val
                    items[target_id]["updated_at"] = iso_now()
                    send_message(
                        f"✅ Preço mínimo do artigo <b>#{target_id}</b> "
                        f"({html.escape(items[target_id]['title'])}) atualizado para <b>{val:.2f} €</b>."
                    )
                else:
                    send_message(f"Artigo #{target_id} não encontrado.")

            elif cmd == "/status":
                active = [i for i in items.values() if i["status"] == "ACTIVE"]
                awaiting = [
                    i for i in items.values() if i["status"] == "AWAITING_RELIST"
                ]
                bundles = [i for i in items.values() if i["status"] == "BUNDLE"]
                missing_min = [i for i in active if i.get("min_price") is None]
                total_val = sum(float(i["current_price"]) for i in active)
                send_message(
                    "<b>Estado do Armário Vinted</b>\n"
                    f"• Ativos: <b>{len(active)}</b> ({total_val:.2f} €)\n"
                    f"• Sem preço mínimo: <b>{len(missing_min)}</b>\n"
                    f"• A aguardar emparelhamento: <b>{len(awaiting)}</b>\n"
                    f"• Sinalizados para Lote: <b>{len(bundles)}</b>"
                )

            elif cmd == "/lotes":
                bundles = [
                    (k, v) for k, v in items.items() if v["status"] == "BUNDLE"
                ]
                if not bundles:
                    send_message("Sem artigos marcados para lote.")
                else:
                    lines = [
                        f"• <b>#{k}</b> — {html.escape(v['title'])} ({float(v['current_price']):.2f} €)"
                        for k, v in bundles
                    ]
                    send_message(
                        "<b>Artigos para agrupar em Lote:</b>\n" + "\n".join(lines)
                    )

            elif cmd == "/pendentes":
                pending = [
                    (k, v)
                    for k, v in items.items()
                    if v["status"] == "ACTIVE" and v.get("min_price") is None
                ]
                if not pending:
                    send_message("Todos os artigos ativos têm preço mínimo definido.")
                else:
                    lines = [
                        f"• <b>#{k}</b> — {html.escape(v['title'])} (atual: {float(v['current_price']):.2f} €)"
                        for k, v in pending
                    ]
                    send_message(
                        "<b>Artigos sem preço mínimo:</b>\n"
                        + "\n".join(lines)
                        + "\n\nDefine com: <code>/min ID VALOR</code>"
                    )


# =============================================================================
# 5. RECOLHA PASSIVA VIA APIFY
# =============================================================================
def parse_price(raw_price: Any) -> float:
    if isinstance(raw_price, (int, float)):
        return float(raw_price)
    if isinstance(raw_price, dict):
        raw_price = (
            raw_price.get("amount")
            or raw_price.get("numeric")
            or raw_price.get("value")
            or 0
        )
    match = re.search(r"(\d+(?:[.,]\d+)?)", str(raw_price))
    if not match:
        return 0.0
    return float(match.group(1).replace(",", "."))


def extract_image_urls(raw_item: dict[str, Any]) -> list[str]:
    urls: list[str] = []
    for key in ("photos", "images", "imageUrls", "photoUrls"):
        val = raw_item.get(key)
        if isinstance(val, list):
            for entry in val:
                if isinstance(entry, str):
                    urls.append(entry)
                elif isinstance(entry, dict):
                    u = (
                        entry.get("full_size_url")
                        or entry.get("url")
                        or (entry.get("high_resolution") or {}).get("url")
                    )
                    if u:
                        urls.append(u)
    if not urls:
        single = (
            raw_item.get("photo")
            or raw_item.get("image")
            or raw_item.get("imageUrl")
        )
        if isinstance(single, str):
            urls.append(single)
        elif isinstance(single, dict):
            u = single.get("full_size_url") or single.get("url")
            if u:
                urls.append(u)
    return list(dict.fromkeys(urls))


def fetch_wardrobe_from_apify() -> list[dict[str, Any]]:
    endpoint = f"https://api.apify.com/v2/acts/{APIFY_ACTOR_ID}/run-sync-get-dataset-items"
    actor_input = {
        "urls": [VINTED_PROFILE_URL],
        "startUrls": [{"url": VINTED_PROFILE_URL}],
        "searchUrls": [VINTED_PROFILE_URL],
        "maxItems": 200,
    }
    log.info("A consultar Apify (%s) para %s...", APIFY_ACTOR_ID, VINTED_PROFILE_URL)
    resp = requests.post(
        endpoint,
        params={"token": APIFY_TOKEN, "clean": "true"},
        json=actor_input,
        timeout=240,
    )
    resp.raise_for_status()
    raw_items = resp.json()
    if not isinstance(raw_items, list):
        raise RuntimeError(f"Resposta inesperada da Apify: {type(raw_items)}")

    normalized: list[dict[str, Any]] = []
    for r in raw_items:
        vid = str(
            r.get("id") or r.get("itemId") or r.get("item_id") or ""
        ).strip()
        title = str(r.get("title") or "").strip()
        if not vid or not title:
            continue
        normalized.append(
            {
                "vinted_id": vid,
                "title": title,
                "description": str(r.get("description") or "").strip(),
                "price": parse_price(
                    r.get("price")
                    or r.get("price_numeric")
                    or r.get("total_item_price")
                ),
                "favourites": int(
                    r.get("favourite_count")
                    or r.get("favouriteCount")
                    or r.get("favourites")
                    or r.get("likes")
                    or 0
                ),
                "url": str(r.get("url") or f"https://www.vinted.pt/items/{vid}"),
                "image_urls": extract_image_urls(r),
            }
        )
    log.info("Recolhidos %d artigos públicos do armário.", len(normalized))
    if DRY_RUN and normalized:
        sample = normalized[0]
        log.info(
            "[DRY_RUN] Exemplo 1.º artigo: id=%s | titulo=%r | preco=%.2f | fav=%d | fotos=%d",
            sample["vinted_id"],
            sample["title"],
            sample["price"],
            sample["favourites"],
            len(sample["image_urls"]),
        )
    return normalized


# =============================================================================
# 6. RECONCILIADOR DE ESTADO E CIRCUIT BREAKER
# =============================================================================
def text_similarity(a: str, b: str) -> float:
    return SequenceMatcher(None, a.lower().strip(), b.lower().strip()).ratio()


def reconcile_state(
    state: dict[str, Any], scraped: list[dict[str, Any]]
) -> dict[str, Any]:
    items = state["items"]
    active_items = {k: v for k, v in items.items() if v["status"] == "ACTIVE"}

    if len(active_items) >= 3 and len(scraped) < len(active_items) * (
        1.0 - CIRCUIT_BREAKER_DROP_RATIO
    ):
        return {
            "aborted": True,
            "reason": (
                f"Queda anómala na recolha ({len(scraped)} recolhidos vs "
                f"{len(active_items)} ativos). Sincronização abortada para proteger o histórico."
            ),
        }

    scraped_by_vid = {s["vinted_id"]: s for s in scraped}
    existing_by_vid = {
        v["vinted_id"]: k for k, v in items.items() if v.get("vinted_id")
    }

    new_internal_ids: list[str] = []
    matched_relists: list[str] = []
    marked_sold: list[str] = []

    for internal_id, item in list(active_items.items()):
        vid = item.get("vinted_id")
        if vid in scraped_by_vid:
            s = scraped_by_vid[vid]
            item["title"] = s["title"]
            if s["description"]:
                item["description"] = s["description"]
            item["current_price"] = s["price"]
            item["favourites"] = s["favourites"]
            item["url"] = s["url"]
            item["updated_at"] = iso_now()
            if not item.get("photo_file_ids") and s["image_urls"]:
                item["photo_file_ids"] = archive_photos_to_telegram(
                    s["image_urls"], internal_id, s["title"]
                )
        else:
            item["status"] = "SOLD"
            item["updated_at"] = iso_now()
            record_log(
                state,
                internal_id,
                "SOLD",
                item["current_price"],
                notes="Desapareceu do armário público",
            )
            marked_sold.append(internal_id)

    awaiting = {
        k: v for k, v in items.items() if v["status"] == "AWAITING_RELIST"
    }

    for vid, s in scraped_by_vid.items():
        if vid in existing_by_vid:
            continue

        best_match_id = None
        best_score = 0.0
        for aid, aitem in awaiting.items():
            score = text_similarity(s["title"], aitem["title"])
            if score > best_score:
                best_score = score
                best_match_id = aid

        if best_match_id and best_score >= RELIST_MATCH_THRESHOLD:
            target = items[best_match_id]
            target["vinted_id"] = vid
            target["title"] = s["title"]
            if s["description"]:
                target["description"] = s["description"]
            target["current_price"] = s["price"]
            target["favourites"] = s["favourites"]
            target["url"] = s["url"]
            target["status"] = "ACTIVE"
            target["cycle_count"] = int(target.get("cycle_count", 0)) + 1
            target["listed_at"] = iso_now()
            target["snooze_until"] = None
            target["updated_at"] = iso_now()
            awaiting.pop(best_match_id, None)
            matched_relists.append(best_match_id)
            log.info(
                "Republicação emparelhada: #%s -> vinted_id=%s (score=%.2f)",
                best_match_id,
                vid,
                best_score,
            )
        else:
            new_id = str(state["next_internal_id"])
            state["next_internal_id"] += 1
            file_ids = archive_photos_to_telegram(
                s["image_urls"], new_id, s["title"]
            )
            items[new_id] = {
                "internal_id": new_id,
                "vinted_id": vid,
                "title": s["title"],
                "description": s["description"],
                "url": s["url"],
                "initial_price": s["price"],
                "current_price": s["price"],
                "min_price": None,
                "favourites": s["favourites"],
                "cycle_count": 0,
                "status": "ACTIVE",
                "listed_at": iso_now(),
                "last_action_at": None,
                "snooze_until": None,
                "photo_file_ids": file_ids,
                "created_at": iso_now(),
                "updated_at": iso_now(),
            }
            new_internal_ids.append(new_id)

    state["last_sync_at"] = iso_now()
    return {
        "aborted": False,
        "new_ids": new_internal_ids,
        "matched_relists": matched_relists,
        "marked_sold": marked_sold,
    }


# =============================================================================
# 7. MOTOR DE REGRAS (FILA DIÁRIA COM RATE LIMITER)
# =============================================================================
def build_daily_plan(state: dict[str, Any]) -> dict[str, Any]:
    now = now_utc()
    price_drops: list[dict[str, Any]] = []
    relist_candidates: list[dict[str, Any]] = []
    bundle_flags: list[dict[str, Any]] = []

    for internal_id, item in state["items"].items():
        if item["status"] != "ACTIVE":
            continue
        min_price = item.get("min_price")
        if min_price is None:
            continue

        snooze_dt = parse_iso(item.get("snooze_until"))
        if snooze_dt and snooze_dt > now:
            continue

        listed_dt = parse_iso(item.get("listed_at")) or now
        days_active = (now - listed_dt).days
        price = float(item["current_price"])
        min_p = float(min_price)
        favs = int(item.get("favourites", 0))
        cycles = int(item.get("cycle_count", 0))

        last_act = parse_iso(item.get("last_action_at"))
        days_since_action = (now - last_act).days if last_act else 999

        if (price <= min_p and cycles >= 2) or (price < 8.0 and days_active >= 14):
            bundle_flags.append(
                {
                    "internal_id": internal_id,
                    "reason": f"{days_active}d | {cycles} ciclos | {price:.2f} €",
                    "item": item,
                }
            )
            continue

        if (
            4 <= days_active <= 6
            and favs >= 3
            and price > min_p
            and days_since_action >= PRICE_DROP_COOLDOWN_DAYS
        ):
            suggested = max(min_p, min(price - 1.0, round(price * 0.90, 0)))
            if suggested < price:
                price_drops.append(
                    {
                        "internal_id": internal_id,
                        "suggested_price": suggested,
                        "reason": f"{days_active}d | {favs} fav",
                        "item": item,
                    }
                )
            continue

        if (5 <= days_active <= 7 and favs < 3) or days_active >= 10:
            suggested = max(min_p, round(price * 0.95, 0)) if price > min_p else price
            relist_candidates.append(
                {
                    "internal_id": internal_id,
                    "suggested_price": suggested,
                    "swap_cover": favs < 2,
                    "reason": f"{days_active}d | {favs} fav | ciclo {cycles}",
                    "item": item,
                }
            )

    relist_candidates.sort(
        key=lambda x: (-float(x["item"]["current_price"]), x["item"]["listed_at"])
    )

    return {
        "price_drops": price_drops,
        "relists": relist_candidates[:MAX_RELIST_PER_DAY],
        "relists_backlog": len(relist_candidates),
        "bundle_flags": bundle_flags,
    }


# =============================================================================
# 8. ENTREGA NO TELEGRAM (UX PARA TELEMÓVEL)
# =============================================================================
def notify_new_items(state: dict[str, Any], new_ids: list[str]) -> None:
    for internal_id in new_ids:
        item = state["items"][internal_id]
        price = float(item["current_price"])
        p20 = max(1.0, round(price * 0.80, 0))
        p30 = max(1.0, round(price * 0.70, 0))
        p40 = max(1.0, round(price * 0.60, 0))
        photos_n = len(item.get("photo_file_ids", []))

        text = (
            f"<b>Novo artigo detetado (#{internal_id})</b>\n"
            f"{html.escape(item['title'])}\n"
            f"Preço atual: <b>{price:.2f} €</b> | Backup: {photos_n} foto(s)\n\n"
            f"Define o preço mínimo (ou envia <code>/min {internal_id} VALOR</code>):"
        )
        keyboard = {
            "inline_keyboard": [
                [
                    {
                        "text": f"{p20:.0f} € (-20%)",
                        "callback_data": f"min:{internal_id}:{p20:.0f}",
                    },
                    {
                        "text": f"{p30:.0f} € (-30%)",
                        "callback_data": f"min:{internal_id}:{p30:.0f}",
                    },
                    {
                        "text": f"{p40:.0f} € (-40%)",
                        "callback_data": f"min:{internal_id}:{p40:.0f}",
                    },
                ],
                [
                    {
                        "text": "🚫 Ignorar este artigo",
                        "callback_data": f"ignore:{internal_id}",
                    },
                ],
            ]
        }
        send_message(text, reply_markup=keyboard)


def deliver_daily_plan(plan: dict[str, Any], report: dict[str, Any]) -> None:
    drops = plan["price_drops"]
    relists = plan["relists"]
    bundles = plan["bundle_flags"]

    if not drops and not relists and not bundles:
        if report["matched_relists"] or report["marked_sold"]:
            send_message(
                "<b>Resumo Vinted</b>\n"
                "• Sem ações urgentes hoje.\n"
                f"• Emparelhados: {len(report['matched_relists'])} | "
                f"Vendidos detetados: {len(report['marked_sold'])}"
            )
        else:
            log.info("Sem ações para enviar hoje.")
        return

    summary = (
        f"<b>PLANO VINTED — {now_utc().strftime('%d/%m')}</b>\n"
        f"• Baixar preço: <b>{len(drops)}</b>\n"
        f"• Republicar: <b>{len(relists)}</b> (de {plan['relists_backlog']} elegíveis)\n"
        f"• Passar para Lote: <b>{len(bundles)}</b>"
    )
    if report["marked_sold"]:
        summary += f"\n• Vendidos detetados: <b>{len(report['marked_sold'])}</b>"
    send_message(summary)

    for d in drops:
        iid = d["internal_id"]
        item = d["item"]
        new_p = d["suggested_price"]
        text = (
            f"<b>BAIXAR PREÇO (#{iid})</b> — {html.escape(d['reason'])}\n"
            f"{html.escape(item['title'])}\n"
            f"Atual: {float(item['current_price']):.2f} € → <b>Novo: {new_p:.2f} €</b> "
            f"(Mín: {float(item['min_price']):.2f} €)\n"
            f'<a href="{html.escape(item["url"])}">Abrir anúncio na Vinted</a>'
        )
        kb = {
            "inline_keyboard": [
                [
                    {
                        "text": "✅ Preço alterado",
                        "callback_data": f"drop_done:{iid}:{new_p:.2f}",
                    },
                    {"text": "⏭️ Adiar 3d", "callback_data": f"snooze:{iid}"},
                    {"text": "💰 Vendido", "callback_data": f"sold:{iid}"},
                ]
            ]
        }
        send_message(text, reply_markup=kb)

    for idx, r in enumerate(relists, start=1):
        iid = r["internal_id"]
        item = r["item"]
        file_ids = item.get("photo_file_ids", [])

        if DRY_RUN:
            photo_note = f"[DRY_RUN] {len(file_ids)} foto(s) em arquivo"
        else:
            raw_imgs = [
                b for fid in file_ids if (b := download_photo_from_telegram(fid))
            ]
            if raw_imgs:
                processed = process_images_in_memory(
                    raw_imgs, swap_cover=r["swap_cover"]
                )
                send_processed_album(processed)
                photo_note = "Fotos tratadas acima" + (
                    " (capa trocada: 2 → 1)"
                    if r["swap_cover"] and len(processed) >= 2
                    else ""
                )
            else:
                photo_note = "⚠️ Sem backup de fotos em arquivo (guarda manualmente antes de apagar)"

        desc = (item.get("description") or "(sem descrição guardada)")[:2800]
        text = (
            f"<b>REPUBLICAR ({idx}/{len(relists)}) — #{iid}</b> | {html.escape(r['reason'])}\n"
            f"<b>Preço sugerido:</b> {r['suggested_price']:.2f} € "
            f"(atual: {float(item['current_price']):.2f} € | mín: {float(item['min_price']):.2f} €)\n"
            f"<i>{html.escape(photo_note)}</i>\n"
            f'<a href="{html.escape(item["url"])}">Abrir anúncio antigo para apagar</a>\n\n'
            f"<b>Título (tocar para copiar):</b>\n"
            f"<code>{html.escape(item['title'])}</code>\n\n"
            f"<b>Descrição (tocar para copiar):</b>\n"
            f"<pre>{html.escape(desc)}</pre>"
        )
        kb = {
            "inline_keyboard": [
                [
                    {
                        "text": "✅ Apaguei e republiquei",
                        "callback_data": f"relist_done:{iid}",
                    },
                    {"text": "⏭️ Adiar 3d", "callback_data": f"snooze:{iid}"},
                ],
                [
                    {"text": "📦 Passar para Lote", "callback_data": f"bundle:{iid}"},
                    {"text": "💰 Já vendi", "callback_data": f"sold:{iid}"},
                ],
            ]
        }
        send_message(text, reply_markup=kb)

    for b in bundles:
        iid = b["internal_id"]
        item = b["item"]
        text = (
            f"<b>ALERTA DE LOTE (#{iid})</b> — {html.escape(b['reason'])}\n"
            f"{html.escape(item['title'])}\n"
            "Sem tração individual. Recomenda-se agrupar por tamanho/categoria."
        )
        kb = {
            "inline_keyboard": [
                [
                    {"text": "📦 Mover para Lote", "callback_data": f"bundle:{iid}"},
                    {"text": "⏭️ Adiar 3d", "callback_data": f"snooze:{iid}"},
                    {"text": "💰 Vendido", "callback_data": f"sold:{iid}"},
                ]
            ]
        }
        send_message(text, reply_markup=kb)


# =============================================================================
# 9. ORQUESTRAÇÃO PRINCIPAL
# =============================================================================
def main() -> None:
    verify_telegram_access()
    state = load_state()

    # Passo 1: Ler sempre primeiro os cliques e comandos acumulados no Telegram
    process_telegram_updates(state)

    if COMMANDS_ONLY:
        if not DRY_RUN:
            save_state(state)
        log.info("Modo COMMANDS_ONLY concluído.")
        return

    # Passo 2: Recolha passiva do armário público
    try:
        scraped = fetch_wardrobe_from_apify()
    except Exception as exc:
        log.error("Erro na recolha Apify: %s", exc)
        send_message(
            f"⚠️ <b>Erro na recolha Vinted (Apify):</b>\n<code>{html.escape(str(exc)[:400])}</code>"
        )
        if not DRY_RUN:
            save_state(state)
        sys.exit(1)

    # Passo 3: Reconciliação + Circuit Breaker
    report = reconcile_state(state, scraped)
    if report["aborted"]:
        log.warning(report["reason"])
        send_message(
            f"⚠️ <b>Sincronização Vinted abortada</b>\n{html.escape(report['reason'])}"
        )
        if not DRY_RUN:
            save_state(state)
        return

    # Passo 4: Pedir preço mínimo para artigos novos
    if report["new_ids"]:
        notify_new_items(state, report["new_ids"])

    # Passo 5: Calcular fila diária e enviar pacotes prontos para telemóvel
    plan = build_daily_plan(state)
    deliver_daily_plan(plan, report)

    if not DRY_RUN:
        save_state(state)
    log.info("Ciclo concluído com sucesso (dry_run=%s).", DRY_RUN)


if __name__ == "__main__":
    main()
