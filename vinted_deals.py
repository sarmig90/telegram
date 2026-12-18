import base64
import html
import io
import json
import logging
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests
from PIL import Image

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
MIN_AI_SCORE = int(os.getenv("MIN_AI_SCORE") or "7")
MAX_AI_AUDITS_PER_RUN = int(os.getenv("MAX_AI_AUDITS_PER_RUN") or "8")
MAX_ALERTS_PER_RUN = int(os.getenv("MAX_ALERTS_PER_RUN") or "5")
RE_ALERT_PRICE_DROP_RATIO = 0.15  # Volta a alertar se o mesmo ID baixar >= 15%

DRY_RUN = (os.getenv("DRY_RUN") or "false").lower() == "true"
IGNORE_SEEN = (os.getenv("IGNORE_SEEN") or "false").lower() == "true"

TG_API = f"https://api.telegram.org/bot{BOT_TOKEN}"
HTTP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "pt-PT,pt;q=0.9,en;q=0.8",
}

# Hierarquia de estados na Vinted (PT / EN / ES / FR / IT)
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

# Rejeição global de artigos com defeitos/burlas/marcas excluídas
GLOBAL_BLACKLIST_WORDS = (
    "para peças", "caixa vazia", "réplica", "replica", "imitação", "imitacao",
    "falso", "fake", "estragado", "rasgado", "queimado", "manchado", "descosido",
    "uniqlo", "calvin klein",
)

# Padrões típicos de tamanhos femininos na Vinted (ex.: "L / 40", "40 / L")
WOMENS_SIZE_PATTERNS = (
    r"\bl\s*/\s*40\b",
    r"\b40\s*/\s*l\b",
    r"\b38\s*/\s*m\b",
    r"\b42\s*/\s*xl\b",
)

_GEMINI_MODELS_CACHE: list[str] | None = None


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
    # Mantém apenas os últimos 3000 IDs mais recentes para o JSON não crescer indefinidamente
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


# =============================================================================
# 2. CLIENTE TELEGRAM (APENAS ENVIO — SEM GETUPDATES PARA NÃO COLIDIR COM VENDAS)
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


def send_deal_alert(
    watch: dict[str, Any],
    item: dict[str, Any],
    audit: dict[str, Any],
    photo_bytes: bytes | None,
) -> None:
    price = float(item["price"])
    landed = calculate_landed_cost(price)
    ref = float(watch.get("market_ref_price") or 0)
    disc_pct = int(round((1.0 - (landed / ref)) * 100)) if ref > landed else 0
    disc_tag = f" · -{disc_pct}%" if disc_pct > 0 else ""

    meta_parts = [p for p in (item.get("brand"), item.get("size"), item.get("condition")) if p]
    meta_line = f"<i>{html.escape(' · '.join(meta_parts))}</i>\n" if meta_parts else ""

    caption = (
        f"<b>🛍️ ACHADO COMPRA{disc_tag} | IA {audit['score']}/10</b>\n"
        f"<b>{html.escape(item['title'])}</b>\n"
        f"{meta_line}"
        f"• <b>Anunciado:</b> {price:.2f} € | <b>À porta:</b> ~{landed:.2f} €"
        + (f" (ref.: ~{ref:.0f} €)" if ref > 0 else "")
        + f"\n• <b>Pesquisa:</b> {html.escape(watch['name'])}\n"
        f"• <b>IA ({html.escape(audit['source'])}):</b> {html.escape(audit['verdict'])}"
    )
    if audit.get("fit_note"):
        caption += f"\n• <b>Nota:</b> <i>{html.escape(audit['fit_note'])}</i>"

    # Botão puramente de URL (não gera callback_query, zero interferência com o bot de vendas)
    reply_markup = {
        "inline_keyboard": [
            [{"text": "🛒 Abrir na Vinted", "url": item["url"]}]
        ]
    }

    if DRY_RUN:
        log.info("[DRY_RUN] ALERTA -> %s", caption.replace("\n", " | ")[:260])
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
        return []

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
    # Rejeita explicitamente tamanhos femininos típicos (ex.: "L / 40")
    for pat in WOMENS_SIZE_PATTERNS:
        if re.search(pat, norm):
            return False
    allowed_lower = {s.strip().lower() for s in allowed_sizes}
    if norm in allowed_lower:
        return True
    # Aceita variantes como "L (50)" mas rejeita "XL" ou "XXL" quando o alvo é "L"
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

    haystack = " ".join(
        [
            item.get("title", ""),
            item.get("description", ""),
            item.get("brand", ""),
            item.get("url", ""),
        ]
    ).lower()

    # Blacklist global e da pesquisa
    for bad in GLOBAL_BLACKLIST_WORDS:
        if bad in haystack:
            return False, f"blacklist global ({bad})"
    for bad in watch.get("exclude_words") or []:
        if bad.lower() in haystack:
            return False, f"palavra excluída ({bad})"
    for bad_b in watch.get("exclude_brands") or []:
        if bad_b.lower() in (item.get("brand") or "").lower():
            return False, f"marca excluída ({bad_b})"

    # Marca obrigatória (quando o campo marca vem preenchido ou no título)
    req_brands = [b.lower() for b in (watch.get("required_brands") or [])]
    if req_brands:
        brand_hay = f"{item.get('brand', '')} {item.get('title', '')}".lower()
        if not any(rb in brand_hay for rb in req_brands):
            return False, f"marca fora do alvo ({item.get('brand') or 'vazia'})"

    # Tamanho
    if not size_matches_watch(item.get("size", ""), watch.get("allowed_sizes") or []):
        return False, f"tamanho incompatível ({item.get('size')})"

    # Estado mínimo
    if not condition_meets_min(item.get("condition", ""), watch.get("min_condition", "")):
        return False, f"estado abaixo do mínimo ({item.get('condition')})"

    return True, "ok"


# =============================================================================
# 5. AUDITORIA IA MULTIMODAL (ANTI-RUÍDO, ANTI-BURLA E ESTILO PESSOAL)
# =============================================================================
def download_cover_jpeg(url: str) -> bytes | None:
    if not url:
        return None
    try:
        r = requests.get(url, headers=HTTP_HEADERS, timeout=20)
        r.raise_for_status()
        with Image.open(io.BytesIO(r.content)) as img:
            rgb = img.convert("RGB")
            rgb.thumbnail((900, 900))
            out = io.BytesIO()
            rgb.save(out, format="JPEG", quality=84, optimize=True)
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
    preferred, fallback = [], []
    for m in resp.json().get("models", []):
        name = m.get("name", "").replace("models/", "")
        if "generateContent" not in m.get("supportedGenerationMethods", []):
            continue
        low = name.lower()
        if any(b in low for b in ("tts", "image", "audio", "embedding", "veo", "aqa", "omni", "robotics")):
            continue
        if "gemini" in low and "flash" in low:
            preferred.append(name)
        elif "gemini" in low:
            fallback.append(name)

    def score(n: str) -> tuple[int, int, str]:
        return (0 if any(t in n for t in ("exp", "preview", "thinking")) else 1, 0 if "lite" in n else 1, n)

    preferred.sort(key=score, reverse=True)
    fallback.sort(key=score, reverse=True)
    _GEMINI_MODELS_CACHE = (preferred + fallback)[:3] or ["gemini-2.5-flash"]
    return _GEMINI_MODELS_CACHE


def call_gemini(prompt: str, photo_bytes: bytes | None) -> str:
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
    for model in discover_gemini_models():
        try:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
            resp = requests.post(
                url,
                params={"key": GEMINI_API_KEY},
                json={
                    "contents": [{"parts": parts}],
                    "generationConfig": {"temperature": 0.2, "responseMimeType": "application/json"},
                },
                timeout=60,
            )
            resp.raise_for_status()
            return "".join(p.get("text", "") for p in resp.json()["candidates"][0]["content"]["parts"])
        except Exception as exc:
            last_exc = exc
            log.warning("Gemini (%s) falhou: %s", model, exc)
    raise RuntimeError(f"Gemini falhou: {last_exc}")


def call_groq(prompt: str, photo_bytes: bytes | None) -> str:
    resp = requests.get(
        "https://api.groq.com/openai/v1/models",
        headers={"Authorization": f"Bearer {GROQ_API_KEY}"},
        timeout=20,
    )
    resp.raise_for_status()
    ids = [m["id"] for m in resp.json().get("data", []) if m.get("active", True)]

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
            m = [i for i in ids if pref in i.lower() and not any(b in i.lower() for b in ("whisper", "guard", "tts", "vision", "audio"))]
            if m:
                m.sort(reverse=True)
                model = m[0]
                break
        model = model or "llama-3.3-70b-versatile"

    if use_vision and photo_bytes:
        b64 = base64.b64encode(photo_bytes).decode("ascii")
        user_content: Any = [
            {"type": "text", "text": prompt},
            {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
        ]
    else:
        user_content = prompt

    body: dict[str, Any] = {
        "model": model,
        "temperature": 0.2,
        "messages": [
            {"role": "system", "content": "És um consultor rigoroso de compras na Vinted Portugal. Respondes apenas em JSON válido."},
            {"role": "user", "content": user_content},
        ],
    }
    if not use_vision:
        body["response_format"] = {"type": "json_object"}

    r = requests.post(
        "https://api.groq.com/openai/v1/chat/completions",
        headers={"Authorization": f"Bearer {GROQ_API_KEY}", "Content-Type": "application/json"},
        json=body,
        timeout=60,
    )
    r.raise_for_status()
    return r.json()["choices"][0]["message"]["content"]


def call_openrouter(prompt: str, photo_bytes: bytes | None) -> str:
    r = requests.post(
        "https://openrouter.ai/api/v1/chat/completions",
        headers={"Authorization": f"Bearer {OPENROUTER_API_KEY}", "Content-Type": "application/json"},
        json={
            "model": "openrouter/free",
            "temperature": 0.2,
            "messages": [
                {"role": "system", "content": "Responde apenas em JSON válido."},
                {"role": "user", "content": prompt},
            ],
        },
        timeout=60,
    )
    r.raise_for_status()
    return r.json()["choices"][0]["message"]["content"]


def audit_deal_with_ai(
    watch: dict[str, Any], item: dict[str, Any], photo_bytes: bytes | None
) -> dict[str, Any]:
    landed = calculate_landed_cost(float(item["price"]))
    ref = float(watch.get("market_ref_price") or 0)
    prompt = (
        "Avalia se este artigo da Vinted é um VERDADEIRO bom negócio para compra pessoal.\n\n"
        f"Critérios da missão ({watch['name']}):\n{watch.get('style_notes', '')}\n\n"
        f"Dados do anúncio:\n"
        f"- Título: {item['title']}\n"
        f"- Marca: {item.get('brand') or '(não indicada)'}\n"
        f"- Tamanho: {item.get('size') or '(não indicado)'}\n"
        f"- Estado: {item.get('condition') or '(não indicado)'}\n"
        f"- Preço listado: {item['price']:.2f} € | Custo real à porta: ~{landed:.2f} € | Referência mercado: ~{ref:.0f} €\n"
        f"- Descrição: {(item.get('description') or '(sem descrição)')[:350]}\n\n"
        "REGRAS DE REJEIÇÃO RIGOROSA (`approved = false`):\n"
        "1. Peça de mulher ou criança (mesmo que o título diga homem).\n"
        "2. Padrão chamativo (xadrez forte, flores, estampados), cor berrante ou logótipo grande no peito.\n"
        "3. Desgaste visível na foto (borboto, manchas, gola/punhos gastos, tecido desbotado) ou foto enganadora.\n"
        "4. Corte skinny apertado ou demasiado largo/oversized.\n"
        "5. Anúncio suspeito/incompleto ou preço enganador.\n\n"
        "Devolve APENAS JSON válido:\n"
        '{"approved": true/false, "score": 1 a 10, "risk": "baixo|medio|alto", '
        '"verdict": "Resumo objetivo PT-PT (máx 16 palavras)", '
        '"fit_note": "Se faltar medida axila-a-axila na descrição, escrever: Pedir medida axila-a-axila (alvo 53-55 cm); senão vazio"}'
    )

    use_photo = photo_bytes if watch.get("check_vision", True) else None
    providers = []
    if GEMINI_API_KEY:
        providers.append(("gemini", call_gemini))
    if GROQ_API_KEY:
        providers.append(("groq", call_groq))
    if OPENROUTER_API_KEY:
        providers.append(("openrouter", call_openrouter))

    for pname, fn in providers:
        try:
            raw = fn(prompt, use_photo)
            parsed = extract_json_payload(raw)
            if isinstance(parsed, dict) and "approved" in parsed:
                return {
                    "approved": bool(parsed.get("approved")),
                    "score": int(parsed.get("score") or 0),
                    "risk": str(parsed.get("risk") or "medio").lower().strip(),
                    "verdict": str(parsed.get("verdict") or "").strip()[:140],
                    "fit_note": str(parsed.get("fit_note") or "").strip()[:120],
                    "source": pname,
                }
        except Exception as exc:
            log.warning("IA '%s' falhou na auditoria de #%s: %s", pname, item["vinted_id"], exc)

    # Sem IA disponível: aprova apenas se desconto real >= 35% e risco baixo
    disc = (1.0 - landed / ref) if ref > 0 else 0.0
    return {
        "approved": disc >= 0.35,
        "score": 7 if disc >= 0.35 else 5,
        "risk": "medio",
        "verdict": "Passou filtros de preço, marca e estado (sem auditoria IA).",
        "fit_note": "Confirmar fotos e medida axila-a-axila (53-55 cm).",
        "source": "regras",
    }


# =============================================================================
# 6. ORQUESTRAÇÃO PRINCIPAL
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


def main() -> None:
    watches = load_watches()
    seen = load_seen()

    ai_audits_used = 0
    alerts_sent = 0
    total_scraped = 0

    for watch in watches:
        wname = watch.get("name", watch.get("id", "watch"))
        log.info("A pesquisar: %s", wname)
        try:
            items = fetch_watch_items_apify(watch)
        except Exception as exc:
            log.error("Erro Apify em '%s': %s", wname, exc)
            continue

        total_scraped += len(items)
        log.info("  -> %d anúncios recolhidos.", len(items))

        for item in items:
            vid = item["vinted_id"]
            price = float(item["price"])

            if not should_evaluate_item(vid, price, seen):
                continue

            # Regista imediatamente como visto (evita reprocessar lixo na execução seguinte)
            seen[vid] = {"ts": iso_now(), "price": price, "watch": watch.get("id", "")}

            ok, reason = passes_deterministic_filters(watch, item)
            if not ok:
                log.debug("  [SKIP] #%s (%s): %s", vid, item["title"][:35], reason)
                continue

            if ai_audits_used >= MAX_AI_AUDITS_PER_RUN or alerts_sent >= MAX_ALERTS_PER_RUN:
                log.info("Limite de auditorias/alertas por execução atingido.")
                break

            photo_bytes = download_cover_jpeg(item.get("cover_url", ""))
            audit = audit_deal_with_ai(watch, item, photo_bytes)
            ai_audits_used += 1

            log.info(
                "  [IA %s] #%s %r (%.2f €) -> approved=%s score=%d risk=%s | %s",
                audit["source"],
                vid,
                item["title"][:40],
                price,
                audit["approved"],
                audit["score"],
                audit["risk"],
                audit["verdict"],
            )

            if audit["approved"] and audit["score"] >= MIN_AI_SCORE and audit["risk"] != "alto":
                send_deal_alert(watch, item, audit, photo_bytes)
                alerts_sent += 1

    if not DRY_RUN:
        save_seen(seen)

    log.info(
        "Ciclo concluído: %d artigos lidos | %d auditados por IA | %d achados enviados (dry_run=%s).",
        total_scraped,
        ai_audits_used,
        alerts_sent,
        DRY_RUN,
    )


if __name__ == "__main__":
    main()
