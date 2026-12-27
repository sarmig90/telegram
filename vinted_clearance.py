import base64
import html
import io
import json
import logging
import os
import random
import re
import statistics
import sys
import time
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus

import requests
from PIL import Image, ImageEnhance

from api_quota_tracker import QuotaTracker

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

# Chaves de IA (reutilizadas do repositório)
GEMINI_API_KEY = (os.getenv("GEMINI_API_KEY") or "").strip()
GROQ_API_KEY = (os.getenv("GROQ_API_KEY") or "").strip()
OPENROUTER_API_KEY = (os.getenv("OPENROUTER_API_KEY") or "").strip()
AI_GEMINI_MODEL = (os.getenv("AI_GEMINI_MODEL") or "").strip()
AI_GROQ_MODEL = (os.getenv("AI_GROQ_MODEL") or "").strip()

STATE_FILE = Path(os.getenv("STATE_FILE") or "wardrobe_state.json")
MAX_RELIST_ENV = (os.getenv("MAX_RELIST_PER_DAY") or "").strip()
MAX_BUNDLES_PER_DAY = int(os.getenv("MAX_BUNDLES_PER_DAY") or "2")
MAX_VISION_AUDITS_PER_RUN = int(os.getenv("MAX_VISION_AUDITS_PER_RUN") or "5")
MAX_BENCHMARKS_PER_DAY = int(os.getenv("MAX_BENCHMARKS_PER_DAY") or "1")
AI_PACE_SECONDS = float(os.getenv("AI_PACE_SECONDS") or "2.5")

MAX_AI_DISCOUNT_PCT = float(os.getenv("MAX_AI_DISCOUNT_PCT") or "0.50")
MAX_BENCHMARK_DISCOUNT_PCT = 0.60
ABSOLUTE_MIN_FLOOR = float(os.getenv("ABSOLUTE_MIN_FLOOR") or "2.0")
CIRCUIT_BREAKER_DROP_RATIO = 0.50
RELIST_MATCH_THRESHOLD = 0.72

VINTED_PRICE_BRACKETS = (5.0, 10.0, 15.0, 20.0, 25.0, 30.0, 40.0, 50.0, 75.0, 100.0)
ZOMBIE_MIN_DAYS = 30
ZOMBIE_MIN_CYCLES = 3

SWAP_COVER_ENABLED = (os.getenv("SWAP_COVER_ENABLED") or "false").lower() == "true"

DRY_RUN = (os.getenv("DRY_RUN") or "false").lower() == "true"
COMMANDS_ONLY = (os.getenv("COMMANDS_ONLY") or "false").lower() == "true"
REPRICE_ALL = (os.getenv("REPRICE_ALL") or "false").lower() == "true"
BACKDATE_DAYS = int(os.getenv("BACKDATE_DAYS") or "0")

TG_API = f"https://api.telegram.org/bot{BOT_TOKEN}"
TG_FILE_API = f"https://api.telegram.org/file/bot{BOT_TOKEN}"
HTTP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "pt-PT,pt;q=0.9,en;q=0.8",
}

ARCHIVE_AVAILABLE = True
DETAIL_FETCH_BLOCKED = False
QUOTA: QuotaTracker | None = None

STRATEGY_CONFIG: dict[str, dict[str, Any]] = {
    "aggressive": {
        "offer_pct": 0.12,
        "drop_min_days": 3,
        "drop_max_days": 5,
        "drop_min_favs": 2,
        "drop_pct": 0.15,
        "drop_cooldown": 2,
        "relist_low_fav_min_days": 4,
        "relist_low_fav_max_days": 6,
        "relist_low_fav_max": 2,
        "relist_stale_days": 7,
        "relist_discount_pct": 0.10,
    },
    "balanced": {
        "offer_pct": 0.10,
        "drop_min_days": 4,
        "drop_max_days": 6,
        "drop_min_favs": 3,
        "drop_pct": 0.10,
        "drop_cooldown": 3,
        "relist_low_fav_min_days": 5,
        "relist_low_fav_max_days": 7,
        "relist_low_fav_max": 2,
        "relist_stale_days": 10,
        "relist_discount_pct": 0.05,
    },
    "hold": {
        "offer_pct": 0.08,
        "drop_min_days": 6,
        "drop_max_days": 9,
        "drop_min_favs": 4,
        "drop_pct": 0.08,
        "drop_cooldown": 4,
        "relist_low_fav_min_days": 8,
        "relist_low_fav_max_days": 11,
        "relist_low_fav_max": 2,
        "relist_stale_days": 14,
        "relist_discount_pct": 0.05,
    },
}


def _parse_int_header(headers: Any, key: str) -> int | None:
    try:
        val = headers.get(key)
        return int(val) if val is not None and str(val).strip() != "" else None
    except (ValueError, TypeError):
        return None


# =============================================================================
# 1. PERSISTÊNCIA EM JSON E UTILITÁRIOS DE PREÇO / CALENDÁRIO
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
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        data.setdefault("pinned_sheet_message_id", None)
        return data
    return {
        "last_update_id": 0,
        "next_internal_id": 1,
        "last_sync_at": None,
        "pinned_sheet_message_id": None,
        "items": {},
        "action_log": [],
    }


def save_state(state: dict[str, Any]) -> None:
    state["action_log"] = state.get("action_log", [])[-500:]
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


def round_vinted_price(value: float) -> float:
    if value < 10.0:
        return round(value * 2.0) / 2.0
    return float(round(value))


def snap_to_price_bracket(suggested: float, min_price: float) -> float:
    rounded = round_vinted_price(max(min_price, suggested))
    for bracket in VINTED_PRICE_BRACKETS:
        if bracket < min_price:
            continue
        delta = rounded - bracket
        if 0.0 < delta <= 2.0:
            return bracket
    return rounded


def get_season_context(dt: datetime | None = None) -> str:
    dt = dt or now_utc()
    m = dt.month
    months_pt = {
        1: "Janeiro", 2: "Fevereiro", 3: "Março", 4: "Abril",
        5: "Maio", 6: "Junho", 7: "Julho", 8: "Agosto",
        9: "Setembro", 10: "Outubro", 11: "Novembro", 12: "Dezembro",
    }
    if m in (12, 1):
        season = "Inverno (pico de procura para casacos/malhas; peças de verão com procura baixa)"
    elif m == 2:
        season = "Fim de Inverno (urgente escoar casacos/malhas antes da primavera; usar aggressive em roupa pesada)"
    elif m in (3, 4, 5):
        season = "Primavera (alta procura para meia-estação/calçado; roupa de inverno deve ser liquidada)"
    elif m in (6, 7):
        season = "Verão (pico de procura para roupa leve/calções/vestidos)"
    elif m == 8:
        season = "Fim de Verão (escoar roupa leve rapidamente; começa procura para regresso às aulas/outono)"
    else:
        season = "Outono (alta procura para casacos, blazers, botas e camadas)"
    return f"{months_pt[m]} {dt.year} — {season}"


def get_dynamic_relist_limit(dt: datetime | None = None) -> tuple[int, str]:
    if MAX_RELIST_ENV:
        return int(MAX_RELIST_ENV), "fixo via variável"

    dt = dt or now_utc()
    wd = dt.weekday()
    if wd in (4, 6):
        base, label = 4, "pico (Sex/Dom)"
    elif wd == 5:
        base, label = 3, "fim de semana"
    else:
        base, label = 2, "dia útil"

    is_payday = dt.day >= 25 or dt.day <= 5
    if is_payday:
        base = min(5, base + 1)
        label += " + salários"
    return base, label


def is_peak_day(dt: datetime | None = None) -> bool:
    dt = dt or now_utc()
    return dt.weekday() in (4, 5, 6) or dt.day >= 25 or dt.day <= 5


# =============================================================================
# 2. CLIENTE TELEGRAM (MENSAGENS, ÁLBUNS, FILE_ID, PIN E GETUPDATES)
# =============================================================================
def tg_post(
    method: str,
    payload: dict[str, Any] | None = None,
    files: dict[str, Any] | None = None,
    max_attempts: int = 4,
) -> Any:
    url = f"{TG_API}/{method}"
    req_timeout = 90 if (files and len(files) > 1) else (60 if files else 30)
    last_exc: Exception | None = None

    for attempt in range(1, max(1, max_attempts) + 1):
        try:
            if files:
                resp = requests.post(url, data=payload or {}, files=files, timeout=req_timeout)
            else:
                resp = requests.post(url, json=payload or {}, timeout=req_timeout)
        except (
            requests.exceptions.ConnectionError,
            requests.exceptions.Timeout,
            requests.exceptions.ChunkedEncodingError,
        ) as exc:
            last_exc = exc
            if attempt < max_attempts:
                wait_s = min(10.0, 1.5 * (2 ** (attempt - 1)))
                log.warning(
                    "Telegram %s falhou por rede (tentativa %d/%d: %s); a tentar em %.1fs...",
                    method,
                    attempt,
                    max_attempts,
                    exc,
                    wait_s,
                )
                time.sleep(wait_s)
                continue
            raise

        try:
            data = resp.json()
        except ValueError:
            data = {"ok": False, "description": resp.text[:300]}

        if resp.status_code == 429 and attempt < max_attempts:
            retry_after = int(((data.get("parameters") or {}).get("retry_after")) or 3)
            wait_s = max(1.0, min(30.0, float(retry_after) + 0.5))
            log.warning(
                "Telegram %s em rate-limit HTTP 429 (tentativa %d/%d); a aguardar %.1fs...",
                method,
                attempt,
                max_attempts,
                wait_s,
            )
            time.sleep(wait_s)
            continue

        if resp.status_code in (500, 502, 503, 504) and attempt < max_attempts:
            wait_s = min(10.0, 1.5 * (2 ** (attempt - 1)))
            log.warning(
                "Telegram %s devolveu HTTP %d (tentativa %d/%d); a tentar em %.1fs...",
                method,
                resp.status_code,
                attempt,
                max_attempts,
                wait_s,
            )
            time.sleep(wait_s)
            continue

        if not resp.ok or not data.get("ok"):
            desc = data.get("description") or resp.text[:300]
            code = data.get("error_code") or resp.status_code
            raise RuntimeError(f"Telegram {method} falhou (HTTP {code}): {desc}")

        return data["result"]

    raise RuntimeError(f"Telegram {method} falhou após {max_attempts} tentativas: {last_exc}")


def verify_telegram_access() -> None:
    global ARCHIVE_AVAILABLE

    me = tg_post("getMe")
    bot_user = me.get("username")
    log.info("Bot Telegram autenticado: @%s (id=%s)", bot_user, me.get("id"))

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
        if not DRY_RUN:
            sys.exit(1)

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
            log.warning("Canal de arquivo inacessível (%s).", exc)


def send_message(
    text: str,
    chat_id: int = CHAT_ID,
    reply_markup: dict[str, Any] | None = None,
    disable_preview: bool = True,
    disable_notification: bool = False,
) -> dict[str, Any]:
    if DRY_RUN:
        log.info("[DRY_RUN] sendMessage -> %s", text[:220].replace("\n", " "))
        return {}
    payload: dict[str, Any] = {
        "chat_id": chat_id,
        "text": text[:4096],
        "parse_mode": "HTML",
        "disable_web_page_preview": disable_preview,
        "disable_notification": disable_notification,
    }
    if reply_markup:
        payload["reply_markup"] = reply_markup
    return tg_post("sendMessage", payload)


def send_long_message(lines: list[str], header: str = "") -> None:
    chunk = header
    for line in lines:
        candidate = f"{chunk}\n{line}" if chunk else line
        if len(candidate) > 3800:
            send_message(chunk)
            chunk = line
        else:
            chunk = candidate
    if chunk:
        send_message(chunk)


def edit_message_text(chat_id: int, message_id: int, text: str) -> bool:
    if DRY_RUN:
        return True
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
        return True
    except Exception as exc:
        if "message is not modified" in str(exc).lower():
            return True
        log.debug("Falha em editMessageText (%s): %s", message_id, exc)
        return False


def pin_message_silent(chat_id: int, message_id: int) -> None:
    if DRY_RUN:
        return
    try:
        tg_post(
            "pinChatMessage",
            {
                "chat_id": chat_id,
                "message_id": message_id,
                "disable_notification": True,
            },
        )
    except Exception as exc:
        log.debug("Não foi possível afixar mensagem %s: %s", message_id, exc)


def answer_callback_silent(callback_query_id: str, text: str) -> None:
    if DRY_RUN:
        return
    try:
        tg_post(
            "answerCallbackQuery",
            {"callback_query_id": callback_query_id, "text": text},
        )
    except Exception:
        pass


def normalize_to_jpeg(raw_bytes: bytes, max_dim: int = 2048, quality: int = 90) -> bytes:
    with Image.open(io.BytesIO(raw_bytes)) as img:
        rgb = img.convert("RGB")
        rgb.thumbnail((max_dim, max_dim))
        out = io.BytesIO()
        rgb.save(out, format="JPEG", quality=quality, optimize=True)
        return out.getvalue()


def archive_photos_to_telegram(
    image_urls: list[str], internal_id: str, title: str
) -> list[str]:
    global ARCHIVE_AVAILABLE
    if DRY_RUN or not image_urls or not ARCHIVE_AVAILABLE:
        return []

    file_ids: list[str] = []
    subset = image_urls[:10]
    for idx, url in enumerate(subset, start=1):
        for attempt in range(2):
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
                break
            except Exception as exc:
                msg = str(exc)
                if "429" in msg and attempt == 0:
                    m = re.search(r"retry after (\d+)", msg, re.IGNORECASE)
                    wait_s = min(int(m.group(1)) + 2, 45) if m else 30
                    log.info("Rate limit Telegram (429); a aguardar %ds...", wait_s)
                    time.sleep(wait_s)
                    continue
                log.warning(
                    "Falha ao arquivar foto %d do artigo #%s: %s", idx, internal_id, msg
                )
                if any(
                    k in msg.lower()
                    for k in (
                        "chat not found",
                        "forbidden",
                        "not enough rights",
                        "administrator rights",
                        "kicked",
                    )
                ):
                    ARCHIVE_AVAILABLE = False
                    log.warning(
                        "Arquivo de fotos desativado para o resto desta execução devido a erro de permissões/acesso."
                    )
                    return file_ids
                break
    return file_ids


def download_photo_from_telegram(file_id: str) -> bytes | None:
    try:
        info = tg_post("getFile", {"file_id": file_id})
        file_path = info["file_path"]
        last_exc: Exception | None = None
        for attempt in range(1, 4):
            try:
                resp = requests.get(f"{TG_FILE_API}/{file_path}", timeout=30)
                resp.raise_for_status()
                return resp.content
            except (
                requests.exceptions.ConnectionError,
                requests.exceptions.Timeout,
                requests.exceptions.ChunkedEncodingError,
            ) as exc:
                last_exc = exc
                if attempt < 3:
                    time.sleep(1.5 * attempt)
                    continue
                raise
        raise RuntimeError(f"Download falhou: {last_exc}")
    except Exception as exc:
        log.warning("Falha ao descarregar file_id %s: %s", file_id[:12], exc)
        return None


def send_processed_album(images_bytes: list[bytes], chat_id: int = CHAT_ID) -> bool:
    if DRY_RUN or not images_bytes:
        return True
    batch = images_bytes[:10]
    if len(batch) == 1:
        try:
            tg_post(
                "sendPhoto",
                payload={"chat_id": str(chat_id)},
                files={"photo": ("relist_01.jpg", batch[0], "image/jpeg")},
            )
            return True
        except Exception as exc:
            log.warning("sendPhoto falhou após retries: %s", exc)
            return False

    media = []
    files: dict[str, Any] = {}
    for idx, content in enumerate(batch, start=1):
        key = f"photo_{idx}"
        media.append({"type": "photo", "media": f"attach://{key}"})
        files[key] = (f"relist_{idx:02d}.jpg", content, "image/jpeg")
    try:
        tg_post(
            "sendMediaGroup",
            payload={"chat_id": str(chat_id), "media": json.dumps(media)},
            files=files,
        )
        return True
    except Exception as exc:
        log.warning(
            "sendMediaGroup (%d fotos) falhou após retries (%s); a enviar fotos individualmente...",
            len(batch),
            exc,
        )
        sent_ok = 0
        for idx, content in enumerate(batch, start=1):
            try:
                tg_post(
                    "sendPhoto",
                    payload={"chat_id": str(chat_id)},
                    files={"photo": (f"relist_{idx:02d}.jpg", content, "image/jpeg")},
                    max_attempts=3,
                )
                sent_ok += 1
            except Exception as single_exc:
                log.warning("Fallback sendPhoto (%d/%d) falhou: %s", idx, len(batch), single_exc)
        return sent_ok > 0


# =============================================================================
# 3. CLIENTE IA MULTIMODAL (GEMINI → GROQ → OPENROUTER) + TELEMETRIA DE QUOTAS
# =============================================================================
_GEMINI_MODELS_CACHE: list[str] | None = None
_EXHAUSTED_GEMINI_MODELS: set[str] = set()
_GROQ_MODELS_CACHE: list[str] | None = None


def extract_json_payload(raw_text: str) -> Any:
    cleaned = raw_text.strip()
    fence = re.search(r"```(?:json)?\s*([\s\S]*?)```", cleaned)
    if fence:
        cleaned = fence.group(1).strip()
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        start_obj, end_obj = cleaned.find("{"), cleaned.rfind("}")
        start_arr, end_arr = cleaned.find("["), cleaned.rfind("]")
        candidates = []
        if start_obj != -1 and end_obj > start_obj:
            candidates.append(cleaned[start_obj : end_obj + 1])
        if start_arr != -1 and end_arr > start_arr:
            candidates.append(cleaned[start_arr : end_arr + 1])
        for cand in sorted(candidates, key=len, reverse=True):
            try:
                return json.loads(cand)
            except json.JSONDecodeError:
                continue
        raise ValueError(f"JSON inválido devolvido pela IA: {raw_text[:250]}")


def discover_gemini_models() -> list[str]:
    global _GEMINI_MODELS_CACHE
    if AI_GEMINI_MODEL:
        return [AI_GEMINI_MODEL]
    if _GEMINI_MODELS_CACHE is not None:
        return _GEMINI_MODELS_CACHE

    url = "https://generativelanguage.googleapis.com/v1beta/models"
    resp = requests.get(url, headers={"x-goog-api-key": GEMINI_API_KEY}, timeout=20)
    resp.raise_for_status()
    models = resp.json().get("models", [])
    candidates: list[str] = []

    for m in models:
        name = m.get("name", "").replace("models/", "")
        methods = m.get("supportedGenerationMethods", [])
        if "generateContent" not in methods:
            continue
        low = name.lower()
        if any(
            bad in low
            for bad in (
                "tts", "image", "audio", "embedding", "veo", "aqa",
                "omni", "robotics", "computer", "latest", "exp", "thinking",
            )
        ):
            continue
        if ("gemini" in low and "flash" in low) or ("gemma-4" in low):
            candidates.append(name)

    def score_model(name: str) -> tuple[int, int, str]:
        low = name.lower()
        is_lite = 2 if "flash-lite" in low else (1 if "flash" in low else 0)
        is_stable = 0 if "preview" in low else 1
        return (is_lite, is_stable, name)

    candidates.sort(key=score_model, reverse=True)
    ordered = candidates[:4] or ["gemini-2.5-flash-lite", "gemini-2.5-flash"]
    _GEMINI_MODELS_CACHE = ordered
    log.info("Pool Gemini selecionado: %s", ordered)
    return ordered


def call_gemini(prompt: str, images_bytes: list[bytes] | None = None) -> str:
    available = [m for m in discover_gemini_models() if m not in _EXHAUSTED_GEMINI_MODELS]
    if not available:
        raise RuntimeError("Todos os modelos Gemini atingiram quota (429) nesta execução.")

    last_exc: Exception | None = None
    parts_payload: list[dict[str, Any]] = [{"text": prompt}]
    if images_bytes:
        for img_b in images_bytes[:2]:
            small = normalize_to_jpeg(img_b, max_dim=768, quality=80)
            parts_payload.append(
                {
                    "inline_data": {
                        "mime_type": "image/jpeg",
                        "data": base64.b64encode(small).decode("ascii"),
                    }
                }
            )

    req_timeout = 45 if images_bytes else 60
    for model in available:
        try:
            log.info("A consultar Gemini (%s%s)...", model, " + visão" if images_bytes else "")
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
            payload = {
                "contents": [{"parts": parts_payload}],
                "generationConfig": {
                    "temperature": 0.25,
                    "responseMimeType": "application/json",
                },
            }
            resp = requests.post(
                url,
                headers={"x-goog-api-key": GEMINI_API_KEY, "Content-Type": "application/json"},
                json=payload,
                timeout=req_timeout,
            )
            if resp.status_code == 429:
                _EXHAUSTED_GEMINI_MODELS.add(model)
                if QUOTA:
                    QUOTA.record_ai("gemini", model, ok=False, is_429=True)
                log.warning("Gemini (%s) em 429 — retirado da rotação nesta execução.", model)
                continue
            resp.raise_for_status()
            data = resp.json()
            tokens = int((data.get("usageMetadata") or {}).get("totalTokenCount") or 0)
            if QUOTA:
                QUOTA.record_ai("gemini", model, ok=True, tokens=tokens)
            parts = data["candidates"][0]["content"]["parts"]
            return "".join(p.get("text", "") for p in parts)
        except Exception as exc:
            last_exc = exc
            if QUOTA:
                QUOTA.record_ai("gemini", model, ok=False, is_429=("429" in str(exc)))
            log.warning("Gemini (%s) falhou: %s", model, exc)
    raise RuntimeError(f"Todos os modelos Gemini falharam: {last_exc}")


def get_groq_models() -> list[str]:
    global _GROQ_MODELS_CACHE
    if _GROQ_MODELS_CACHE is not None:
        return _GROQ_MODELS_CACHE
    resp = requests.get(
        "https://api.groq.com/openai/v1/models",
        headers={"Authorization": f"Bearer {GROQ_API_KEY}"},
        timeout=20,
    )
    resp.raise_for_status()
    _GROQ_MODELS_CACHE = [m["id"] for m in resp.json().get("data", []) if m.get("active", True)]
    return _GROQ_MODELS_CACHE


def discover_groq_model(vision: bool = False) -> str | None:
    if not vision and AI_GROQ_MODEL:
        return AI_GROQ_MODEL
    ids = get_groq_models()
    if vision:
        v_matches = [
            i
            for i in ids
            if any(k in i.lower() for k in ("llama-4", "scout", "maverick", "vision", "vl"))
            and not any(b in i.lower() for b in ("whisper", "guard", "tts", "audio"))
        ]
        if v_matches:
            v_matches.sort(reverse=True)
            return v_matches[0]
        return None

    for pref in ("qwen", "llama-3.3-70b", "llama-3.1-70b", "llama"):
        matches = [
            i
            for i in ids
            if pref in i.lower()
            and not any(b in i.lower() for b in ("whisper", "guard", "tts", "vision", "audio"))
        ]
        if matches:
            matches.sort(reverse=True)
            return matches[0]
    return "llama-3.3-70b-versatile"


def call_groq(prompt: str, images_bytes: list[bytes] | None = None) -> str:
    model = discover_groq_model(vision=bool(images_bytes))
    if not model:
        raise RuntimeError("Sem modelo de visão ativo na Groq.")
    log.info("A consultar Groq (%s%s)...", model, " + visão" if images_bytes else "")

    if images_bytes:
        user_content: Any = [{"type": "text", "text": prompt}]
        for img_b in images_bytes[:2]:
            small = normalize_to_jpeg(img_b, max_dim=768, quality=80)
            b64 = base64.b64encode(small).decode("ascii")
            user_content.append(
                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}}
            )
    else:
        user_content = prompt

    body: dict[str, Any] = {
        "model": model,
        "temperature": 0.25,
        "messages": [
            {
                "role": "system",
                "content": "És um especialista em revenda na Vinted (Portugal/Espanha/França). Respondes apenas em JSON válido.",
            },
            {"role": "user", "content": user_content},
        ],
    }
    if not images_bytes:
        body["response_format"] = {"type": "json_object"}

    resp = requests.post(
        "https://api.groq.com/openai/v1/chat/completions",
        headers={
            "Authorization": f"Bearer {GROQ_API_KEY}",
            "Content-Type": "application/json",
        },
        json=body,
        timeout=60,
    )
    rpd_rem = _parse_int_header(resp.headers, "x-ratelimit-remaining-requests")
    rpd_lim = _parse_int_header(resp.headers, "x-ratelimit-limit-requests")
    if resp.status_code == 429:
        if QUOTA:
            QUOTA.record_ai("groq", model, ok=False, is_429=True, rpd_remaining=rpd_rem, rpd_limit=rpd_lim)
        resp.raise_for_status()
    if not resp.ok:
        if QUOTA:
            QUOTA.record_ai("groq", model, ok=False, rpd_remaining=rpd_rem, rpd_limit=rpd_lim)
        resp.raise_for_status()

    data = resp.json()
    tokens = int((data.get("usage") or {}).get("total_tokens") or 0)
    if QUOTA:
        QUOTA.record_ai("groq", model, ok=True, tokens=tokens, rpd_remaining=rpd_rem, rpd_limit=rpd_lim)
    return data["choices"][0]["message"]["content"]


def call_openrouter(prompt: str, images_bytes: list[bytes] | None = None) -> str:
    model = "openrouter/free"
    log.info("A consultar OpenRouter (%s%s)...", model, " + visão" if images_bytes else "")
    if images_bytes:
        user_content: Any = [{"type": "text", "text": prompt}]
        for img_b in images_bytes[:2]:
            small = normalize_to_jpeg(img_b, max_dim=768, quality=80)
            b64 = base64.b64encode(small).decode("ascii")
            user_content.append(
                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}}
            )
    else:
        user_content = prompt

    resp = requests.post(
        "https://openrouter.ai/api/v1/chat/completions",
        headers={
            "Authorization": f"Bearer {OPENROUTER_API_KEY}",
            "Content-Type": "application/json",
        },
        json={
            "model": model,
            "temperature": 0.25,
            "messages": [
                {
                    "role": "system",
                    "content": "És um especialista em revenda na Vinted. Respondes apenas em JSON válido sem texto adicional.",
                },
                {"role": "user", "content": user_content},
            ],
        },
        timeout=60,
    )
    if resp.status_code == 429:
        if QUOTA:
            QUOTA.record_ai("openrouter", model, ok=False, is_429=True)
        resp.raise_for_status()
    if not resp.ok:
        if QUOTA:
            QUOTA.record_ai("openrouter", model, ok=False)
        resp.raise_for_status()

    data = resp.json()
    tokens = int((data.get("usage") or {}).get("total_tokens") or 0)
    if QUOTA:
        QUOTA.record_ai("openrouter", model, ok=True, tokens=tokens)
    return data["choices"][0]["message"]["content"]


def invoke_ai_json(
    prompt: str, images_bytes: list[bytes] | None = None
) -> tuple[Any | None, str]:
    providers = []
    if GEMINI_API_KEY:
        providers.append(("gemini", call_gemini))
    if GROQ_API_KEY:
        providers.append(("groq", call_groq))
    if OPENROUTER_API_KEY:
        providers.append(("openrouter", call_openrouter))

    for pname, fn in providers:
        try:
            raw = fn(prompt, images_bytes=images_bytes)
            return extract_json_payload(raw), pname
        except Exception as exc:
            log.warning("Fornecedor IA '%s' falhou: %s", pname, exc)
    return None, "fallback"


_BUNDLE_TITLE_KEYWORD_RE = re.compile(
    r"\b(?:lotes?|packs?|kits?|bundles?|lot)\b|\bconjunto\s+de\s+\d+\b",
    re.IGNORECASE,
)
_BUNDLE_MULTI_ITEM_RE = re.compile(
    r"\b(?:[2-9]|[1-9]\d)\s*(?:artigos|pares|blazers|camisas|camisolas|cal[çc]as|"
    r"polos|t[\s-]?shirts|tshirts|sweats|sweatshirts|casacos|sapatos|botas|botins|"
    r"sapatilhas|vestidos|saias|cal[çc][õo]es|malhas|tops|blusas)\b",
    re.IGNORECASE,
)
_BUNDLE_PIECES_RE = re.compile(r"\b(?:[2-9]|[1-9]\d)\s*pe[çc]as\b", re.IGNORECASE)
_SINGLE_SET_EXEMPT_RE = re.compile(
    r"\b(?:fato|terno|pijama|pyjama|biqu[íi]ni|bikini|fato\s+de\s+treino|tracksuit)\b",
    re.IGNORECASE,
)
_BUNDLE_DESC_RE = re.compile(
    r"\blote\s+(?:de|composto|com)\b|"
    r"\b(?:pack|kit|bundle)\s+(?:de|com)\s+\d+\b|"
    r"\bcomposto\s+por\s*:\s*(?:\r?\n)?\s*[-•*]|"
    r"\binclui\s+(?:[2-9]|[1-9]\d)\s*(?:pe[çc]as|artigos|pares)\b",
    re.IGNORECASE,
)


def _pl(n: int, singular: str, plural: str) -> str:
    return f"{n} {singular if n == 1 else plural}"


def is_bundle_item(item: dict[str, Any]) -> bool:
    """Deteta se um anúncio já representa um lote/pack de múltiplos artigos."""
    if item.get("is_bundle") is True:
        return True
    title = str(item.get("title") or "").strip()
    desc = str(item.get("description") or "").strip()

    if _BUNDLE_TITLE_KEYWORD_RE.search(title):
        return True
    if _BUNDLE_MULTI_ITEM_RE.search(title):
        return True
    if _BUNDLE_PIECES_RE.search(title) and not _SINGLE_SET_EXEMPT_RE.search(title):
        return True
    if desc and _BUNDLE_DESC_RE.search(desc):
        return True
    return False


def _validate_seo_title(candidate: str, item: dict[str, Any], bundle_flag: bool) -> str:
    """Valida o título SEO devolvido pela IA para evitar perda de contexto em lotes."""
    clean = re.sub(r"\s+", " ", (candidate or "").strip())
    if not clean:
        return ""
    if len(clean) > 65:
        cut = clean[:65].rsplit(" ", 1)[0].strip()
        clean = cut if len(cut) >= 25 else clean[:65].strip()

    if bundle_flag:
        if not _BUNDLE_TITLE_KEYWORD_RE.search(clean) and not _BUNDLE_MULTI_ITEM_RE.search(clean):
            log.info(
                "Título SEO rejeitado para lote #%s (%r): perdeu indicador de lote.",
                item.get("internal_id"),
                clean,
            )
            return ""
        # Evita injeção de cor única da ficha Vinted (ex.: "Vermelho") num lote multicor
        raw_color = str(item.get("color") or "").strip().lower()
        orig_text = f"{item.get('title') or ''} {item.get('description') or ''}".lower()
        if raw_color and not any(k in raw_color for k in ("multi", "várias", "varias")):
            color_tokens = [t for t in re.findall(r"[a-zà-ÿ]+", raw_color) if len(t) >= 4]
            if color_tokens:
                stem = color_tokens[0][: max(4, len(color_tokens[0]) - 1)]
                if stem not in orig_text and re.search(rf"\b{re.escape(stem)}[a-zà-ÿ]*\b", clean.lower()):
                    log.info(
                        "Título SEO rejeitado para lote #%s (%r): forçou cor única (%r) ausente do anúncio.",
                        item.get("internal_id"),
                        clean,
                        raw_color,
                    )
                    return ""

    return clean


# =============================================================================
# 4. AUDITORIA VISUAL + LEITURA DE ETIQUETAS (VISÃO IA)
# =============================================================================
def audit_item_vision(item: dict[str, Any]) -> bool:
    if item.get("vision_audit") is not None:
        return False
    file_ids = item.get("photo_file_ids") or []
    if not file_ids:
        return False

    imgs: list[bytes] = []
    for fid in file_ids[:2]:
        b = download_photo_from_telegram(fid)
        if b:
            imgs.append(b)
    if not imgs:
        return False

    bundle_hint = ""
    if is_bundle_item(item):
        bundle_hint = (
            "NOTA: Este anúncio já é um LOTE com múltiplas peças/modelos. Se as fotos mostrarem cores diferentes, "
            'devolve "Multicolor" em detected_color (NUNCA apenas a cor da primeira foto) e uma categoria geral em detected_category.\n'
        )

    prompt = (
        "Analisa estas fotos (Foto 1 = capa atual; Foto 2 = segunda foto, se existir) de um artigo à venda na Vinted.\n"
        f"Título atual: {item.get('title')!r}\n"
        f"Dados já conhecidos: marca={item.get('brand')!r}, tamanho={item.get('size')!r}, cor={item.get('color')!r}\n"
        f"{bundle_hint}\n"
        "Devolve APENAS JSON válido:\n"
        "{\n"
        '  "detected_brand": "marca lida na etiqueta/logótipo ou string vazia se não for clara",\n'
        '  "detected_size": "tamanho lido na etiqueta ou string vazia",\n'
        '  "detected_color": "cor principal em português (ex.: Rosa velho, Azul marinho, Multicolor) ou vazio",\n'
        '  "detected_category": "tipo de peça específico em português (ex.: Blazer estruturado, Sapatilhas) ou vazio",\n'
        '  "cover_quality": "good ou improve",\n'
        '  "cover_tip": "se improve, 1 conselho concreto e curto (máx. 14 palavras, ex.: retirar tomada do fundo / usar luz natural); se good, vazio",\n'
        '  "better_cover_photo": 1 ou 2 (2 apenas se a Foto 1 mostrar as costas/etiqueta e a Foto 2 mostrar claramente a frente da peça)\n'
        "}\n"
        "Não inventes marca nem tamanho se não estiverem legíveis."
    )

    parsed, pname = invoke_ai_json(prompt, images_bytes=imgs)
    if not isinstance(parsed, dict):
        return False

    brand = str(parsed.get("detected_brand") or "").strip()
    size = str(parsed.get("detected_size") or "").strip()
    color = str(parsed.get("detected_color") or "").strip()
    category = str(parsed.get("detected_category") or "").strip()
    quality = str(parsed.get("cover_quality") or "good").lower().strip()
    tip = str(parsed.get("cover_tip") or "").strip()[:140]
    try:
        better_idx = int(parsed.get("better_cover_photo") or 1)
    except (ValueError, TypeError):
        better_idx = 1
    if better_idx not in (1, 2) or len(imgs) < 2:
        better_idx = 1

    if brand and not item.get("brand"):
        item["brand"] = brand
    if size and not item.get("size"):
        item["size"] = size
    if color and not item.get("color"):
        item["color"] = color
    if category and not item.get("category"):
        item["category"] = category

    item["vision_audit"] = {
        "source": pname,
        "quality": quality if quality in ("good", "improve") else "good",
        "tip": tip,
        "better_cover_photo": better_idx,
        "audited_at": iso_now(),
    }
    log.info(
        "Auditoria visual (%s) #%s: marca=%r | cor=%r | capa=%s | melhor_foto=%d",
        pname,
        item.get("internal_id"),
        item.get("brand"),
        item.get("color"),
        quality,
        better_idx,
    )
    return True


def run_vision_audits(state: dict[str, Any]) -> int:
    if DRY_RUN:
        return 0
    pending = [
        it
        for it in state["items"].values()
        if it["status"] == "ACTIVE"
        and it.get("vision_audit") is None
        and it.get("photo_file_ids")
    ]
    pending.sort(
        key=lambda x: (
            0 if not x.get("brand") else 1,
            int(x.get("favourites", 0)),
            -float(x.get("current_price", 0)),
        )
    )
    done = 0
    for it in pending[:MAX_VISION_AUDITS_PER_RUN]:
        if done > 0 and AI_PACE_SECONDS > 0:
            time.sleep(AI_PACE_SECONDS)
        if audit_item_vision(it):
            done += 1
    return done


# =============================================================================
# 5. PRECIFICAÇÃO IA, LOTES IA E BENCHMARK CIRÚRGICO DE MERCADO
# =============================================================================
def apply_price_guardrails(
    initial_price: float,
    current_price: float,
    raw_min: float,
    max_discount_pct: float = MAX_AI_DISCOUNT_PCT,
) -> float:
    floor_by_pct = initial_price * (1.0 - max_discount_pct)
    hard_floor = max(ABSOLUTE_MIN_FLOOR, floor_by_pct)
    if current_price <= ABSOLUTE_MIN_FLOOR:
        return round_vinted_price(current_price)
    clamped = max(hard_floor, min(current_price, raw_min))
    return round_vinted_price(clamped)


def deterministic_fallback_pricing(item: dict[str, Any]) -> dict[str, Any]:
    price = float(item["current_price"])
    initial = float(item.get("initial_price") or price)
    if price <= 10.0:
        ratio, strategy, reason = 0.65, "aggressive", "Artigo de baixo valor; escoamento rápido."
    elif price <= 25.0:
        ratio, strategy, reason = 0.72, "balanced", "Faixa média; equilíbrio entre margem e liquidez."
    else:
        ratio, strategy, reason = 0.78, "hold", "Artigo de valor elevado; proteger margem."
    min_p = apply_price_guardrails(initial, price, price * ratio)
    return {
        "min_price": min_p,
        "strategy": strategy,
        "reason": reason,
        "source": "fallback",
    }


def ai_price_items(state: dict[str, Any], target_ids: list[str]) -> list[str]:
    if not target_ids:
        return []

    items_map = state["items"]
    season_ctx = get_season_context()
    payload_items = []
    for iid in target_ids:
        it = items_map[iid]
        payload_items.append(
            {
                "id": iid,
                "title": it["title"],
                "brand": it.get("brand") or "",
                "size": it.get("size") or "",
                "condition": it.get("condition") or "",
                "color": it.get("color") or "",
                "category": it.get("category") or "",
                "description": (it.get("description") or "")[:300],
                "current_price_eur": float(it["current_price"]),
                "initial_price_eur": float(it.get("initial_price") or it["current_price"]),
                "favourites": int(it.get("favourites", 0)),
            }
        )

    ai_decisions: dict[str, dict[str, Any]] = {}
    provider_used = "fallback"

    for start in range(0, len(payload_items), 25):
        batch = payload_items[start : start + 25]
        batch_prompt = (
            "Analisa estes artigos de um armário na Vinted (mercados PT/ES/FR/IT/BE/NL) cujo objetivo é "
            "despachar stock o mais rápido possível ao melhor preço possível.\n"
            f"Contexto sazonal atual: {season_ctx}.\n\n"
            "Para CADA artigo, define:\n"
            "1. `min_price`: preço mínimo aceitável em EUR (número). Regras de mercado:\n"
            "   - Fast-fashion/básicos/baixo valor (<=12€) ou fim de estação: mais agressivo (-30% a -45%, chão >=2€).\n"
            "   - Marcas intermédias, calçado ou casacos na estação certa (13€ a 35€): equilibrado (-20% a -35%).\n"
            "   - Artigos novos com etiqueta, eletrónica, marcas gama alta (>35€) ou muitos favoritos: conservador (-15% a -25%).\n"
            f"   - Nunca baixar mais de {int(MAX_AI_DISCOUNT_PCT * 100)}% do preço inicial nem abaixo de {ABSOLUTE_MIN_FLOOR:.0f}€.\n"
            "2. `strategy`: exatamente um de `aggressive`, `balanced`, `hold` (considera a sazonalidade).\n"
            "3. `reason`: explicação objetiva em português de Portugal com máximo de 12 palavras.\n\n"
            "Devolve EXCLUSIVAMENTE um objeto JSON no formato:\n"
            '{"decisions": [{"id": "1", "min_price": 12, "strategy": "balanced", "reason": "..."}]}\n\n'
            f"Artigos:\n{json.dumps(batch, ensure_ascii=False)}"
        )
        parsed, pname = invoke_ai_json(batch_prompt)
        if parsed is not None:
            dec_list = parsed.get("decisions") if isinstance(parsed, dict) else parsed
            if isinstance(dec_list, list):
                for entry in dec_list:
                    eid = str(entry.get("id", "")).strip()
                    if eid in items_map:
                        ai_decisions[eid] = entry
                provider_used = pname
                log.info("IA (%s) avaliou lote de preços com %d decisões.", pname, len(dec_list))

    priced_ids: list[str] = []
    for iid in target_ids:
        it = items_map[iid]
        curr = float(it["current_price"])
        init_p = float(it.get("initial_price") or curr)
        dec = ai_decisions.get(iid)

        if dec and dec.get("min_price") is not None:
            try:
                raw_min = float(str(dec["min_price"]).replace(",", "."))
                strategy = str(dec.get("strategy", "balanced")).lower().strip()
                if strategy not in STRATEGY_CONFIG:
                    strategy = "balanced"
                reason = str(dec.get("reason") or "").strip()[:120]
                final_min = apply_price_guardrails(init_p, curr, raw_min)
                source = provider_used
            except Exception:
                fb = deterministic_fallback_pricing(it)
                final_min, strategy, reason, source = (
                    fb["min_price"],
                    fb["strategy"],
                    fb["reason"],
                    fb["source"],
                )
        else:
            fb = deterministic_fallback_pricing(it)
            final_min, strategy, reason, source = (
                fb["min_price"],
                fb["strategy"],
                fb["reason"],
                fb["source"],
            )

        it["min_price"] = final_min
        it["min_price_source"] = source
        it["strategy"] = strategy
        it["ai_reason"] = reason
        it["updated_at"] = iso_now()
        record_log(
            state,
            iid,
            "AI_PRICE",
            curr,
            final_min,
            f"{source} | {strategy} | {reason}",
        )
        priced_ids.append(iid)

    return priced_ids


def build_comp_search_query(item: dict[str, Any]) -> str:
    parts = []
    brand = (item.get("brand") or "").strip()
    title = (item.get("title") or "").strip()
    if brand and brand.lower() not in title.lower():
        parts.append(brand)
    words = [w for w in re.findall(r"[A-Za-zÀ-ÿ0-9]+", title) if len(w) >= 3]
    parts.extend(words[:4])
    return " ".join(parts[:5]).strip()


def fetch_market_comps_apify(search_query: str) -> list[float]:
    if not search_query:
        return []
    search_url = f"https://www.vinted.pt/catalog?search_text={quote_plus(search_query)}&order=relevance"
    endpoint = f"https://api.apify.com/v2/acts/{APIFY_ACTOR_ID}/run-sync-get-dataset-items"
    actor_input = {
        "urls": [search_url],
        "startUrls": [{"url": search_url}],
        "searchUrls": [search_url],
        "maxItems": 30,
    }
    resp = requests.post(
        endpoint,
        params={"token": APIFY_TOKEN, "clean": "true"},
        json=actor_input,
        timeout=120,
    )
    resp.raise_for_status()
    raw = resp.json()
    if not isinstance(raw, list):
        if QUOTA:
            QUOTA.record_apify(0)
        return []
    if QUOTA:
        QUOTA.record_apify(len(raw))
    prices: list[float] = []
    for r in raw:
        p = parse_price(r.get("price") or r.get("price_numeric") or r.get("total_item_price"))
        if p > 0:
            prices.append(p)
    return prices


def benchmark_stagnant_items(state: dict[str, Any]) -> list[dict[str, Any]]:
    if DRY_RUN or MAX_BENCHMARKS_PER_DAY <= 0:
        return []

    now = now_utc()
    eligible: list[dict[str, Any]] = []
    for it in state["items"].values():
        if it["status"] != "ACTIVE" or it.get("min_price") is None:
            continue
        if it.get("min_price_source") == "manual":
            continue
        price = float(it["current_price"])
        if price < 15.0 or int(it.get("favourites", 0)) > 1:
            continue
        listed_dt = parse_iso(it.get("listed_at")) or now
        if (now - listed_dt).days < 10:
            continue
        last_bm = parse_iso((it.get("market_benchmark") or {}).get("checked_at"))
        if last_bm and (now - last_bm).days < 14:
            continue
        eligible.append(it)

    if not eligible:
        return []

    eligible.sort(key=lambda x: (-float(x["current_price"]), x["listed_at"]))
    results: list[dict[str, Any]] = []

    for it in eligible[:MAX_BENCHMARKS_PER_DAY]:
        query = build_comp_search_query(it)
        curr = float(it["current_price"])
        init_p = float(it.get("initial_price") or curr)
        try:
            raw_prices = fetch_market_comps_apify(query)
        except Exception as exc:
            log.warning("Benchmark Apify falhou para #%s (%r): %s", it["internal_id"], query, exc)
            continue

        filtered = sorted(p for p in raw_prices if curr * 0.20 <= p <= curr * 3.0)
        if len(filtered) < 5:
            log.info("Benchmark #%s (%r): poucos comparáveis (%d).", it["internal_id"], query, len(filtered))
            it["market_benchmark"] = {
                "query": query,
                "count": len(filtered),
                "median": None,
                "p25": None,
                "checked_at": iso_now(),
            }
            continue

        median_p = round_vinted_price(statistics.median(filtered))
        p25_p = round_vinted_price(filtered[max(0, len(filtered) // 4)])

        it["market_benchmark"] = {
            "query": query,
            "count": len(filtered),
            "median": median_p,
            "p25": p25_p,
            "checked_at": iso_now(),
        }

        old_min = float(it["min_price"])
        adjusted = False
        if curr > median_p * 1.15 and p25_p < old_min:
            new_min = apply_price_guardrails(
                init_p, curr, p25_p, max_discount_pct=MAX_BENCHMARK_DISCOUNT_PCT
            )
            if new_min < old_min:
                it["min_price"] = new_min
                it["min_price_source"] = "market_benchmark"
                it["strategy"] = "aggressive"
                it["ai_reason"] = f"Acima do mercado (mediana real {median_p:.0f} € em {len(filtered)} anúncios)."
                record_log(
                    state,
                    it["internal_id"],
                    "BENCHMARK_ADJUST",
                    old_min,
                    new_min,
                    f"query={query} | median={median_p} | p25={p25_p}",
                )
                adjusted = True

        log.info(
            "Benchmark #%s (%r): n=%d | mediana=%.2f € | P25=%.2f € | ajustado=%s",
            it["internal_id"],
            query,
            len(filtered),
            median_p,
            p25_p,
            adjusted,
        )
        results.append(
            {
                "internal_id": it["internal_id"],
                "title": it["title"],
                "current_price": curr,
                "median": median_p,
                "p25": p25_p,
                "count": len(filtered),
                "adjusted": adjusted,
                "new_min": float(it["min_price"]),
            }
        )

    return results


def ai_plan_bundles(state: dict[str, Any], force_all_active: bool = False) -> list[dict[str, Any]]:
    now = now_utc()
    candidates: list[dict[str, Any]] = []
    skipped_existing_bundles = 0

    for internal_id, item in state["items"].items():
        if item["status"] not in ("ACTIVE", "BUNDLE"):
            continue
        if item["status"] == "ACTIVE" and item.get("min_price") is None:
            continue
        if is_bundle_item(item):
            skipped_existing_bundles += 1
            continue

        listed_dt = parse_iso(item.get("listed_at")) or now
        days_active = (now - listed_dt).days
        price = float(item["current_price"])
        min_p = float(item.get("min_price") or price)
        favs = int(item.get("favourites", 0))
        cycles = int(item.get("cycle_count", 0))

        is_eligible = (
            force_all_active
            or item["status"] == "BUNDLE"
            or price <= 10.0
            or (price <= min_p and cycles >= 1)
            or (days_active >= 7 and favs <= 2)
            or days_active >= 14
        )
        if not is_eligible:
            continue

        candidates.append(
            {
                "id": internal_id,
                "title": item["title"],
                "brand": item.get("brand") or "",
                "size": item.get("size") or "",
                "category": item.get("category") or "",
                "condition": item.get("condition") or "",
                "color": item.get("color") or "",
                "price_eur": price,
                "min_price_eur": min_p,
                "days_active": days_active,
                "favourites": favs,
                "cycle_count": cycles,
            }
        )

    if skipped_existing_bundles:
        log.info(
            "Excluído(s) %d artigo(s) que já são lotes da avaliação de novos lotes.",
            skipped_existing_bundles,
        )

    if len(candidates) < 2:
        log.info("Menos de 2 artigos elegíveis para avaliação de lotes (%d).", len(candidates))
        return []

    prompt = (
        "És um gestor de vendas na Vinted Portugal. Analisa estes artigos parados ou de baixo valor e decide "
        "EXATAMENTE quais artigos devem sair de venda individual e ser agrupados em cada lote (2 a 5 peças por lote).\n\n"
        "REGRAS RÍGIDAS:\n"
        "0. NUNCA agrupes anúncios que já sejam lotes, packs, kits ou conjuntos de várias peças — apenas artigos individuais.\n"
        "1. Só cria um lote quando as peças forem REALMENTE compatíveis para o mesmo comprador "
        "(ex.: mesmo género/utilizador — mulher, homem, criança/bebé — e tamanhos compatíveis ou mesma categoria/estação).\n"
        "2. NUNCA mistures peças incompatíveis (ex.: roupa de bebé com roupa de adulto, ou tamanho XS com XL) só para fazer número.\n"
        "3. Prioriza peças <= 10€ (onde portes + taxa de proteção travam a venda individual) ou peças com 0–2 favoritos há vários dias.\n"
        "4. Não incluas peças com boa procura individual (muitos favoritos) ou valor elevado (> 25€) salvo se formarem um conjunto óbvio.\n"
        "5. Cada artigo só pode pertencer a UM lote. Se NÃO houver nenhuma combinação comercialmente lógica, devolve `{\"bundles\": []}`.\n"
        f"6. Sugere no máximo {MAX_BUNDLES_PER_DAY} lote(s) hoje (ordena da combinação mais forte para a mais fraca).\n"
        "7. Preço do lote: desconto atrativo de 20% a 35% sobre a soma dos preços individuais.\n"
        "8. Título SEO (sem emojis, máx. 65 caracteres) e Descrição pronta a colar em português de Portugal "
        "que liste explicitamente cada artigo incluído no lote (em pontos `- ...`), sem inventar factos.\n\n"
        "Devolve APENAS JSON válido no formato:\n"
        '{"bundles": [{"item_ids": ["3", "7"], "suggested_price": 15, '
        '"title": "Lote 2 ... Tamanho M", "description": "Lote composto por:\\n- ...\\n- ...", '
        '"reason": "Motivo curto (máx 15 palavras)"}]}\n\n'
        f"Artigos elegíveis:\n{json.dumps(candidates, ensure_ascii=False)}"
    )

    parsed, pname = invoke_ai_json(prompt)
    if not isinstance(parsed, dict) or not isinstance(parsed.get("bundles"), list):
        log.info("IA não devolveu sugestões de lotes válidas.")
        return []

    items_map = state["items"]
    eligible_ids = {c["id"] for c in candidates}
    used_ids: set[str] = set()
    proposals: list[dict[str, Any]] = []

    for raw_b in parsed["bundles"]:
        if len(proposals) >= MAX_BUNDLES_PER_DAY:
            break
        raw_ids = raw_b.get("item_ids")
        if not isinstance(raw_ids, list):
            continue
        clean_ids = []
        for x in raw_ids:
            sid = str(x).lstrip("#").strip()
            if (
                sid in eligible_ids
                and sid not in used_ids
                and sid not in clean_ids
                and not is_bundle_item(items_map[sid])
            ):
                clean_ids.append(sid)
        clean_ids = clean_ids[:5]
        if len(clean_ids) < 2:
            continue

        bundle_items = [items_map[i] for i in clean_ids]
        sum_current = sum(float(it["current_price"]) for it in bundle_items)
        sum_min = sum(float(it.get("min_price") or it["current_price"]) for it in bundle_items)

        try:
            ai_price = float(str(raw_b.get("suggested_price", 0)).replace(",", "."))
        except ValueError:
            ai_price = sum_current * 0.75

        hard_min = max(3.0, sum_min * 0.75)
        hard_max = max(hard_min, sum_current * 0.90)
        final_price = snap_to_price_bracket(max(hard_min, min(hard_max, ai_price)), hard_min)

        title = str(raw_b.get("title") or "").strip()
        if not title:
            title = f"Lote {len(clean_ids)} artigos"
        desc = str(raw_b.get("description") or "").strip()
        if not desc:
            desc = "Lote composto por:\n" + "\n".join(f"- {it['title']}" for it in bundle_items)
        reason = str(raw_b.get("reason") or "Maior liquidez em conjunto (dilui portes).").strip()[:140]

        used_ids.update(clean_ids)
        proposals.append(
            {
                "item_ids": clean_ids,
                "items": bundle_items,
                "sum_current": sum_current,
                "suggested_price": final_price,
                "title": title,
                "description": desc,
                "reason": reason,
                "source": pname,
            }
        )

    log.info("IA (%s) propôs %d lote(s) pronto(s) a publicar.", pname, len(proposals))
    return proposals


def ai_draft_relist_copy(item: dict[str, Any], title_only: bool = False) -> dict[str, str]:
    bundle_flag = is_bundle_item(item)
    info = {
        "title": item.get("title") or "",
        "description": (item.get("description") or "").strip()[:500],
        "is_bundle": bundle_flag,
        "brand": item.get("brand") or "",
        "size": item.get("size") or "",
        "condition": item.get("condition") or "",
        "color": "" if (bundle_flag and "multi" not in (item.get("color") or "").lower()) else (item.get("color") or ""),
        "category": item.get("category") or "",
        "price_eur": item.get("current_price"),
    }

    if bundle_flag:
        title_rules = (
            "- ATENÇÃO: Este anúncio é um LOTE com várias peças/modelos/cores/marcas. Os campos `brand`, `color` e `category` "
            "da Vinted só guardam 1 valor e podem estar incompletos — dá prioridade absoluta ao `title` atual e à `description`.\n"
            "- Título SEO para lote: formato `Lote + Categoria geral + Género (se aplicável) + Tamanho + Marcas reais` "
            "(ex.: `Lote Calçado Mulher 40 Zara Stradivarius`), sem emojis, máx. 65 caracteres.\n"
            "- NUNCA removas a palavra `Lote` (ou `Pack`/`Kit`), NUNCA descartes marcas secundárias do título/descrição e "
            "NUNCA forces uma cor única (ex.: `Vermelho`) quando o lote tem peças de cores diferentes.\n"
            "- Se o título atual já estiver claro e completo para pesquisa, podes devolvê-lo igual ou com pequenos ajustes de concisão."
        )
    else:
        title_rules = (
            "- Título SEO: formato limpo `Marca + Tipo + Detalhe + Cor + Tamanho` (sem emojis, máx. 65 caracteres), "
            "usando apenas os dados conhecidos e preservando detalhes relevantes do título atual.\n"
            "- Respeita rigorosamente a concordância de género e número em português de Portugal "
            "(ex.: `Sapatos Vermelhos`, `Calças Pretas`, `Botas Castanhas`, `Camisola Azul` — NUNCA `Sapatos Vermelho`)."
        )

    if title_only:
        prompt = (
            "Este anúncio na Vinted Portugal tem 0 favoritos. Melhora o título para SEO de pesquisa "
            "usando apenas os dados fornecidos, sem inventar factos.\n"
            "Regras:\n"
            f"{title_rules}\n"
            'Devolve APENAS JSON: {"seo_title": "..."}\n\n'
            f"Dados:\n{json.dumps(info, ensure_ascii=False)}"
        )
        parsed, pname = invoke_ai_json(prompt)
        if isinstance(parsed, dict) and parsed.get("seo_title"):
            clean_title = _validate_seo_title(str(parsed["seo_title"]), item, bundle_flag)
            return {"seo_title": clean_title, "description": "", "source": pname}
        return {"seo_title": "", "description": "", "source": "none"}

    prompt = (
        "Cria um título SEO otimizado e uma descrição pronta a colar para republicar este anúncio na Vinted Portugal.\n"
        "Regras:\n"
        "- NÃO inventes factos (composição, medidas exatas, defeitos ou etiqueta) que não estejam nos dados.\n"
        f"{title_rules}\n"
        "- Descrição: texto natural, objetivo e curto em português de Portugal (3-5 linhas) com os dados conhecidos e nota de envio rápido em 24h/48h. Não incluas placeholders como [inserir] nem hashtags spam.\n"
        'Devolve APENAS JSON: {"seo_title": "...", "description": "..."}\n\n'
        f"Dados do anúncio:\n{json.dumps(info, ensure_ascii=False)}"
    )
    parsed, pname = invoke_ai_json(prompt)
    if isinstance(parsed, dict) and parsed.get("description"):
        log.info("Texto de republicação gerado por IA (%s) para #%s.", pname, item.get("internal_id"))
        clean_title = _validate_seo_title(str(parsed.get("seo_title") or ""), item, bundle_flag)
        return {
            "seo_title": clean_title,
            "description": str(parsed.get("description") or "").strip(),
            "source": pname,
        }

    parts = [item.get("title") or "Artigo"]
    if item.get("brand") and not bundle_flag:
        parts.append(f"Marca: {item['brand']}.")
    if item.get("size"):
        parts.append(f"Tamanho: {item['size']}.")
    if item.get("condition"):
        parts.append(f"Estado: {item['condition']}.")
    if item.get("color") and not bundle_flag:
        parts.append(f"Cor: {item['color']}.")
    parts.append("Envio rápido e bem embalado. Qualquer dúvida ou pedido de medidas, envia mensagem.")
    return {"seo_title": "", "description": "\n".join(parts), "source": "template"}


# =============================================================================
# 6. ENRIQUECIMENTO DE DETALHES DO ARTIGO (HTML PÚBLICO: JSON-LD / META TAGS)
# =============================================================================
def parse_item_html_metadata(html_text: str) -> dict[str, str]:
    extracted: dict[str, str] = {}

    for match in re.finditer(
        r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>([\s\S]*?)</script>',
        html_text,
        re.IGNORECASE,
    ):
        try:
            blob = json.loads(match.group(1).strip())
        except Exception:
            continue
        nodes = blob if isinstance(blob, list) else [blob]
        for node in nodes:
            if not isinstance(node, dict) or node.get("@type") != "Product":
                continue
            if node.get("description") and not extracted.get("description"):
                extracted["description"] = html.unescape(str(node["description"])).strip()
            brand = node.get("brand")
            if isinstance(brand, dict) and brand.get("name"):
                extracted["brand"] = html.unescape(str(brand["name"])).strip()
            elif isinstance(brand, str) and brand.strip():
                extracted["brand"] = html.unescape(brand).strip()
            if node.get("color") and not extracted.get("color"):
                extracted["color"] = html.unescape(str(node["color"])).strip()
            if node.get("category") and not extracted.get("category"):
                extracted["category"] = html.unescape(str(node["category"])).strip()
            offers = node.get("offers")
            if isinstance(offers, dict) and offers.get("itemCondition") and not extracted.get("condition"):
                extracted["condition"] = str(offers["itemCondition"]).rsplit("/", 1)[-1]

    if not extracted.get("description"):
        meta_patterns = [
            r'<meta[^>]+property=["\']og:description["\'][^>]+content=["\']([^"\']+)["\']',
            r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:description["\']',
            r'<meta[^>]+name=["\']description["\'][^>]+content=["\']([^"\']+)["\']',
        ]
        for pat in meta_patterns:
            m = re.search(pat, html_text, re.IGNORECASE)
            if m:
                cand = html.unescape(m.group(1)).strip()
                if len(cand) >= 15 and "vinted" not in cand.lower()[:25]:
                    extracted["description"] = cand
                    break

    return extracted


def enrich_item_from_public_page(item: dict[str, Any]) -> bool:
    global DETAIL_FETCH_BLOCKED
    if DETAIL_FETCH_BLOCKED or not item.get("url"):
        return False
    if item.get("description") and item.get("brand") and item.get("size") and item.get("condition"):
        return False

    try:
        resp = requests.get(item["url"], headers=HTTP_HEADERS, timeout=15)
        if resp.status_code in (403, 429):
            DETAIL_FETCH_BLOCKED = True
            log.info(
                "Página pública da Vinted bloqueada (HTTP %d); leitura direta desativada nesta execução.",
                resp.status_code,
            )
            return False
        if not resp.ok:
            return False

        meta = parse_item_html_metadata(resp.text)
        updated = False
        for field in ("description", "brand", "color", "category", "condition"):
            if meta.get(field) and not item.get(field):
                item[field] = meta[field]
                updated = True
        if updated:
            log.info(
                "Detalhes enriquecidos da página pública para #%s (%s).",
                item.get("internal_id"),
                ", ".join(k for k in meta if meta[k]),
            )
        return updated
    except Exception as exc:
        log.debug("Falha não crítica ao ler página pública de #%s: %s", item.get("internal_id"), exc)
        return False


# =============================================================================
# 7. PROCESSAMENTO DE IMAGENS EM MEMÓRIA (ANTI-DUPLICADO)
# =============================================================================
def process_images_in_memory(
    raw_images: list[bytes], swap_cover: bool = False
) -> list[bytes]:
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
# 8. LEITURA DE COMANDOS E BOTÕES ACUMULADOS (GETUPDATES)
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
            target_ref = parts[1] if len(parts) > 1 else ""
            msg_id = msg.get("message_id")

            if action == "bundle_done" and target_ref:
                ids = [i for i in target_ref.split(",") if i in items]
                for iid in ids:
                    items[iid]["status"] = "BUNDLED"
                    items[iid]["last_action_at"] = iso_now()
                    items[iid]["updated_at"] = iso_now()
                    record_log(
                        state,
                        iid,
                        "BUNDLED",
                        items[iid]["current_price"],
                        notes=f"Agrupado no lote ({target_ref})",
                    )
                answer_callback_silent(cq["id"], "Lote confirmado.")
                if msg_id:
                    refs = ", ".join(f"#{i}" for i in ids)
                    edit_message_text(
                        msg_chat_id,
                        msg_id,
                        f"✅ <b>Lote criado e artigos antigos arquivados:</b> {refs}\n"
                        "O novo anúncio do lote será detetado automaticamente na próxima sincronização.",
                    )
                continue

            internal_id = target_ref
            item = items.get(internal_id)
            if not item:
                answer_callback_silent(cq["id"], "Artigo não encontrado.")
                continue

            title_safe = html.escape(item["title"])

            if action == "offer_done" and len(parts) == 3:
                offer_p = float(parts[2])
                item["last_action_at"] = iso_now()
                item["updated_at"] = iso_now()
                record_log(
                    state,
                    internal_id,
                    "PRIVATE_OFFER",
                    item["current_price"],
                    offer_p,
                    "Oferta privada enviada (preço público mantido)",
                )
                answer_callback_silent(cq["id"], "Oferta privada registada.")
                if msg_id:
                    edit_message_text(
                        msg_chat_id,
                        msg_id,
                        f"✅ <b>Oferta privada enviada:</b> #{internal_id} {title_safe} ({offer_p:.2f} €)",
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

            elif action == "archive_zombie":
                item["status"] = "ARCHIVED"
                item["last_action_at"] = iso_now()
                item["updated_at"] = iso_now()
                record_log(
                    state,
                    internal_id,
                    "ZOMBIE_EXIT",
                    item["current_price"],
                    notes="Removido/liquidado por falta de tração",
                )
                answer_callback_silent(cq["id"], "Artigo arquivado.")
                if msg_id:
                    edit_message_text(
                        msg_chat_id,
                        msg_id,
                        f"🗑️ <b>Artigo arquivado (saída de stock morto):</b> #{internal_id} {title_safe}",
                    )

            elif action == "sold":
                item["status"] = "SOLD"
                item["sold_at"] = iso_now()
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
                    items[target_id]["min_price_source"] = "manual"
                    items[target_id]["updated_at"] = iso_now()
                    send_message(
                        f"✅ Preço mínimo do artigo <b>#{target_id}</b> "
                        f"({html.escape(items[target_id]['title'])}) atualizado para <b>{val:.2f} €</b>."
                    )
                else:
                    send_message(f"Artigo #{target_id} não encontrado.")

            elif cmd == "/ignorar" and len(tokens) >= 2:
                target_id = tokens[1].lstrip("#")
                if target_id in items:
                    items[target_id]["status"] = "IGNORED"
                    items[target_id]["updated_at"] = iso_now()
                    send_message(f"🚫 Artigo <b>#{target_id}</b> marcado como ignorado.")
                else:
                    send_message(f"Artigo #{target_id} não encontrado.")

            elif cmd == "/reavaliar":
                if len(tokens) >= 2:
                    target_id = tokens[1].lstrip("#")
                    if target_id in items:
                        ai_price_items(state, [target_id])
                        notify_ai_pricing_summary(state, [target_id], heading="Reavaliação IA concluída")
                    else:
                        send_message(f"Artigo #{target_id} não encontrado.")
                else:
                    active_ids = [k for k, v in items.items() if v["status"] == "ACTIVE"]
                    ai_price_items(state, active_ids)
                    notify_ai_pricing_summary(state, active_ids, heading="Reavaliação IA do armário")

            elif cmd == "/lotes":
                proposals = ai_plan_bundles(state, force_all_active=True)
                if not proposals:
                    send_message("A IA analisou o armário e não encontrou nenhuma combinação lógica para criar lote neste momento.")
                else:
                    for idx, b in enumerate(proposals, start=1):
                        send_bundle_proposal(b, idx, len(proposals))

            elif cmd == "/negociar":
                update_pinned_negotiation_sheet(state, force_send=True)

            elif cmd == "/quotas":
                if QUOTA:
                    send_message(
                        QUOTA.build_daily_summary_html(
                            apify_token=APIFY_TOKEN,
                            openrouter_key=OPENROUTER_API_KEY,
                        )
                    )

            elif cmd == "/status":
                active = [i for i in items.values() if i["status"] == "ACTIVE"]
                awaiting = [i for i in items.values() if i["status"] == "AWAITING_RELIST"]
                bundled = [i for i in items.values() if i["status"] in ("BUNDLE", "BUNDLED")]
                sold = [i for i in items.values() if i["status"] == "SOLD"]
                total_val = sum(float(i["current_price"]) for i in active)
                total_min = sum(float(i.get("min_price") or i["current_price"]) for i in active)
                send_message(
                    "<b>Estado do Armário Vinted</b>\n"
                    f"• Ativos: <b>{len(active)}</b> ({total_val:.2f} € | chão IA: {total_min:.2f} €)\n"
                    f"• A aguardar emparelhamento: <b>{len(awaiting)}</b>\n"
                    f"• Convertidos em Lote: <b>{len(bundled)}</b>\n"
                    f"• Vendidos: <b>{len(sold)}</b>"
                )


# =============================================================================
# 9. RECOLHA PASSIVA VIA APIFY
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


def pick_text_field(raw: dict[str, Any], *keys: str) -> str:
    for key in keys:
        val = raw.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
        if isinstance(val, dict):
            for sub in ("title", "name", "label", "value"):
                sv = val.get(sub)
                if isinstance(sv, str) and sv.strip():
                    return sv.strip()
        if isinstance(val, list) and val:
            parts = []
            for entry in val:
                if isinstance(entry, str) and entry.strip():
                    parts.append(entry.strip())
                elif isinstance(entry, dict):
                    sv = entry.get("title") or entry.get("name")
                    if isinstance(sv, str) and sv.strip():
                        parts.append(sv.strip())
            if parts:
                return ", ".join(dict.fromkeys(parts))
    return ""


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

    if QUOTA:
        QUOTA.record_apify(len(raw_items))

    if raw_items and isinstance(raw_items[0], dict):
        log.info("Campos devolvidos pela Apify (1.º artigo): %s", sorted(raw_items[0].keys()))

    normalized: list[dict[str, Any]] = []
    for r in raw_items:
        vid = str(
            r.get("id") or r.get("itemId") or r.get("item_id") or ""
        ).strip()
        title = str(r.get("title") or "").strip()
        if not vid or not title:
            continue

        raw_condition = pick_text_field(r, "condition", "item_condition", "status")
        if raw_condition.upper() in ("ACTIVE", "SOLD", "DRAFT"):
            raw_condition = ""

        normalized.append(
            {
                "vinted_id": vid,
                "title": title,
                "description": pick_text_field(r, "description", "itemDescription", "item_description"),
                "brand": pick_text_field(r, "brand_title", "brand", "brandName", "brand_name"),
                "size": pick_text_field(r, "size_title", "size", "sizeName", "size_name"),
                "condition": raw_condition,
                "color": pick_text_field(r, "color1", "color", "colors", "colour"),
                "category": pick_text_field(r, "catalog_title", "category", "category_title", "categoryName"),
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
    return normalized


# =============================================================================
# 10. RECONCILIADOR DE ESTADO, DELTA 24H E CIRCUIT BREAKER
# =============================================================================
def text_similarity(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    return SequenceMatcher(None, a.lower().strip(), b.lower().strip()).ratio()


def sync_metadata_fields(target: dict[str, Any], scraped_item: dict[str, Any]) -> None:
    for field in ("description", "brand", "size", "condition", "color", "category"):
        val = scraped_item.get(field)
        if val:
            target[field] = val
        elif field not in target:
            target[field] = ""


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
    new_favs_total = 0
    new_favs_items = 0

    for internal_id, item in list(active_items.items()):
        vid = item.get("vinted_id")
        if vid in scraped_by_vid:
            s = scraped_by_vid[vid]
            prev_favs = int(item.get("favourites", 0))
            delta = max(0, int(s["favourites"]) - prev_favs)
            item["prev_favourites"] = prev_favs
            item["fav_delta_24h"] = delta
            if delta > 0:
                new_favs_total += delta
                new_favs_items += 1

            item["title"] = s["title"]
            sync_metadata_fields(item, s)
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
            item["sold_at"] = iso_now()
            item["fav_delta_24h"] = 0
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
            score = max(
                text_similarity(s["title"], aitem.get("title", "")),
                text_similarity(s["title"], aitem.get("suggested_relist_title", "")),
            )
            if score > best_score:
                best_score = score
                best_match_id = aid

        if best_match_id and best_score >= RELIST_MATCH_THRESHOLD:
            target = items[best_match_id]
            target["vinted_id"] = vid
            target["title"] = s["title"]
            sync_metadata_fields(target, s)
            target["current_price"] = s["price"]
            target["prev_favourites"] = 0
            target["favourites"] = s["favourites"]
            target["fav_delta_24h"] = int(s["favourites"])
            if s["favourites"] > 0:
                new_favs_total += int(s["favourites"])
                new_favs_items += 1
            target["url"] = s["url"]
            target["status"] = "ACTIVE"
            target["cycle_count"] = int(target.get("cycle_count", 0)) + 1
            target["listed_at"] = iso_now()
            target["suggested_relist_title"] = ""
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
                "brand": s["brand"],
                "size": s["size"],
                "condition": s["condition"],
                "color": s["color"],
                "category": s["category"],
                "url": s["url"],
                "initial_price": s["price"],
                "current_price": s["price"],
                "min_price": None,
                "min_price_source": None,
                "strategy": "balanced",
                "ai_reason": "",
                "vision_audit": None,
                "market_benchmark": None,
                "prev_favourites": s["favourites"],
                "favourites": s["favourites"],
                "fav_delta_24h": 0,
                "cycle_count": 0,
                "status": "ACTIVE",
                "listed_at": iso_now(),
                "last_action_at": None,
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
        "new_favs_total": new_favs_total,
        "new_favs_items": new_favs_items,
    }


def apply_backdate_if_requested(state: dict[str, Any]) -> None:
    if BACKDATE_DAYS <= 0:
        return
    cutoff = (now_utc() - timedelta(days=BACKDATE_DAYS)).isoformat()
    count = 0
    for item in state["items"].values():
        if item["status"] == "ACTIVE":
            item["listed_at"] = cutoff
            item["updated_at"] = iso_now()
            count += 1
    log.info("BACKDATE_DAYS=%d aplicado a %d artigos ativos.", BACKDATE_DAYS, count)


# =============================================================================
# 11. MOTOR DE REGRAS (OFERTAS → LOTES IA → BAIXAS → REPUBLICAÇÕES → ZOMBIES)
# =============================================================================
def detect_zombies(state: dict[str, Any], now: datetime) -> list[dict[str, Any]]:
    zombies: list[dict[str, Any]] = []
    for iid, item in state["items"].items():
        if item["status"] != "ACTIVE":
            continue
        min_price = item.get("min_price")
        if min_price is None:
            continue
        created_dt = parse_iso(item.get("created_at")) or now
        total_days = (now - created_dt).days
        cycles = int(item.get("cycle_count", 0))
        price = float(item["current_price"])
        min_p = float(min_price)
        favs = int(item.get("favourites", 0))
        if total_days >= ZOMBIE_MIN_DAYS and cycles >= ZOMBIE_MIN_CYCLES and price <= min_p and favs <= 1:
            zombies.append(
                {
                    "internal_id": iid,
                    "reason": f"{total_days}d totais | {cycles} ciclos | {favs} fav | no mínimo ({price:.2f} €)",
                    "item": item,
                }
            )
    return zombies


def build_daily_plan(state: dict[str, Any]) -> dict[str, Any]:
    now = now_utc()
    relist_limit, cadence_label = get_dynamic_relist_limit(now)
    peak_today = is_peak_day(now)

    zombies = detect_zombies(state, now)
    zombie_ids = {z["internal_id"] for z in zombies}

    private_offers: list[dict[str, Any]] = []
    offer_item_ids: set[str] = set()

    for internal_id, item in state["items"].items():
        if item["status"] != "ACTIVE" or internal_id in zombie_ids:
            continue
        min_price = item.get("min_price")
        if min_price is None:
            continue
        delta = int(item.get("fav_delta_24h", 0))
        price = float(item["current_price"])
        min_p = float(min_price)
        if delta >= 1 and price > min_p:
            strategy = item.get("strategy") or "balanced"
            cfg = STRATEGY_CONFIG.get(strategy, STRATEGY_CONFIG["balanced"])
            target = price * (1.0 - cfg["offer_pct"])
            suggested = round_vinted_price(max(min_p, min(price - 0.5, target)))
            if suggested < price:
                private_offers.append(
                    {
                        "internal_id": internal_id,
                        "fav_delta": delta,
                        "suggested_offer": suggested,
                        "reason": f"+{delta} fav nas últimas 24h | total {item['favourites']} fav",
                        "item": item,
                    }
                )
                offer_item_ids.add(internal_id)

    private_offers.sort(key=lambda x: (-x["fav_delta"], -float(x["item"]["current_price"])))

    raw_bundles = ai_plan_bundles(state)
    ai_bundles = [
        b for b in raw_bundles if not any(i in offer_item_ids for i in b["item_ids"])
    ]
    bundled_item_ids: set[str] = set()
    for b in ai_bundles:
        bundled_item_ids.update(b["item_ids"])

    price_drops: list[dict[str, Any]] = []
    relist_candidates: list[dict[str, Any]] = []
    next_action_in_days: int | None = None

    for internal_id, item in state["items"].items():
        if item["status"] != "ACTIVE":
            continue
        if internal_id in offer_item_ids or internal_id in bundled_item_ids or internal_id in zombie_ids:
            continue

        min_price = item.get("min_price")
        if min_price is None:
            continue

        strategy = item.get("strategy") or "balanced"
        cfg = STRATEGY_CONFIG.get(strategy, STRATEGY_CONFIG["balanced"])

        listed_dt = parse_iso(item.get("listed_at")) or now
        days_active = (now - listed_dt).days
        price = float(item["current_price"])
        min_p = float(min_price)
        favs = int(item.get("favourites", 0))
        cycles = int(item.get("cycle_count", 0))

        last_act = parse_iso(item.get("last_action_at"))
        days_since_action = (now - last_act).days if last_act else 999

        if (
            cfg["drop_min_days"] <= days_active <= cfg["drop_max_days"]
            and favs >= cfg["drop_min_favs"]
            and price > min_p
            and days_since_action >= cfg["drop_cooldown"]
        ):
            target = min(price - 1.0, price * (1.0 - cfg["drop_pct"]))
            suggested = snap_to_price_bracket(target, min_p)
            if suggested < price:
                price_drops.append(
                    {
                        "internal_id": internal_id,
                        "suggested_price": suggested,
                        "reason": f"{days_active}d | {favs} fav | {strategy}",
                        "item": item,
                    }
                )
            continue

        low_tr = (
            cfg["relist_low_fav_min_days"] <= days_active <= cfg["relist_low_fav_max_days"]
            and favs <= cfg["relist_low_fav_max"]
        )
        stale = days_active >= cfg["relist_stale_days"]
        if low_tr or stale:
            if price > min_p:
                raw_target = price * (1.0 - cfg["relist_discount_pct"])
                suggested = snap_to_price_bracket(raw_target, min_p)
            else:
                suggested = price

            vision = item.get("vision_audit") or {}
            swap_cover = (vision.get("better_cover_photo") == 2) or (SWAP_COVER_ENABLED and favs < 2)

            relist_candidates.append(
                {
                    "internal_id": internal_id,
                    "suggested_price": suggested,
                    "swap_cover": swap_cover,
                    "reason": f"{days_active}d | {favs} fav | ciclo {cycles} | {strategy}",
                    "item": item,
                }
            )
            continue

        next_trigger = min(cfg["drop_min_days"], cfg["relist_low_fav_min_days"])
        wait_d = max(1, next_trigger - days_active)
        if next_action_in_days is None or wait_d < next_action_in_days:
            next_action_in_days = wait_d

    if peak_today:
        relist_candidates.sort(
            key=lambda x: (-float(x["item"]["current_price"]), x["item"]["listed_at"])
        )
    else:
        relist_candidates.sort(
            key=lambda x: (x["item"]["listed_at"], -float(x["item"]["current_price"]))
        )

    return {
        "private_offers": private_offers,
        "ai_bundles": ai_bundles,
        "price_drops": price_drops,
        "relists": relist_candidates[:relist_limit],
        "relists_backlog": len(relist_candidates),
        "relist_limit": relist_limit,
        "cadence_label": cadence_label,
        "zombies": zombies,
        "next_action_in_days": next_action_in_days,
    }


# =============================================================================
# 12. FOLHA FIXA DE CONTRA-OFERTAS (MENSAGEM AFIXADA NO TELEGRAM)
# =============================================================================
def compute_negotiation_bounds(item: dict[str, Any], now: datetime) -> tuple[float, float]:
    curr = float(item["current_price"])
    min_p = float(item.get("min_price") or curr)
    if curr <= min_p:
        return round_vinted_price(min_p), round_vinted_price(curr)

    listed_dt = parse_iso(item.get("listed_at")) or now
    days_active = (now - listed_dt).days
    spread = curr - min_p

    if days_active <= 3:
        accept_min = round_vinted_price(min_p + spread * 0.45)
        counter_price = round_vinted_price(min_p + spread * 0.70)
    elif days_active <= 7:
        accept_min = round_vinted_price(min_p + spread * 0.20)
        counter_price = round_vinted_price(min_p + spread * 0.50)
    else:
        accept_min = round_vinted_price(min_p)
        counter_price = round_vinted_price(min_p + spread * 0.35)

    accept_min = max(min_p, min(curr, accept_min))
    counter_price = max(accept_min, min(curr, counter_price))
    return accept_min, counter_price


def build_negotiation_sheet_text(state: dict[str, Any], now: datetime | None = None) -> str:
    now = now or now_utc()
    active = [
        it for it in state["items"].values()
        if it["status"] == "ACTIVE" and it.get("min_price") is not None
    ]
    active.sort(key=lambda x: (-float(x["current_price"]), int(x["internal_id"])))

    lines = [
        f"<b>🤝 FOLHA DE NEGOCIAÇÃO — atualizada {now.strftime('%d/%m %H:%M')}</b>",
        "<i>Recebeste oferta na Vinted? Aceita se ≥ Aceitar; caso contrário contra-propõe o 2.º valor.</i>",
        "",
    ]
    if not active:
        lines.append("Sem artigos ativos com preço mínimo definido.")
        return "\n".join(lines)

    for it in active:
        curr = float(it["current_price"])
        acc, cnt = compute_negotiation_bounds(it, now)
        short_title = html.escape(it["title"][:28])
        line = (
            f"<b>#{it['internal_id']}</b> {short_title} ({curr:.0f} €) → "
            f"Aceitar <b>≥{acc:g} €</b> | Contra <b>{cnt:g} €</b>"
        )
        if sum(len(l) + 1 for l in lines) + len(line) > 3950:
            lines.append("<i>… restante armário omitido por limite de tamanho.</i>")
            break
        lines.append(line)

    return "\n".join(lines)


def update_pinned_negotiation_sheet(state: dict[str, Any], force_send: bool = False) -> None:
    text = build_negotiation_sheet_text(state)
    if DRY_RUN:
        log.info("[DRY_RUN] Folha de negociação gerada (%d chars).", len(text))
        return

    msg_id = state.get("pinned_sheet_message_id")
    if msg_id and not force_send:
        if edit_message_text(CHAT_ID, int(msg_id), text):
            log.info("Folha fixa de negociação atualizada (message_id=%s).", msg_id)
            return

    res = send_message(text, disable_notification=True)
    new_id = res.get("message_id")
    if new_id:
        state["pinned_sheet_message_id"] = new_id
        pin_message_silent(CHAT_ID, int(new_id))
        log.info("Nova folha de negociação enviada e afixada (message_id=%s).", new_id)


# =============================================================================
# 13. RELATÓRIO SEMANAL (DOMINGOS) + LEITURA DIÁRIA + ENTREGA DAS AÇÕES
# =============================================================================
def build_weekly_report_section(state: dict[str, Any], now: datetime) -> str:
    cutoff = now - timedelta(days=7)
    sold_week: list[dict[str, Any]] = []
    for it in state["items"].values():
        if it["status"] != "SOLD":
            continue
        sold_dt = parse_iso(it.get("sold_at") or it.get("updated_at"))
        if sold_dt and sold_dt >= cutoff:
            sold_week.append(it)

    if not sold_week:
        return (
            "\n<b>📈 BALANÇO SEMANAL (últimos 7 dias)</b>\n"
            "• Vendas fechadas: <b>0</b> (foco em ofertas privadas e republicação de domingo)"
        )

    total_rev = sum(float(i["current_price"]) for i in sold_week)
    total_init = sum(float(i.get("initial_price") or i["current_price"]) for i in sold_week)
    retention_pct = (total_rev / total_init * 100.0) if total_init > 0 else 100.0

    days_list = []
    for i in sold_week:
        c_dt = parse_iso(i.get("created_at"))
        s_dt = parse_iso(i.get("sold_at") or i.get("updated_at"))
        if c_dt and s_dt:
            days_list.append(max(0, (s_dt - c_dt).days))
    avg_days = sum(days_list) / len(days_list) if days_list else 0.0

    triggers: dict[str, int] = {}
    logs = state.get("action_log") or []
    for it in sold_week:
        iid = it["internal_id"]
        prev_actions = [
            lg["action_type"]
            for lg in logs
            if lg.get("internal_id") == iid
            and lg.get("action_type") in ("PRIVATE_OFFER", "PRICE_DROP", "RELIST", "BUNDLED")
        ]
        trig = prev_actions[-1] if prev_actions else "VENDA_DIRETA"
        triggers[trig] = triggers.get(trig, 0) + 1

    trig_labels = {
        "PRIVATE_OFFER": "Oferta privada",
        "PRICE_DROP": "Baixa preço",
        "RELIST": "Republicação",
        "BUNDLED": "Lote",
        "VENDA_DIRETA": "Direta",
    }
    trig_str = ", ".join(f"{trig_labels.get(k, k)}: {v}" for k, v in triggers.items())

    return (
        "\n<b>📈 BALANÇO SEMANAL (últimos 7 dias)</b>\n"
        f"• <b>Vendas:</b> {len(sold_week)} artigo(s) | <b>{total_rev:.2f} €</b>\n"
        f"• <b>Retenção de preço:</b> {retention_pct:.0f}% do valor inicial | <b>Média até vender:</b> {avg_days:.1f} dias\n"
        f"• <b>Gatilhos de fecho:</b> {html.escape(trig_str)}"
    )


def notify_ai_pricing_summary(
    state: dict[str, Any],
    priced_ids: list[str],
    heading: str = "Preços mínimos definidos automaticamente pela IA",
) -> None:
    if not priced_ids:
        return
    badge = {"aggressive": "🔥", "balanced": "⚖️", "hold": "🛡️"}
    lines: list[str] = []
    for iid in priced_ids:
        it = state["items"][iid]
        strat = it.get("strategy", "balanced")
        icon = badge.get(strat, "⚖️")
        reason = html.escape(it.get("ai_reason") or "")
        src = it.get("min_price_source") or "ai"
        lines.append(
            f"<b>#{iid}</b> {html.escape(it['title'][:45])}\n"
            f"   {float(it['current_price']):.2f} € → chão <b>{float(it['min_price']):.2f} €</b> "
            f"({icon} {strat}, {src}) — <i>{reason}</i>"
        )
    send_long_message(lines, header=f"<b>{html.escape(heading)} ({len(priced_ids)})</b>")


def format_specs_block(item: dict[str, Any]) -> str:
    specs = []
    if item.get("brand"):
        specs.append(f"• <b>Marca:</b> {html.escape(item['brand'])}")
    if item.get("size"):
        specs.append(f"• <b>Tamanho:</b> {html.escape(item['size'])}")
    if item.get("condition"):
        specs.append(f"• <b>Estado:</b> {html.escape(item['condition'])}")
    if item.get("color"):
        specs.append(f"• <b>Cor:</b> {html.escape(item['color'])}")
    if item.get("category"):
        specs.append(f"• <b>Categoria:</b> {html.escape(item['category'])}")
    if not specs:
        return "<i>Ficha técnica não exposta na listagem — confirma Marca/Tamanho/Estado no link antes de apagar.</i>"
    return "<b>Ficha para preencher na Vinted:</b>\n" + "\n".join(specs)


def send_daily_briefing(
    state: dict[str, Any],
    plan: dict[str, Any],
    report: dict[str, Any],
    benchmarks: list[dict[str, Any]],
) -> None:
    now = now_utc()
    active = [i for i in state["items"].values() if i["status"] == "ACTIVE"]
    total_val = sum(float(i["current_price"]) for i in active)
    total_min = sum(float(i.get("min_price") or i["current_price"]) for i in active)
    stagnant = sum(
        1
        for i in active
        if int(i.get("favourites", 0)) == 0
        and (now - (parse_iso(i.get("listed_at")) or now)).days >= 5
    )

    offers = plan["private_offers"]
    drops = plan["price_drops"]
    bundles = plan["ai_bundles"]
    relists = plan["relists"]
    zombies = plan["zombies"]
    total_actions = len(offers) + len(drops) + len(bundles) + len(relists) + len(zombies)

    fav_total = int(report.get("new_favs_total", 0))
    fav_items = int(report.get("new_favs_items", 0))
    mov_parts = [f"+{_pl(fav_total, 'fav', 'favs')} (em {_pl(fav_items, 'artigo', 'artigos')})"]
    if report["marked_sold"]:
        mov_parts.append(f"💰 {_pl(len(report['marked_sold']), 'vendido', 'vendidos')}")
    if report["matched_relists"]:
        mov_parts.append(f"🔄 {_pl(len(report['matched_relists']), 'emparelhado', 'emparelhados')}")
    if report["new_ids"]:
        mov_parts.append(f"🆕 {_pl(len(report['new_ids']), 'novo', 'novos')}")

    lines = [
        f"<b>📊 LEITURA DIÁRIA VINTED — {now.strftime('%d/%m')}</b>",
        f"• <b>Armário:</b> {_pl(len(active), 'ativo', 'ativos')} | {total_val:.2f} € listados (chão IA: {total_min:.2f} €)",
        f"• <b>Últimas 24h:</b> {' · '.join(mov_parts)}",
        f"• <b>Sem tração (0 fav ≥ 5d):</b> {_pl(stagnant, 'artigo', 'artigos')} | <b>Cadência hoje:</b> {_pl(plan['relist_limit'], 'relist', 'relists')} ({html.escape(plan['cadence_label'])})",
    ]

    for bm in benchmarks:
        status_txt = f"chão ajustado → {bm['new_min']:.2f} €" if bm["adjusted"] else "preço dentro do mercado"
        lines.append(
            f"• <b>Benchmark mercado #{bm['internal_id']}:</b> mediana {bm['median']:.2f} € "
            f"(P25: {bm['p25']:.2f} € em {_pl(bm['count'], 'anúncio', 'anúncios')}) → {status_txt}"
        )

    lines.append("")
    if total_actions == 0:
        eta = plan.get("next_action_in_days")
        eta_note = f" Próxima janela prevista em ~{_pl(eta, 'dia', 'dias')}." if eta else ""
        lines.append(f"<b>Ações hoje:</b> Nenhuma — deixa os anúncios maturar na janela atual.{eta_note}")
    else:
        lines.append(f"<b>Ações a tomar hoje ({total_actions} — por ordem de prioridade):</b>")
        action_lines: list[str] = []
        if offers:
            action_lines.append(f"💬 <b>Oferta privada (novos favoritos):</b> {len(offers)}")
        if drops:
            action_lines.append(f"📉 <b>Baixar preço público:</b> {len(drops)}")
        if bundles:
            action_lines.append(f"📦 <b>Criar lote (IA):</b> {len(bundles)}")
        if relists:
            action_lines.append(
                f"🔄 <b>Republicar:</b> {len(relists)} "
                f"(de {_pl(plan['relists_backlog'], 'elegível', 'elegíveis')})"
            )
        if zombies:
            action_lines.append(f"🗑️ <b>Corte de stock morto (zombies):</b> {len(zombies)}")
        for pos_act, act_txt in enumerate(action_lines, start=1):
            lines.append(f"{pos_act}. {act_txt}")

    if now.weekday() == 6:
        lines.append(build_weekly_report_section(state, now))

    send_message("\n".join(lines))


def send_bundle_proposal(bundle: dict[str, Any], index: int = 1, total: int = 1) -> None:
    ids = bundle["item_ids"]
    bundle_items = bundle["items"]
    ids_csv = ",".join(ids)

    for it in bundle_items:
        enrich_item_from_public_page(it)

    photo_map: dict[str, int] = {}
    if DRY_RUN:
        photo_note = f"[DRY_RUN] Álbum de capa para {len(ids)} artigos"
    else:
        raw_covers: list[bytes] = []
        for it in bundle_items:
            fids = it.get("photo_file_ids") or []
            if fids:
                best_idx = 1 if ((it.get("vision_audit") or {}).get("better_cover_photo") == 2 and len(fids) >= 2) else 0
                img_bytes = download_photo_from_telegram(fids[best_idx])
                if img_bytes:
                    raw_covers.append(img_bytes)
                    photo_map[it["internal_id"]] = len(raw_covers)
        if raw_covers:
            processed = process_images_in_memory(raw_covers, swap_cover=False)
            if send_processed_album(processed):
                photo_note = (
                    f"Álbum acima com {len(processed)} foto(s) tratada(s) — "
                    "mesma ordem da lista abaixo"
                )
            else:
                photo_note = "⚠️ Erro temporário de rede ao enviar o álbum (guarda as fotos dos links antes de apagar)"
        else:
            photo_note = "⚠️ Sem fotos em arquivo (guarda antes de apagar os anúncios individuais)"

    item_lines: list[str] = []
    for pos, it in enumerate(bundle_items, start=1):
        meta_parts = [
            p for p in (it.get("brand"), it.get("size"), it.get("condition")) if p
        ]
        meta_str = f" ({html.escape(' · '.join(meta_parts))})" if meta_parts else ""
        foto_tag = f" [Foto {photo_map[it['internal_id']]}]" if it["internal_id"] in photo_map else ""
        item_lines.append(
            f"{pos}. <b>#{it['internal_id']}</b>{foto_tag} — "
            f'<a href="{html.escape(it["url"])}">{html.escape(it["title"])}</a>'
            f"{meta_str} — <b>{float(it['current_price']):.2f} €</b>"
        )

    header_counter = f" ({index}/{total})" if total > 1 else ""
    text = (
        f"<b>📦 CRIAR LOTE{header_counter} — {len(bundle_items)} artigos (IA · {html.escape(bundle['source'])})</b>\n"
        f"<b>Motivo:</b> <i>{html.escape(bundle['reason'])}</i>\n"
        f"<b>Preço do lote:</b> <b>{bundle['suggested_price']:.2f} €</b> "
        f"(soma individual atual: {bundle['sum_current']:.2f} €)\n"
        f"<i>{html.escape(photo_note)}</i>\n\n"
        f"<b>Artigos que constam deste lote (apagar individualmente):</b>\n"
        + "\n".join(item_lines)
        + f"\n\n<b>Título do lote (tocar para copiar):</b>\n"
        f"<code>{html.escape(bundle['title'])}</code>\n\n"
        f"<b>Descrição do lote (tocar para copiar):</b>\n"
        f"<pre>{html.escape(bundle['description'][:2000])}</pre>"
    )

    kb = {
        "inline_keyboard": [
            [
                {
                    "text": "✅ Criei o lote e apaguei os antigos",
                    "callback_data": f"bundle_done:{ids_csv}",
                }
            ]
        ]
    }
    send_message(text, reply_markup=kb)


def deliver_daily_plan(
    state: dict[str, Any],
    plan: dict[str, Any],
    report: dict[str, Any],
    benchmarks: list[dict[str, Any]],
) -> None:
    send_daily_briefing(state, plan, report, benchmarks)

    for o in plan["private_offers"]:
        iid = o["internal_id"]
        item = o["item"]
        offer_p = o["suggested_offer"]
        text = (
            f"<b>💬 OFERTA PRIVADA (#{iid})</b> — {html.escape(o['reason'])}\n"
            f"{html.escape(item['title'])}\n"
            f"Preço público atual: {float(item['current_price']):.2f} € (manter)\n"
            f"<b>Enviar oferta privada de:</b> <b>{offer_p:.2f} €</b> (Chão IA: {float(item['min_price']):.2f} €)\n"
            f'<a href="{html.escape(item["url"])}">Abrir anúncio na Vinted</a>'
        )
        kb = {
            "inline_keyboard": [
                [
                    {
                        "text": "✅ Oferta enviada",
                        "callback_data": f"offer_done:{iid}:{offer_p:.2f}",
                    },
                    {"text": "💰 Vendido", "callback_data": f"sold:{iid}"},
                ]
            ]
        }
        send_message(text, reply_markup=kb)

    for d in plan["price_drops"]:
        iid = d["internal_id"]
        item = d["item"]
        new_p = d["suggested_price"]
        text = (
            f"<b>📉 BAIXAR PREÇO (#{iid})</b> — {html.escape(d['reason'])}\n"
            f"{html.escape(item['title'])}\n"
            f"Atual: {float(item['current_price']):.2f} € → <b>Novo: {new_p:.2f} €</b> "
            f"(Chão IA: {float(item['min_price']):.2f} €)\n"
            f'<a href="{html.escape(item["url"])}">Abrir anúncio na Vinted</a>'
        )
        kb = {
            "inline_keyboard": [
                [
                    {
                        "text": "✅ Preço alterado",
                        "callback_data": f"drop_done:{iid}:{new_p:.2f}",
                    },
                    {"text": "💰 Vendido", "callback_data": f"sold:{iid}"},
                ]
            ]
        }
        send_message(text, reply_markup=kb)

    bundles = plan["ai_bundles"]
    for idx, b in enumerate(bundles, start=1):
        send_bundle_proposal(b, idx, len(bundles))

    relists = plan["relists"]
    for idx, r in enumerate(relists, start=1):
        iid = r["internal_id"]
        item = r["item"]

        enrich_item_from_public_page(item)
        if item.get("vision_audit") is None and not DRY_RUN:
            audit_item_vision(item)

        vision = item.get("vision_audit") or {}
        swap_cover = r["swap_cover"] or (vision.get("better_cover_photo") == 2)

        file_ids = item.get("photo_file_ids", [])
        if DRY_RUN:
            photo_note = f"[DRY_RUN] {len(file_ids)} foto(s) em arquivo"
        else:
            raw_imgs = [
                b for fid in file_ids if (b := download_photo_from_telegram(fid))
            ]
            if raw_imgs:
                processed = process_images_in_memory(raw_imgs, swap_cover=swap_cover)
                if send_processed_album(processed):
                    photo_note = (
                        "Fotos tratadas acima (capa corrigida pela Visão IA: 2 → 1)"
                        if swap_cover and len(processed) >= 2
                        else "Fotos tratadas acima (ordem original preservada)"
                    )
                else:
                    photo_note = "⚠️ Erro temporário de rede ao enviar o álbum (guarda manualmente no link antes de apagar)"
            else:
                photo_note = "⚠️ Sem backup de fotos em arquivo (guarda manualmente antes de apagar)"

        vision_note = ""
        if vision.get("quality") == "improve" and vision.get("tip"):
            vision_note = f"\n<b>📷 Nota visual (IA):</b> <i>{html.escape(vision['tip'])}</i>"

        bm = item.get("market_benchmark") or {}
        bm_note = ""
        if bm.get("median"):
            bm_note = f"\n<b>📊 Mercado real:</b> mediana {bm['median']:.2f} € (P25: {bm['p25']:.2f} € em {bm['count']} anúncios)"

        real_desc = (item.get("description") or "").strip()
        suggested_seo_title = ""
        if real_desc:
            desc_label = "Descrição original (tocar para copiar):"
            desc_body = real_desc[:2400]
            if int(item.get("favourites", 0)) == 0:
                draft_t = ai_draft_relist_copy(item, title_only=True)
                if draft_t["seo_title"] and draft_t["seo_title"].lower() != item["title"].lower():
                    suggested_seo_title = draft_t["seo_title"]
                    item["suggested_relist_title"] = suggested_seo_title
        else:
            draft = ai_draft_relist_copy(item, title_only=False)
            desc_label = (
                f"Descrição sugerida ({draft['source']} — revê medidas/defeitos no link antes de apagar):"
            )
            desc_body = draft["description"][:2400]
            if draft["seo_title"] and draft["seo_title"].lower() != item["title"].lower():
                suggested_seo_title = draft["seo_title"]
                item["suggested_relist_title"] = suggested_seo_title

        specs_block = format_specs_block(item)

        title_block = (
            f"<b>Título atual (tocar para copiar):</b>\n"
            f"<code>{html.escape(item['title'])}</code>"
        )
        if suggested_seo_title:
            title_block += (
                f"\n\n<b>Título SEO sugerido (tocar para copiar):</b>\n"
                f"<code>{html.escape(suggested_seo_title)}</code>"
            )

        text = (
            f"<b>🔄 REPUBLICAR ({idx}/{len(relists)}) — #{iid}</b> | {html.escape(r['reason'])}\n"
            f"<b>Preço sugerido:</b> {r['suggested_price']:.2f} € "
            f"(atual: {float(item['current_price']):.2f} € | chão IA: {float(item['min_price']):.2f} €)\n"
            f"<i>{html.escape(photo_note)}</i>"
            f"{vision_note}{bm_note}\n"
            f'<a href="{html.escape(item["url"])}">Abrir anúncio antigo (ver detalhes antes de apagar)</a>\n\n'
            f"{specs_block}\n\n"
            f"{title_block}\n\n"
            f"<b>{html.escape(desc_label)}</b>\n"
            f"<pre>{html.escape(desc_body)}</pre>"
        )
        kb = {
            "inline_keyboard": [
                [
                    {
                        "text": "✅ Apaguei e republiquei",
                        "callback_data": f"relist_done:{iid}",
                    },
                    {"text": "💰 Já vendi", "callback_data": f"sold:{iid}"},
                ]
            ]
        }
        send_message(text, reply_markup=kb)

    for z in plan["zombies"]:
        iid = z["internal_id"]
        item = z["item"]
        text = (
            f"<b>🗑️ CORTE DE STOCK MORTO (#{iid})</b> — {html.escape(z['reason'])}\n"
            f"{html.escape(item['title'])}\n"
            "Sem tração após múltiplos ciclos no mínimo. Retirado da rotação de republicações — "
            "liquida em lote a 2–3 €/peça ou remove para libertar atenção.\n"
            f'<a href="{html.escape(item["url"])}">Abrir anúncio na Vinted</a>'
        )
        kb = {
            "inline_keyboard": [
                [
                    {
                        "text": "🗑️ Removi / Liquidei",
                        "callback_data": f"archive_zombie:{iid}",
                    },
                    {"text": "💰 Vendi entretanto", "callback_data": f"sold:{iid}"},
                ]
            ]
        }
        send_message(text, reply_markup=kb)


# =============================================================================
# 14. ORQUESTRAÇÃO PRINCIPAL
# =============================================================================
def main() -> None:
    global QUOTA
    QUOTA = QuotaTracker(
        script_name="vinted_clearance",
        apify_token=APIFY_TOKEN,
        dry_run=DRY_RUN,
    )

    verify_telegram_access()
    state = load_state()

    process_telegram_updates(state)

    if COMMANDS_ONLY:
        if not DRY_RUN:
            save_state(state)
            QUOTA.save()
        log.info("Modo COMMANDS_ONLY concluído.")
        return

    try:
        scraped = fetch_wardrobe_from_apify()
    except Exception as exc:
        log.error("Erro na recolha Apify: %s", exc)
        send_message(
            f"⚠️ <b>Erro na recolha Vinted (Apify):</b>\n<code>{html.escape(str(exc)[:400])}</code>"
        )
        if not DRY_RUN:
            save_state(state)
            QUOTA.save()
        sys.exit(1)

    report = reconcile_state(state, scraped)
    if report["aborted"]:
        log.warning(report["reason"])
        send_message(
            f"⚠️ <b>Sincronização Vinted abortada</b>\n{html.escape(report['reason'])}"
        )
        if not DRY_RUN:
            save_state(state)
            QUOTA.save()
        return

    apply_backdate_if_requested(state)

    audited_n = run_vision_audits(state)
    if audited_n:
        log.info("Concluídas %d auditoria(s) visual(is) nesta execução.", audited_n)

    if REPRICE_ALL:
        to_price = [
            k
            for k, v in state["items"].items()
            if v["status"] == "ACTIVE" and v.get("min_price_source") != "manual"
        ]
    else:
        to_price = [
            k
            for k, v in state["items"].items()
            if v["status"] == "ACTIVE" and v.get("min_price") is None
        ]

    if to_price:
        priced_ids = ai_price_items(state, to_price)
        notify_ai_pricing_summary(state, priced_ids)

    benchmarks = benchmark_stagnant_items(state)

    plan = build_daily_plan(state)

    # Checkpoint intermédio: preserva sincronização Apify, auditorias visuais e preços IA
    # mesmo que ocorra uma falha de rede durante a entrega no Telegram
    if not DRY_RUN:
        save_state(state)
        QUOTA.save()

    try:
        deliver_daily_plan(state, plan, report, benchmarks)
        update_pinned_negotiation_sheet(state)
    finally:
        if not DRY_RUN:
            save_state(state)
            QUOTA.save()

    log.info("Ciclo concluído com sucesso (dry_run=%s).", DRY_RUN)


if __name__ == "__main__":
    main()
