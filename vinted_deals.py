import base64
import html
import io
import json
import logging
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests
from PIL import Image

from api_quota_tracker import QuotaTracker

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("vinted_deals")

# --- Configuração via Variáveis de Ambiente ---
BOT_TOKEN = os.environ["VINTED_BOT_TOKEN"].strip()
CHAT_ID = int(os.environ["TELEGRAM_CHAT_ID"].strip())
APIFY_TOKEN = os.environ["APIFY_API_TOKEN"].strip()
APIFY_ACTOR_ID = (
    os.getenv("APIFY_ACTOR_ID") or "epicscrapers~vinted-search-scraper"
).strip().replace("/", "~")

GEMINI_API_KEY = (os.getenv("GEMINI_API_KEY") or "").strip()
GROQ_API_KEY = (os.getenv("GROQ_API_KEY") or "").strip()
OPENROUTER_API_KEY = (os.getenv("OPENROUTER_API_KEY") or "").strip()
AI_GEMINI_MODEL = (os.getenv("AI_GEMINI_MODEL") or "").strip()
AI_GROQ_MODEL = (os.getenv("AI_GROQ_MODEL") or "").strip()

WATCHES_FILE = Path(os.getenv("WATCHES_FILE") or "vinted_watches.json")
SEEN_FILE = Path(os.getenv("SEEN_FILE") or "vinted_deals_seen.json")

ESTIMATED_SHIPPING_EUR = float(os.getenv("ESTIMATED_SHIPPING_EUR") or "3.50")
# Critério seletivo: envia no máximo o #1 melhor achado de toda a execução
MIN_DISCOUNT_PCT = float(os.getenv("MIN_DISCOUNT_PCT") or "0.35")
MIN_AI_SCORE = int(os.getenv("MIN_AI_SCORE") or "8")
MAX_AI_AUDITS_PER_WATCH = int(os.getenv("MAX_AI_AUDITS_PER_WATCH") or "2")
MAX_AI_AUDITS_PER_RUN = int(os.getenv("MAX_AI_AUDITS_PER_RUN") or "12")
MAX_ALERTS_PER_RUN = int(os.getenv("MAX_ALERTS_PER_RUN") or "1")
AI_PACE_SECONDS = float(os.getenv("AI_PACE_SECONDS") or "2.5")
RE_ALERT_PRICE_DROP_RATIO = 0.15  # Volta a avaliar se o mesmo ID baixar >= 15%
QUOTA_SUMMARY_UTC_HOUR = int(os.getenv("QUOTA_SUMMARY_UTC_HOUR") or "22")

DRY_RUN = (os.getenv("DRY_RUN") or "false").lower() == "true"
IGNORE_SEEN = (os.getenv("IGNORE_SEEN") or "false").lower() == "true"
SEND_QUOTA_SUMMARY = (os.getenv("SEND_QUOTA_SUMMARY") or "false").lower() == "true"

TG_API = f"https://api.telegram.org/bot{BOT_TOKEN}"
HTTP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "pt-PT,pt;q=0.9,en;q=0.8",
}

CONDITION_RANK: dict[str, int] = {
    "novo com etiquetas": 5,
    "new with tags": 5,
    "nuevo con etiquetas": 5,
    "neuf avec étiquette": 5,
    "nuovo con cartellino": 5,
    "novo sem etiquetas": 4,
    "new without tags": 4,
    "nuevo sin etiquetas": 4,
    "neuf sans étiquette": 4,
    "nuovo senza cartellino": 4,
    "muito bom": 3,
    "very good": 3,
    "muy bueno": 3,
    "très bon état": 3,
    "ottime": 3,
    "bom": 2,
    "good": 2,
    "bueno": 2,
    "bon état": 2,
    "buone": 2,
    "satisfatório": 1,
    "satisfactory": 1,
    "satisfactorio": 1,
    "satisfaisant": 1,
    "discrete": 1,
}

GLOBAL_BLACKLIST_WORDS = (
    "para peças", "caixa vazia", "réplica", "replica", "imitação", "imitacao",
    "falso", "fake", "estragado", "rasgado", "queimado", "manchado", "descosido",
    "uniqlo", "calvin klein",
)

WOMENS_SIZE_PATTERNS = (
    r"\bl\s*/\s*40\b",
    r"\b40\s*/\s*l\b",
    r"\b38\s*/\s*m\b",
    r"\b42\s*/\s*xl\b",
)

_GEMINI_MODELS_CACHE: list[str] | None = None
_EXHAUSTED_GEMINI_MODELS: set[str] = set()
_GROQ_MODELS_CACHE: list[str] | None = None
QUOTA: QuotaTracker | None = None


def _parse_int_header(headers: Any, key: str) -> int | None:
    try:
        val = headers.get(key)
        return int(val) if val is not None and str(val).strip() != "" else None
    except (ValueError, TypeError):
        return None


# =============================================================================
# 1. PERSISTÊNCIA E CUSTO REAL
# =============================================================================
def iso_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def load_watches() -> list[dict[str, Any]]:
    if not WATCHES_FILE.exists():
        raise FileNotFoundError(f"Ficheiro de pesquisas não encontrado: {WATCHES_FILE}")
    data = json.loads(WATCHES_FILE.read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise ValueError("vinted_watches.json tem de ser uma lista JSON.")
    return data


def load_seen() -> dict[str, dict[str, Any]]:
    if SEEN_FILE.exists():
        data = json.loads(SEEN_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    return {}


def save_seen(seen: dict[str, dict[str, Any]]) -> None:
    if len(seen) > 3000:
        ordered = sorted(
            seen.items(),
            key=lambda kv: kv[1].get("ts", ""),
            reverse=True,
        )[:3000]
        seen = dict(ordered)
    tmp = SEEN_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(seen, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(SEEN_FILE)


def calculate_landed_cost(listed_price: float) -> float:
    """Preço listado + Proteção de Comprador Vinted (0,70 € + 5%) + Portes estimados."""
    protection = 0.70 + (0.05 * listed_price)
    return round(listed_price + protection + ESTIMATED_SHIPPING_EUR, 2)


def calculate_discount_pct(listed_price: float, market_ref_price: float) -> float:
    if market_ref_price <= 0:
        return 0.0
    landed = calculate_landed_cost(listed_price)
    return max(0.0, 1.0 - (landed / market_ref_price))


# =============================================================================
# 2. CLIENTE TELEGRAM (APENAS ENVIO — ZERO CONFLITO COM BOT DE VENDAS)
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


def send_text_message(text: str, disable_notification: bool = False) -> None:
    if DRY_RUN:
        log.info("[DRY_RUN] sendMessage -> %s", text.replace("\n", " | ")[:300])
        return
    tg_post(
        "sendMessage",
        payload={
            "chat_id": CHAT_ID,
            "text": text[:4096],
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
            "disable_notification": disable_notification,
        },
    )


def send_deal_alert(
    watch: dict[str, Any],
    item: dict[str, Any],
    audit: dict[str, Any],
    photo_bytes: bytes | None,
    total_approved: int = 1,
) -> None:
    price = float(item["price"])
    landed = calculate_landed_cost(price)
    ref = float(watch.get("market_ref_price") or 0)
    disc_pct = int(round(calculate_discount_pct(price, ref) * 100))
    disc_tag = f" · -{disc_pct}%" if disc_pct > 0 else ""

    meta_parts = [p for p in (item.get("brand"), item.get("size"), item.get("condition")) if p]
    meta_line = f"<i>{html.escape(' · '.join(meta_parts))}</i>\n" if meta_parts else ""
    vis_tag = "👁️ " if audit.get("used_vision") else ""
    rank_note = f" (1.º de {total_approved} aprovados)" if total_approved > 1 else ""

    caption = (
        f"<b>🏆 MELHOR ACHADO{disc_tag} | IA {audit['score']}/10</b>{rank_note}\n"
        f"<b>{html.escape(item['title'])}</b>\n"
        f"{meta_line}"
        f"• <b>Anunciado:</b> {price:.2f} € | <b>À porta:</b> ~{landed:.2f} €"
        + (f" (ref.: ~{ref:.0f} €)" if ref > 0 else "")
        + f"\n• <b>Pesquisa:</b> {html.escape(watch['name'])}\n"
        f"• <b>{vis_tag}IA ({html.escape(audit['source'])}):</b> {html.escape(audit['verdict'])}"
    )
    if audit.get("fit_note"):
        caption += f"\n• <b>Nota:</b> <i>{html.escape(audit['fit_note'])}</i>"

    reply_markup = {
        "inline_keyboard": [
            [{"text": "🛒 Abrir na Vinted", "url": item["url"]}]
        ]
    }

    if DRY_RUN:
        log.info("[DRY_RUN] ALERTA VENCEDOR -> %s", caption.replace("\n", " | ")[:260])
        return

    if photo_bytes:
        try:
            tg_post(
                "sendPhoto",
                payload={
                    "chat_id": str(CHAT_ID),
                    "caption": caption[:1024],
                    "parse_mode": "HTML",
                    "reply_markup": json.dumps(reply_markup),
                },
                files={"photo": (f"deal_{item['vinted_id']}.jpg", photo_bytes, "image/jpeg")},
            )
            return
        except Exception as exc:
            log.warning("sendPhoto falhou para #%s (%s); a tentar sendMessage.", item["vinted_id"], exc)

    tg_post(
        "sendMessage",
        payload={
            "chat_id": CHAT_ID,
            "text": caption[:4096],
            "parse_mode": "HTML",
            "disable_web_page_preview": False,
            "reply_markup": reply_markup,
        },
    )


# =============================================================================
# 3. RECOLHA APIFY + NORMALIZAÇÃO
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
    return float(match.group(1).replace(",", ".")) if match else 0.0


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
    return ""


def extract_cover_url(raw_item: dict[str, Any]) -> str:
    for key in ("photos", "images", "imageUrls", "photoUrls"):
        val = raw_item.get(key)
        if isinstance(val, list) and val:
            first = val[0]
            if isinstance(first, str):
                return first
            if isinstance(first, dict):
                u = (
                    first.get("full_size_url")
                    or first.get("url")
                    or (first.get("high_resolution") or {}).get("url")
                )
                if u:
                    return u
    for key in ("photo", "image", "imageUrl"):
        val = raw_item.get(key)
        if isinstance(val, str):
            return val
        if isinstance(val, dict):
            u = val.get("full_size_url") or val.get("url")
            if u:
                return u
    return ""


def fetch_watch_items_apify(watch: dict[str, Any]) -> list[dict[str, Any]]:
    url = watch["url"]
    max_items = int(watch.get("max_items") or 15)
    endpoint = f"https://api.apify.com/v2/acts/{APIFY_ACTOR_ID}/run-sync-get-dataset-items"
    actor_input = {
        "urls": [url],
        "startUrls": [{"url": url}],
        "searchUrls": [url],
        "maxItems": max_items,
    }
    resp = requests.post(
        endpoint,
        params={"token": APIFY_TOKEN, "clean": "true"},
        json=actor_input,
        timeout=150,
    )
    resp.raise_for_status()
    raw_items = resp.json()
    if not isinstance(raw_items, list):
        if QUOTA:
            QUOTA.record_apify(0)
        return []

    if QUOTA:
        QUOTA.record_apify(len(raw_items))

    normalized: list[dict[str, Any]] = []
    for r in raw_items:
        vid = str(r.get("id") or r.get("itemId") or r.get("item_id") or "").strip()
        title = str(r.get("title") or "").strip()
        if not vid or not title:
            continue
        raw_cond = pick_text_field(r, "condition", "item_condition", "status")
        if raw_cond.upper() in ("ACTIVE", "SOLD", "DRAFT"):
            raw_cond = ""
        normalized.append(
            {
                "vinted_id": vid,
                "title": title,
                "description": pick_text_field(r, "description", "itemDescription", "item_description"),
                "brand": pick_text_field(r, "brand_title", "brand", "brandName", "brand_name"),
                "size": pick_text_field(r, "size_title", "size", "sizeName", "size_name"),
                "condition": raw_cond,
                "price": parse_price(
                    r.get("price") or r.get("price_numeric") or r.get("total_item_price")
                ),
                "favourites": int(
                    r.get("favourite_count") or r.get("favouriteCount") or r.get("favourites") or 0
                ),
                "url": str(r.get("url") or f"https://www.vinted.pt/items/{vid}"),
                "cover_url": extract_cover_url(r),
            }
        )
    return normalized


# =============================================================================
# 4. FILTROS DETERMINÍSTICOS (CUSTO IA = 0 €)
# =============================================================================
def condition_meets_min(item_cond: str, min_cond: str) -> bool:
    if not min_cond or not item_cond:
        return True
    min_rank = CONDITION_RANK.get(min_cond.lower().strip(), 0)
    item_rank = CONDITION_RANK.get(item_cond.lower().strip(), 3)
    return item_rank >= min_rank


def size_matches_watch(item_size: str, allowed_sizes: list[str]) -> bool:
    if not allowed_sizes or not item_size:
        return True
    norm = item_size.strip().lower()
    for pat in WOMENS_SIZE_PATTERNS:
        if re.search(pat, norm):
            return False
    allowed_lower = {s.strip().lower() for s in allowed_sizes}
    if norm in allowed_lower:
        return True
    tokens = re.findall(r"[a-z0-9]+", norm)
    if any(t in ("xs", "s", "m", "xl", "xxl", "xxxl", "2xl", "3xl") and t not in allowed_lower for t in tokens):
        return False
    return any(t in allowed_lower for t in tokens)


def passes_deterministic_filters(
    watch: dict[str, Any], item: dict[str, Any]
) -> tuple[bool, str]:
    price = float(item["price"])
    if price <= 0:
        return False, "preço inválido"

    landed = calculate_landed_cost(price)
    max_landed = float(watch["max_landed_price"])
    if landed > max_landed:
        return False, f"à porta {landed:.2f} € > teto {max_landed:.2f} €"

    ref = float(watch.get("market_ref_price") or 0)
    if ref > 0:
        disc = calculate_discount_pct(price, ref)
        if disc < MIN_DISCOUNT_PCT:
            return False, f"desconto real {disc*100:.0f}% < mínimo {MIN_DISCOUNT_PCT*100:.0f}%"

    title_low = item.get("title", "").lower()
    haystack = " ".join(
        [
            title_low,
            item.get("description", "").lower(),
            item.get("brand", "").lower(),
            item.get("url", "").lower(),
        ]
    )

    for bad in GLOBAL_BLACKLIST_WORDS:
        if bad in haystack:
            return False, f"blacklist global ({bad})"
    for bad in watch.get("exclude_words") or []:
        if bad.lower() in haystack:
            return False, f"palavra excluída ({bad})"
    for bad_b in watch.get("exclude_brands") or []:
        if bad_b.lower() in (item.get("brand") or "").lower():
            return False, f"marca excluída ({bad_b})"

    req_brands = [b.lower() for b in (watch.get("required_brands") or [])]
    if req_brands:
        brand_hay = f"{item.get('brand', '')} {title_low}".lower()
        if not any(rb in brand_hay for rb in req_brands):
            return False, f"marca fora do alvo ({item.get('brand') or 'vazia'})"

    must_any = [w.lower() for w in (watch.get("must_include_any") or [])]
    if must_any and not any(w in title_low for w in must_any):
        return False, "tipo de peça fora do alvo no título"

    if not size_matches_watch(item.get("size", ""), watch.get("allowed_sizes") or []):
        return False, f"tamanho incompatível ({item.get('size')})"

    if not condition_meets_min(item.get("condition", ""), watch.get("min_condition", "")):
        return False, f"estado abaixo do mínimo ({item.get('condition')})"

    return True, "ok"


# =============================================================================
# 5. AUDITORIA IA MULTIMODAL (RUBRICA EXIGENTE + ROTAÇÃO E TELEMETRIA DE QUOTAS)
# =============================================================================
def download_cover_jpeg(url: str) -> bytes | None:
    if not url:
        return None
    try:
        r = requests.get(url, headers=HTTP_HEADERS, timeout=20)
        r.raise_for_status()
        with Image.open(io.BytesIO(r.content)) as img:
            rgb = img.convert("RGB")
            rgb.thumbnail((800, 800))
            out = io.BytesIO()
            rgb.save(out, format="JPEG", quality=82, optimize=True)
            return out.getvalue()
    except Exception as exc:
        log.debug("Falha ao descarregar capa %s: %s", url[:60], exc)
        return None


def extract_json_payload(raw_text: str) -> Any:
    cleaned = raw_text.strip()
    fence = re.search(r"```(?:json)?\s*([\s\S]*?)```", cleaned)
    if fence:
        cleaned = fence.group(1).strip()
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        start, end = cleaned.find("{"), cleaned.rfind("}")
        if start != -1 and end > start:
            return json.loads(cleaned[start : end + 1])
        raise ValueError(f"JSON inválido: {raw_text[:200]}")


def discover_gemini_models() -> list[str]:
    global _GEMINI_MODELS_CACHE
    if AI_GEMINI_MODEL:
        return [AI_GEMINI_MODEL]
    if _GEMINI_MODELS_CACHE is not None:
        return _GEMINI_MODELS_CACHE

    resp = requests.get(
        "https://generativelanguage.googleapis.com/v1beta/models",
        params={"key": GEMINI_API_KEY},
        timeout=20,
    )
    resp.raise_for_status()
    candidates: list[str] = []
    for m in resp.json().get("models", []):
        name = m.get("name", "").replace("models/", "")
        if "generateContent" not in m.get("supportedGenerationMethods", []):
            continue
        low = name.lower()
        if any(
            b in low
            for b in ("tts", "image", "audio", "embedding", "veo", "aqa", "omni", "robotics", "latest", "exp", "thinking")
        ):
            continue
        if ("gemini" in low and "flash" in low) or ("gemma-4" in low):
            candidates.append(name)

    def score(n: str) -> tuple[int, int, str]:
        low = n.lower()
        is_lite = 2 if "flash-lite" in low else (1 if "flash" in low else 0)
        is_stable = 0 if "preview" in low else 1
        return (is_lite, is_stable, n)

    candidates.sort(key=score, reverse=True)
    _GEMINI_MODELS_CACHE = candidates[:4] or ["gemini-2.5-flash-lite", "gemini-2.5-flash"]
    log.info("Pool Gemini selecionado: %s", _GEMINI_MODELS_CACHE)
    return _GEMINI_MODELS_CACHE


def call_gemini(prompt: str, photo_bytes: bytes | None) -> tuple[str, bool]:
    available = [m for m in discover_gemini_models() if m not in _EXHAUSTED_GEMINI_MODELS]
    if not available:
        raise RuntimeError("Todos os modelos Gemini atingiram quota (429) nesta execução.")

    parts: list[dict[str, Any]] = [{"text": prompt}]
    if photo_bytes:
        parts.append(
            {
                "inline_data": {
                    "mime_type": "image/jpeg",
                    "data": base64.b64encode(photo_bytes).decode("ascii"),
                }
            }
        )

    last_exc: Exception | None = None
    for model in available:
        try:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
            resp = requests.post(
                url,
                params={"key": GEMINI_API_KEY},
                json={
                    "contents": [{"parts": parts}],
                    "generationConfig": {"temperature": 0.2, "responseMimeType": "application/json"},
                },
                timeout=35,
            )
            if resp.status_code == 429:
                _EXHAUSTED_GEMINI_MODELS.add(model)
                if QUOTA:
                    QUOTA.record_ai("gemini", model, ok=False, is_429=True)
                log.warning("Gemini (%s) em 429 — retirado da rotação nesta execução.", model)
                continue
            resp.raise_for_status()
            body = resp.json()
            tokens = int((body.get("usageMetadata") or {}).get("totalTokenCount") or 0)
            if QUOTA:
                QUOTA.record_ai("gemini", model, ok=True, tokens=tokens)
            text = "".join(p.get("text", "") for p in body["candidates"][0]["content"]["parts"])
            return text, bool(photo_bytes)
        except Exception as exc:
            last_exc = exc
            if QUOTA:
                QUOTA.record_ai("gemini", model, ok=False, is_429=("429" in str(exc)))
            log.warning("Gemini (%s) falhou: %s", model, exc)
    raise RuntimeError(f"Gemini falhou: {last_exc}")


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


def call_groq(prompt_vision: str, prompt_text_only: str, photo_bytes: bytes | None) -> tuple[str, bool]:
    ids = get_groq_models()
    use_vision = False
    model = AI_GROQ_MODEL

    if photo_bytes:
        v_models = [
            i for i in ids
            if any(k in i.lower() for k in ("llama-4", "scout", "maverick", "vision", "vl"))
            and not any(b in i.lower() for b in ("whisper", "guard", "tts", "audio"))
        ]
        if v_models:
            v_models.sort(reverse=True)
            model = v_models[0]
            use_vision = True

    if not model:
        for pref in ("qwen", "llama-3.3-70b", "llama"):
            m = [
                i for i in ids
                if pref in i.lower()
                and not any(b in i.lower() for b in ("whisper", "guard", "tts", "vision", "audio"))
            ]
            if m:
                m.sort(reverse=True)
                model = m[0]
                break
        model = model or "llama-3.3-70b-versatile"

    if use_vision and photo_bytes:
        b64 = base64.b64encode(photo_bytes).decode("ascii")
        user_content: Any = [
            {"type": "text", "text": prompt_vision},
            {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
        ]
    else:
        user_content = prompt_text_only

    body: dict[str, Any] = {
        "model": model,
        "temperature": 0.2,
        "messages": [
            {"role": "system", "content": "És um curador extremamente exigente de compras na Vinted Portugal. Respondes apenas em JSON válido."},
            {"role": "user", "content": user_content},
        ],
    }
    if not use_vision:
        body["response_format"] = {"type": "json_object"}

    r = requests.post(
        "https://api.groq.com/openai/v1/chat/completions",
        headers={"Authorization": f"Bearer {GROQ_API_KEY}", "Content-Type": "application/json"},
        json=body,
        timeout=45,
    )
    rpd_rem = _parse_int_header(r.headers, "x-ratelimit-remaining-requests")
    rpd_lim = _parse_int_header(r.headers, "x-ratelimit-limit-requests")
    if r.status_code == 429:
        if QUOTA:
            QUOTA.record_ai("groq", model, ok=False, is_429=True, rpd_remaining=rpd_rem, rpd_limit=rpd_lim)
        r.raise_for_status()
    if not r.ok:
        if QUOTA:
            QUOTA.record_ai("groq", model, ok=False, rpd_remaining=rpd_rem, rpd_limit=rpd_lim)
        r.raise_for_status()

    data = r.json()
    tokens = int((data.get("usage") or {}).get("total_tokens") or 0)
    if QUOTA:
        QUOTA.record_ai("groq", model, ok=True, tokens=tokens, rpd_remaining=rpd_rem, rpd_limit=rpd_lim)
    return data["choices"][0]["message"]["content"], use_vision


def call_openrouter(prompt_text_only: str) -> tuple[str, bool]:
    model = "openrouter/free"
    r = requests.post(
        "https://openrouter.ai/api/v1/chat/completions",
        headers={"Authorization": f"Bearer {OPENROUTER_API_KEY}", "Content-Type": "application/json"},
        json={
            "model": model,
            "temperature": 0.2,
            "messages": [
                {"role": "system", "content": "Responde apenas em JSON válido."},
                {"role": "user", "content": prompt_text_only},
            ],
        },
        timeout=45,
    )
    if r.status_code == 429:
        if QUOTA:
            QUOTA.record_ai("openrouter", model, ok=False, is_429=True)
        r.raise_for_status()
    if not r.ok:
        if QUOTA:
            QUOTA.record_ai("openrouter", model, ok=False)
        r.raise_for_status()

    data = r.json()
    tokens = int((data.get("usage") or {}).get("total_tokens") or 0)
    if QUOTA:
        QUOTA.record_ai("openrouter", model, ok=True, tokens=tokens)
    return data["choices"][0]["message"]["content"], False


def build_audit_prompts(watch: dict[str, Any], item: dict[str, Any]) -> tuple[str, str]:
    landed = calculate_landed_cost(float(item["price"]))
    ref = float(watch.get("market_ref_price") or 0)
    desc_text = (item.get("description") or "").strip() or "(não extraída na grelha de pesquisa — normal na Vinted)"

    base = (
        "És extremamente seletivo: o utilizador só quer ser incomodado para oportunidades realmente fora da curva.\n\n"
        f"Critérios da missão ({watch['name']}):\n{watch.get('style_notes', '')}\n\n"
        f"Dados do anúncio:\n"
        f"- Título: {item['title']}\n"
        f"- Marca: {item.get('brand') or '(não indicada)'}\n"
        f"- Tamanho: {item.get('size') or '(não indicado)'}\n"
        f"- Estado declarado: {item.get('condition') or '(não indicado)'}\n"
        f"- Preço listado: {item['price']:.2f} € | Custo real à porta: ~{landed:.2f} € | Referência mercado: ~{ref:.0f} €\n"
        f"- Descrição: {desc_text[:350]}\n\n"
        "ESCALA RIGOROSA DE PONTUAÇÃO (`score`):\n"
        "- 1 a 5: Rejeitar (peça errada, estilo desadequado, desgaste ou preço normal).\n"
        "- 6 a 7: Negócio razoável/comum mas dispensável (NÃO merece alerta).\n"
        "- 8: Muito bom achado (peça sóbria, limpa, excelente estado aparente e desconto claro).\n"
        "- 9: Excelente oportunidade (material nobre como 100% lã/merino/caxemira/Oxford denso ou estado como novo a preço de saldo).\n"
        "- 10: Oportunidade rara / imperdível (novo com etiqueta ou peça de gama superior a preço simbólico).\n\n"
        "NOTA: Na recolha da Vinted a descrição muitas vezes não vem preenchida; não penalizes risco para 'alto' "
        "apenas por faltar descrição ou medidas — indica em `fit_note` para confirmar medidas.\n\n"
    )

    schema = (
        "Devolve APENAS JSON válido:\n"
        '{"approved": true/false, "score": 1 a 10, "risk": "baixo|medio|alto", '
        '"verdict": "Resumo objetivo PT-PT (máx 16 palavras)", '
        '"fit_note": "Se faltarem medidas, escrever: Confirmar medidas (alvo 53-55 cm axila-a-axila); senão vazio"}'
    )

    vision_rules = (
        "REGRAS DE REJEIÇÃO VISUAL E TEXTUAL (`approved = false`):\n"
        "1. Tipo de peça errado para a missão ou peça de mulher/criança.\n"
        "2. Padrão chamativo visível na foto (riscas fortes, xadrez, flores, estampados), cor berrante, cotoveleiras contrastantes ou logótipo grande.\n"
        "3. Desgaste visível na foto (borboto, manchas, gola/punhos gastos, tecido muito amachucado/desbotado).\n"
        "4. Corte skinny apertado ou demasiado largo/oversized.\n\n"
    )

    text_only_rules = (
        "ESTÁS EM MODO APENAS TEXTO (foto não anexada). Não rejeites por falta de foto nem de descrição.\n"
        "Aprova (`approved = true`, score 8, risk 'medio') apenas se marca, peça, estado e preço representarem uma "
        "poupança muito forte; caso contrário dá score <= 7.\n\n"
    )

    return base + vision_rules + schema, base + text_only_rules + schema


def audit_deal_with_ai(
    watch: dict[str, Any], item: dict[str, Any], photo_bytes: bytes | None
) -> dict[str, Any]:
    prompt_vision, prompt_text_only = build_audit_prompts(watch, item)
    use_photo = photo_bytes if watch.get("check_vision", True) else None

    if GEMINI_API_KEY:
        try:
            raw, used_vis = call_gemini(prompt_vision if use_photo else prompt_text_only, use_photo)
            parsed = extract_json_payload(raw)
            if isinstance(parsed, dict) and "approved" in parsed:
                return _format_audit(parsed, "gemini", used_vis)
        except Exception as exc:
            log.warning("IA 'gemini' falhou em #%s: %s", item["vinted_id"], exc)

    if GROQ_API_KEY:
        try:
            raw, used_vis = call_groq(prompt_vision, prompt_text_only, use_photo)
            parsed = extract_json_payload(raw)
            if isinstance(parsed, dict) and "approved" in parsed:
                return _format_audit(parsed, "groq", used_vis)
        except Exception as exc:
            log.warning("IA 'groq' falhou em #%s: %s", item["vinted_id"], exc)

    if OPENROUTER_API_KEY:
        try:
            raw, used_vis = call_openrouter(prompt_text_only)
            parsed = extract_json_payload(raw)
            if isinstance(parsed, dict) and "approved" in parsed:
                return _format_audit(parsed, "openrouter", used_vis)
        except Exception as exc:
            log.warning("IA 'openrouter' falhou em #%s: %s", item["vinted_id"], exc)

    disc = calculate_discount_pct(float(item["price"]), float(watch.get("market_ref_price") or 0))
    return {
        "approved": disc >= 0.50,
        "score": 8 if disc >= 0.50 else 6,
        "risk": "medio",
        "verdict": "Passou filtros rígidos com desconto elevado (fallback sem IA).",
        "fit_note": "Confirmar fotos e medida axila-a-axila (53-55 cm).",
        "source": "regras",
        "used_vision": False,
    }


def _format_audit(parsed: dict[str, Any], source: str, used_vision: bool) -> dict[str, Any]:
    verdict = str(parsed.get("verdict") or "").strip()[:140]
    fit_note = str(parsed.get("fit_note") or "").strip()[:120]
    if not used_vision and not fit_note:
        fit_note = "Confirmar foto/padrão e medida axila-a-axila (53-55 cm) no link."
    return {
        "approved": bool(parsed.get("approved")),
        "score": int(parsed.get("score") or 0),
        "risk": str(parsed.get("risk") or "medio").lower().strip(),
        "verdict": verdict,
        "fit_note": fit_note,
        "source": source,
        "used_vision": used_vision,
    }


# =============================================================================
# 6. RANKING GLOBAL, RESUMO DIÁRIO DE QUOTAS E ORQUESTRAÇÃO
# =============================================================================
def should_evaluate_item(
    vid: str, price: float, seen: dict[str, dict[str, Any]]
) -> bool:
    if IGNORE_SEEN or vid not in seen:
        return True
    prev_price = float(seen[vid].get("price") or 0)
    if prev_price > 0 and price <= prev_price * (1.0 - RE_ALERT_PRICE_DROP_RATIO):
        log.info("Queda relevante de preço em #%s: %.2f € -> %.2f €", vid, prev_price, price)
        return True
    return False


def rank_approved_deals(approved_pool: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(
        approved_pool,
        key=lambda d: (
            int(d["audit"]["score"]),
            1 if d["audit"]["risk"] == "baixo" else 0,
            1 if d["audit"].get("used_vision") else 0,
            round(float(d["discount_pct"]), 4),
            -calculate_landed_cost(float(d["item"]["price"])),
        ),
        reverse=True,
    )


def main() -> None:
    global QUOTA
    QUOTA = QuotaTracker(
        script_name="vinted_deals",
        apify_token=APIFY_TOKEN,
        dry_run=DRY_RUN,
    )

    watches = load_watches()
    seen = load_seen()

    ai_audits_used = 0
    total_scraped = 0
    approved_pool: list[dict[str, Any]] = []

    for watch in watches:
        if ai_audits_used >= MAX_AI_AUDITS_PER_RUN:
            log.info("Teto global de auditorias IA atingido; restantes pesquisas ficam para o próximo ciclo.")
            break

        wname = watch.get("name", watch.get("id", "watch"))
        log.info("A pesquisar: %s", wname)
        try:
            items = fetch_watch_items_apify(watch)
        except Exception as exc:
            log.error("Erro Apify em '%s': %s", wname, exc)
            continue

        total_scraped += len(items)
        log.info("  -> %d anúncios recolhidos.", len(items))

        candidates: list[dict[str, Any]] = []
        for item in items:
            vid = item["vinted_id"]
            price = float(item["price"])
            if not should_evaluate_item(vid, price, seen):
                continue

            ok, reason = passes_deterministic_filters(watch, item)
            if not ok:
                seen[vid] = {"ts": iso_now(), "price": price, "watch": watch.get("id", "")}
                log.debug("  [SKIP] #%s (%s): %s", vid, item["title"][:35], reason)
                continue

            candidates.append(item)

        ref = float(watch.get("market_ref_price") or 0)
        candidates.sort(
            key=lambda x: (
                -calculate_discount_pct(float(x["price"]), ref),
                float(x["price"]),
            )
        )

        watch_audits = 0
        for item in candidates:
            if watch_audits >= MAX_AI_AUDITS_PER_WATCH or ai_audits_used >= MAX_AI_AUDITS_PER_RUN:
                break

            vid = item["vinted_id"]
            price = float(item["price"])
            seen[vid] = {"ts": iso_now(), "price": price, "watch": watch.get("id", "")}

            if ai_audits_used > 0 and AI_PACE_SECONDS > 0:
                time.sleep(AI_PACE_SECONDS)

            photo_bytes = download_cover_jpeg(item.get("cover_url", ""))
            audit = audit_deal_with_ai(watch, item, photo_bytes)
            ai_audits_used += 1
            watch_audits += 1

            disc = calculate_discount_pct(price, ref)
            log.info(
                "  [IA %s%s] #%s %r (%.2f € | -%.0f%%) -> approved=%s score=%d risk=%s | %s",
                audit["source"],
                "+visão" if audit["used_vision"] else "",
                vid,
                item["title"][:40],
                price,
                disc * 100,
                audit["approved"],
                audit["score"],
                audit["risk"],
                audit["verdict"],
            )

            if audit["approved"] and audit["score"] >= MIN_AI_SCORE and audit["risk"] != "alto":
                approved_pool.append(
                    {
                        "watch": watch,
                        "item": item,
                        "audit": audit,
                        "photo_bytes": photo_bytes,
                        "discount_pct": disc,
                    }
                )

    ranked = rank_approved_deals(approved_pool)
    winners = ranked[:MAX_ALERTS_PER_RUN]
    discarded = ranked[MAX_ALERTS_PER_RUN:]

    for w in winners:
        send_deal_alert(
            w["watch"],
            w["item"],
            w["audit"],
            w["photo_bytes"],
            total_approved=len(ranked),
        )

    for idx, d in enumerate(discarded, start=2):
        log.info(
            "  [DESCARTADO #%d] #%s %r (%.2f € | IA %d/10 | -%.0f%%) — fora do Top %d.",
            idx,
            d["item"]["vinted_id"],
            d["item"]["title"][:40],
            float(d["item"]["price"]),
            d["audit"]["score"],
            d["discount_pct"] * 100,
            MAX_ALERTS_PER_RUN,
        )

    # Envia o resumo diário consolidado de quotas no último ciclo do dia (>= 22h UTC) ou sob pedido manual
    if QUOTA.should_send_daily_summary(
        force=SEND_QUOTA_SUMMARY, min_utc_hour=QUOTA_SUMMARY_UTC_HOUR
    ):
        summary_html = QUOTA.build_daily_summary_html(
            apify_token=APIFY_TOKEN,
            openrouter_key=OPENROUTER_API_KEY,
        )
        send_text_message(summary_html, disable_notification=True)
        QUOTA.mark_summary_sent()
        log.info("Resumo diário de quotas API enviado.")

    if not DRY_RUN:
        save_seen(seen)
        QUOTA.save()

    log.info(
        "Ciclo concluído: %d artigos lidos | %d auditados por IA | %d aprovados | %d enviado(s) (dry_run=%s).",
        total_scraped,
        ai_audits_used,
        len(ranked),
        len(winners),
        DRY_RUN,
    )


if __name__ == "__main__":
    main()
