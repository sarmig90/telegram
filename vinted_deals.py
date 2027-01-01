import base64
import hashlib
import html
import unicodedata
import io
import json
import logging
import os
import re
import sys
import time
from datetime import date, datetime, timedelta, timezone
try:
    from zoneinfo import ZoneInfo
except ImportError:
    ZoneInfo = None  # type: ignore[assignment]
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlparse

import requests
from PIL import Image

try:
    from curl_cffi import requests as cffi_requests
except ImportError:
    cffi_requests = None

from api_quota_tracker import QuotaTracker, fetch_apify_limits
from ai_auditor_core import (
    FP_REASON_LABELS,
    FeedbackStore,
    MultiProviderAIClient,
    TwoStageAuditPipeline,
    build_vinted_system_prompt,
    encode_jpeg_bytes,
    encode_photo_batch,
    load_shared_ai_config,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("vinted_deals")

# --- Configuração via Variáveis de Ambiente ---
BOT_TOKEN = os.environ["VINTED_BOT_TOKEN"].strip()
CHAT_ID = int(os.environ["TELEGRAM_CHAT_ID"].strip())

# Chaves opcionais de Unblockers gratuitos (Camada 2 — antes da Apify)
ZENROWS_API_KEY = (os.getenv("ZENROWS_API_KEY") or "").strip()
SCRAPINGANT_API_KEY = (os.getenv("SCRAPINGANT_API_KEY") or "").strip()
SCRAPEDO_API_KEY = (os.getenv("SCRAPEDO_API_KEY") or "").strip()

# Pool de tokens Apify (Camada 3 — último recurso)
APIFY_TOKENS: list[str] = [
    t.strip()
    for t in (
        os.getenv("APIFY_API_TOKEN") or "",
        os.getenv("APIFY_API_TOKEN_2") or "",
        os.getenv("APIFY_API_TOKEN_3") or "",
    )
    if t and t.strip()
]
APIFY_TOKEN = APIFY_TOKENS[0] if APIFY_TOKENS else ""
APIFY_ACTOR_ID = (
    os.getenv("APIFY_ACTOR_ID") or "epicscrapers~vinted-search-scraper"
).strip().replace("/", "~")

# Modo de recolha: auto (Direto $0 -> ZenRows/ScrapingAnt/Scrape.do -> Apify), direct_only, free_proxies_only, apify_only
SCRAPER_MODE = (os.getenv("SCRAPER_MODE") or "auto").strip().lower()
APIFY_RESERVE_USD = float(os.getenv("APIFY_RESERVE_USD") or "0.85")
_max_apify_day_env = (os.getenv("MAX_APIFY_DEALS_CALLS_PER_DAY") or "").strip()
MAX_APIFY_DEALS_CALLS_PER_DAY = (
    int(_max_apify_day_env) if _max_apify_day_env else max(4, 4 * max(1, len(APIFY_TOKENS)))
)
# 15 corridas/dia (08h17–22h17 UTC): em Direto ($0) varre as 4 marcas; em fallback (proxies/Apify)
# limita a 2 marcas/corrida e trava os proxies gratuitos no teto diário para nunca rebentar a quota mensal (~320/mês)
MAX_WATCHES_PER_RUN = int(os.getenv("MAX_WATCHES_PER_RUN") or "2")
MAX_APIFY_CALLS_PER_RUN = int(os.getenv("MAX_APIFY_CALLS_PER_RUN") or "2")
MAX_FREE_PROXY_CALLS_PER_RUN = int(os.getenv("MAX_FREE_PROXY_CALLS_PER_RUN") or "2")
MAX_FREE_PROXY_CALLS_PER_DAY = int(os.getenv("MAX_FREE_PROXY_CALLS_PER_DAY") or "10")

GEMINI_API_KEY = (os.getenv("GEMINI_API_KEY") or "").strip()
GROQ_API_KEY = (os.getenv("GROQ_API_KEY") or "").strip()
OPENROUTER_API_KEY = (os.getenv("OPENROUTER_API_KEY") or "").strip()
SAMBANOVA_API_KEY = (os.getenv("SAMBANOVA_API_KEY") or "").strip()
NVIDIA_API_KEY = (os.getenv("NVIDIA_API_KEY") or "").strip()
REQUESTY_API_KEY = (os.getenv("REQUESTY_API_KEY") or "").strip()
AI_GEMINI_MODEL = (os.getenv("AI_GEMINI_MODEL") or "").strip()
AI_GROQ_MODEL = (os.getenv("AI_GROQ_MODEL") or "").strip()
AI_REQUESTY_MODEL = (os.getenv("AI_REQUESTY_MODEL") or "google/gemma-4-31b-it").strip()

WATCHES_FILE = Path(os.getenv("WATCHES_FILE") or "vinted_watches.json")
SEEN_FILE = Path(os.getenv("SEEN_FILE") or "vinted_deals_seen.json")
FILTERS_FILE = Path(os.getenv("FILTERS_FILE") or "filters.json")
FEEDBACK_FILE = Path(os.getenv("FEEDBACK_FILE") or "vinted_deals_feedback.json")
SHARED_AI_CONFIG = load_shared_ai_config(FILTERS_FILE)

# Configuração IA dedicada ao Radar Vinted (desacoplada de filters.json, que fica exclusivo do monitor.py)
VINTED_STAGE1_GEMINI_PRIORITY: tuple[str, ...] = (
    "gemini-3.1-flash-lite",
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite-preview",
)
VINTED_STAGE2_PRIORITY_VERIFIERS: tuple[str, ...] = (
    "gemini-3.8-flash",
    "gemini-4-hydrogen",
    "gemini-3.6-flash",
    "gemini-helium",
)
VINTED_STAGE2_VERIFIER_MODELS: tuple[str, ...] = (
    "requesty:google/gemma-4-31b-it",
)
VINTED_STAGE2_FALLBACK_VERIFIERS: tuple[str, ...] = (
    "gemini-3.1-flash-lite",
    "openrouter:openrouter/free",
)
VINTED_EXTERNAL_VISION_MODELS: tuple[str, ...] = (
    "requesty:google/gemma-4-31b-it",
)
VINTED_STAGE2_GEMINI_TIMEOUT = max(15, int(os.getenv("VINTED_STAGE2_GEMINI_TIMEOUT") or "65"))
VINTED_REQUESTY_TIMEOUT = max(15, int(os.getenv("VINTED_REQUESTY_TIMEOUT") or "70"))
VINTED_OPENROUTER_TIMEOUT = max(15, int(os.getenv("VINTED_OPENROUTER_TIMEOUT") or "45"))
VINTED_VERIFIER_THINKING_LEVEL = (os.getenv("VINTED_VERIFIER_THINKING_LEVEL") or "LOW").strip().upper()


def build_vinted_ai_config() -> dict[str, Any]:
    """Constrói a configuração de visão dedicada ao Radar Vinted, independente de filters.json."""
    env_models_raw = (os.getenv("VINTED_STAGE2_MODELS") or "").strip()
    if env_models_raw:
        priority = [m.strip() for m in env_models_raw.split(",") if m.strip()]
        verifiers: list[str] = []
        fallbacks: list[str] = []
    else:
        priority = list(VINTED_STAGE2_PRIORITY_VERIFIERS)
        verifiers = list(VINTED_STAGE2_VERIFIER_MODELS)
        fallbacks = list(VINTED_STAGE2_FALLBACK_VERIFIERS)
    return {
        "stage1_models": list(VINTED_STAGE1_GEMINI_PRIORITY),
        "priority_verifiers": priority,
        "verifier_models": verifiers,
        "fallback_verifiers": fallbacks,
        "external_vision_enabled": True,
        "external_vision_models": list(VINTED_EXTERNAL_VISION_MODELS),
        "verifier_thinking_level": VINTED_VERIFIER_THINKING_LEVEL,
        "nvidia_enable_thinking": False,
        "gemini_timeout_seconds": VINTED_STAGE2_GEMINI_TIMEOUT,
        "requesty_timeout_seconds": VINTED_REQUESTY_TIMEOUT,
        "openrouter_timeout_seconds": VINTED_OPENROUTER_TIMEOUT,
        "sambanova_timeout_seconds": 45,
        "nvidia_timeout_seconds": 45,
        "raw": {},
    }


VINTED_AI_CONFIG = build_vinted_ai_config()

ESTIMATED_SHIPPING_EUR = float(os.getenv("ESTIMATED_SHIPPING_EUR") or "3.50")
MIN_DISCOUNT_PCT = float(os.getenv("MIN_DISCOUNT_PCT") or "0.35")
MIN_AI_SCORE = int(os.getenv("MIN_AI_SCORE") or "7")
# 1.º alerta aceita >= MIN_AI_SCORE (7/10); 2.º alerta na mesma corrida exige nota forte (>= 8/10)
EXTRA_ALERT_MIN_SCORE = int(os.getenv("EXTRA_ALERT_MIN_SCORE") or "8")
MAX_AI_AUDITS_PER_WATCH = int(os.getenv("MAX_AI_AUDITS_PER_WATCH") or "4")
MAX_AI_AUDITS_PER_RUN = int(os.getenv("MAX_AI_AUDITS_PER_RUN") or "18")
MAX_ALERTS_PER_RUN = int(os.getenv("MAX_ALERTS_PER_RUN") or "2")
MAX_AUDIT_PHOTOS = max(1, min(12, int(os.getenv("MAX_AUDIT_PHOTOS") or "10")))
MAX_DOOR_PRICE_POLO = float(os.getenv("MAX_DOOR_PRICE_POLO") or "20.0")
MAX_DOOR_PRICE_UNIQLO_BASIC = float(os.getenv("MAX_DOOR_PRICE_UNIQLO_BASIC") or "20.0")
MAX_DOOR_PRICE_GENERAL = float(os.getenv("MAX_DOOR_PRICE_GENERAL") or "24.0")
MAX_DOOR_PRICE_WOOL_NO_MEAS = float(os.getenv("MAX_DOOR_PRICE_WOOL_NO_MEAS") or "17.0")
MAX_DOOR_PRICE_NO_CARE_LABEL = float(os.getenv("MAX_DOOR_PRICE_NO_CARE_LABEL") or "15.0")
STRICT_CARE_LABEL_UNDER_15 = (os.getenv("STRICT_CARE_LABEL_UNDER_15") or "false").lower() == "true"
MAX_DOOR_PRICE_NO_CARE_OR_BACK = float(os.getenv("MAX_DOOR_PRICE_NO_CARE_OR_BACK") or "20.0")
MAX_ALERT_PHOTOS = max(1, min(10, int(os.getenv("MAX_ALERT_PHOTOS") or "10")))
AUDIT_IMAGE_MAX_DIM = int(os.getenv("AUDIT_IMAGE_MAX_DIM") or "768")
AUDIT_IMAGE_QUALITY = int(os.getenv("AUDIT_IMAGE_QUALITY") or "80")
STAGE2_VERIFIER_ENABLED = (os.getenv("STAGE2_VERIFIER_ENABLED") or "true").lower() == "true"
MAX_STAGE2_VERIFICATIONS_PER_RUN = max(0, int(os.getenv("MAX_STAGE2_VERIFICATIONS_PER_RUN") or "4"))
STAGE2_IMAGE_MAX_DIM = int(os.getenv("STAGE2_IMAGE_MAX_DIM") or "1024")
STAGE2_IMAGE_QUALITY = int(os.getenv("STAGE2_IMAGE_QUALITY") or "85")
USE_MODULAR_PROMPTS = (os.getenv("USE_MODULAR_PROMPTS") or "true").lower() == "true"
AI_TEMPERATURE = max(0.1, min(0.2, float(os.getenv("AI_TEMPERATURE") or "0.15")))
ENRICH_ITEM_DETAILS = (os.getenv("ENRICH_ITEM_DETAILS") or "true").lower() == "true"
ENRICH_ITEM_VIA_PROXY = (os.getenv("ENRICH_ITEM_VIA_PROXY") or "false").lower() == "true"
AI_PACE_SECONDS = float(os.getenv("AI_PACE_SECONDS") or "2.5")
GEMINI_DEMOTE_AFTER_5XX = max(1, int(os.getenv("GEMINI_DEMOTE_AFTER_5XX") or "2"))
GEMINI_REQUEST_TIMEOUT = max(10, int(os.getenv("GEMINI_REQUEST_TIMEOUT") or "50"))
GEMINI_POOL_SIZE = max(1, int(os.getenv("GEMINI_POOL_SIZE") or "4"))
GEMINI_BLOCKED_MODELS = frozenset({"gemini-2.5-flash-lite"})
RE_ALERT_PRICE_DROP_RATIO = 0.15
MAX_SEEN_ENTRIES = max(3000, int(os.getenv("MAX_SEEN_ENTRIES") or "10000"))
REPOST_DEDUP_DAYS = max(0, int(os.getenv("REPOST_DEDUP_DAYS") or "7"))
DEFAULT_ALLOWED_SELLER_COUNTRIES: tuple[str, ...] = ("PT", "ES", "FR", "IT", "BE", "NL", "LU")
_allowed_countries_env = (os.getenv("ALLOWED_SELLER_COUNTRIES") or "").strip()
if _allowed_countries_env.lower() in ("*", "all", "none", "off"):
    ALLOWED_SELLER_COUNTRIES: frozenset[str] = frozenset()
elif _allowed_countries_env:
    ALLOWED_SELLER_COUNTRIES = frozenset(
        tok.strip().upper()
        for tok in re.split(r"[,;\s]+", _allowed_countries_env)
        if tok.strip()
    )
else:
    ALLOWED_SELLER_COUNTRIES = frozenset(DEFAULT_ALLOWED_SELLER_COUNTRIES)
QUOTA_SUMMARY_UTC_HOUR = int(os.getenv("QUOTA_SUMMARY_UTC_HOUR") or "22")

DRY_RUN = (os.getenv("DRY_RUN") or "false").lower() == "true"
IGNORE_SEEN = (os.getenv("IGNORE_SEEN") or "false").lower() == "true"
SEND_QUOTA_SUMMARY = (os.getenv("SEND_QUOTA_SUMMARY") or "false").lower() == "true"
SEND_TODAY_LOG = (os.getenv("SEND_TODAY_LOG") or "false").lower() == "true"

VINTED_LOGS_DIR = (os.getenv("VINTED_LOGS_DIR") or "").strip()
LOG_RETENTION_DAYS = max(1, int(os.getenv("LOG_RETENTION_DAYS") or "30"))
LOG_TIMEZONE_NAME = (os.getenv("LOG_TIMEZONE") or "Europe/Lisbon").strip()
LOG_ALLOWED_CHAT_IDS: set[int] = {CHAT_ID}
for _cid_raw in (os.getenv("LOG_ALLOWED_CHAT_IDS") or "").split(","):
    _cid_s = _cid_raw.strip()
    if _cid_s and re.fullmatch(r"-?\d+", _cid_s):
        LOG_ALLOWED_CHAT_IDS.add(int(_cid_s))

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
    "super slim", "body fit", "extra slim", "muscle fit", "skinny fit", "custom slim fit", "custom slim", "kreuzlingen", "sonnenwiesenstr",
    "decote em v", "gola em v", "gola v", "v-neck", "v neck", "col v", "col en v",
    "cuello pico", "cuello en v", "cuello v", "scollo a v", "collo a v", "v hals", "v-hals",
    "loungewear", "pijama", "pyjama", "sleepwear", "homewear",
    "100% acrílico", "100% acrilico", "100% acrylic", "100% acrylique",
    "calvin klein slim",
)

WOMENS_SIZE_PATTERNS = (
    r"\bl\s*/\s*40\b",
    r"\b40\s*/\s*l\b",
    r"\b38\s*/\s*m\b",
    r"\bm\s*/\s*38\b",
    r"\b42\s*/\s*xl\b",
    r"\bxl\s*/\s*42\b",
)

PRE_AI_NOISE_PATTERNS = (
    r"\bw\s*(?:28|29|30|31|32|33)\b",
    r"\bl\s*(?:28|29|30)\b",
    r"\bconvient\s+l\b",
    r"\btaille\s+petit\b",
    r"\by2k\b",
    r"\bvintage\b",
)

AUDITOR_SYSTEM_PROMPT = """És um auditor rigoroso de vestuário masculino em segunda mão (Vinted). A tua função é eliminar falsos positivos reais (defeitos/desgaste, peça de senhora, tamanho errado, coleção antiga, sintéticos proibidos ou preço acima do teto), SEM rejeitar peças limpas apenas porque o vendedor não publicou medidas.

PERFIL DO COMPRADOR
- Corpo: Homem, 1,86 m, ~86 kg, tronco reto (peito 102 cm, cintura 101 cm).
- Tamanhos alvo:
  - Partes de cima: L masculino.
  - Camisas por tamanho de colarinho (EU): ESTRITAMENTE 41 ou 42 (<= 40 é S/M; >= 43 é XL/XXL — NUNCA consideres 43 aceitável), ou em polegadas `16½` (`16.5`) com manga `34/35` (rejeitar SEMPRE manga `32/33` ou colarinho <= `15½` / >= `17`).
  - Lacoste numérica: ESTRITAMENTE T5 / FR 5 (<= 4 é S/M; >= 6 é XL/XXL).
  - Calças: W34–W36 / L32–L34 (ver tabela obrigatória abaixo).
- TABELA OBRIGATÓRIA DE TAMANHOS DE CALÇAS (PROIBIDO ALUCINAR EQUIVALÊNCIAS):
  - PT/ES/FR (EU 2 dígitos — ex.: Sacoor Brothers, Massimo Dutti, marcas ibéricas/francesas):
    - 42 (ou <= 42) = W32 -> REJEITAR (pequeno demais; NUNCA afirmes que 42 equivale a W34).
    - 44 = W34 e 46 = W36 -> ACEITAR.
    - >= 48 -> REJEITAR (grande demais em PT/ES/FR).
  - Polegadas: aceitar APENAS W34, W35, W36; rejeitar <= W33 e >= W37.
  - Italiana: IT 48 (ou <= IT 48) = W32 -> REJEITAR; IT 50 = W34 e IT 52 = W36 -> ACEITAR; >= IT 54 -> REJEITAR.
- Medidas de referência (peça plana — limites físicos rígidos):
  - Partes de cima (`top` — malhas, camisas, sweatshirts, polos): peito axila a axila 53–58 cm (ideal 53–56 cm; rejeitar < 53 ou > 58); comprimento total 69–80 cm (rejeitar < 69 ou > 80); ombros >= 42 cm (ideal >= 44 cm).
  - Casacos exteriores (`outerwear` — blusões, bombers, acolchoados, blazers): peito exterior 56–63 cm (rejeitar < 56 ou > 63); comprimento nas costas >= 68 cm (rejeitar < 68).
  - Calças (`pants`): comprimento lateral (`outseam_cm`) >= 104 cm (rejeitar < 104); cintura plana (`waist_flat_cm`) compatível com W34–W36 (~43–47 cm); largura plana da coxa logo abaixo do gancho (`thigh_flat_cm`) >= 31 cm (rejeitar < 31).

REGRA DE HONESTIDADE VISUAL (ANTI-ALUCINAÇÃO)
- NUNCA adivinhes nem assumas texto de etiquetas desfocadas, cortadas ou ausentes.
- DISTINÇÃO OBRIGATÓRIA `collar_label` vs. `care_label`:
  - `collar_label` (`has_collar_label = true`): etiqueta na gola/cintura com marca, tamanho e país de fabrico (ex.: `GANT`, `L`, `MADE IN TURKEY`). **NÃO conta como etiqueta de composição.**
  - `care_label` (`has_readable_care_label = true`): etiqueta interior de cuidados/composição (habitualmente na costura lateral ou inferior), onde aparecem explicitamente as **fibras e percentagens** (transcreve literalmente em `composition_text` e `care_label_literal`).
  - Se apenas a `collar_label` for visível, se não houver foto da `care_label` ou se as percentagens estiverem desfocadas/cortadas, preenche OBRIGATORIAMENTE `has_readable_care_label = false` e `composition_text = null`.
- NUNCA inferir composição a partir do título, da DESCRIÇÃO DE TEXTO do vendedor, de texto de marketing na gola (ex.: "Premium Cotton", "Cotton Silk"), nem de etiquetas interiores que mostrem apenas marca, tamanho, código de barras, símbolos de lavagem, origem ("Made in Portugal") ou botões suplentes sem lista explícita de materiais/percentagens. Nesses casos, marca `material_confirmed` como "não legível" ou "não visível", `composition_text = null` e `has_readable_care_label = false`.
- NUNCA aproves (`approved = true`) uma peça a mais de 15,00 € à porta remetendo a validação da etiqueta de composição para pedido posterior ao vendedor. Em blazers, calças (`pants`, risco de poliéster) ou qualquer peça com preço à porta > 15,00 € sem etiqueta interior de composição legível (`has_readable_care_label = false` / `composition_text = null`), REJEITA de imediato em vez de assumir fibra natural. Em tops/casacos não-blazer limpos com preço à porta <= 15,00 €, a falta de etiqueta de composição mantém `has_readable_care_label = false`, `composition_text = null`, limita a nota a `score <= 7` e exige pedido da foto da etiqueta interior ao vendedor no `fit_note`.
- Só podes confirmar o tamanho se estiver nítido numa etiqueta.
- NUNCA afirmes que uma zona está "sem desgaste" se essa zona não aparecer nas fotografias (ex.: frente, punhos, axilas, ombros, cavas, forro ou costas).
- IGNORA qualquer preço de referência ("ref.") ou percentagem de desconto. Avalia o valor estritamente pelo PREÇO TOTAL À PORTA face ao material confirmado, estado real e preço de loja em saldo.

EXTRAÇÃO OBRIGATÓRIA DE DADOS
- Procura medidas em TODAS as fontes: fita métrica nas fotos, esquemas manuscritos fotografados e descrição de texto.
- LEITURA RIGOROSA DE FITAS MÉTRICAS NAS FOTOGRAFIAS:
  - Ler sempre no bordo físico do tecido: o valor medido corresponde estritamente ao centímetro onde TERMINA a extremidade do tecido (costura/bainha/margem lateral). NUNCA assumir um número destacado (ex.: dezenas a vermelho como 60, 70) que já esteja sobre o chão, mesa ou fundo fora da peça.
  - Validar o eixo e a origem (`0 cm`): largura de peito (`chest_cm`) medida a direito de axila a axila; comprimento (`length_cm`) medido na vertical desde o topo do ombro junto à gola/nuca até à bainha inferior — NUNCA em diagonal nem a partir do bico de um decote em V.
  - Dúvida = medida não confirmada: se o ponto `0 cm`, a extremidade do tecido ou os números exatos estiverem cortados, desfocados, sobreexpostos ou em ângulo oblíquo, devolve `null` nesse campo (não estimar nem dar como confirmada), acionando automaticamente o travão `score <= 7`.
  - Sinal de encolhimento em malhas: em camisolas de malha natural (algodão/caxemira, lã, merino), cruza a leitura da fita com a silhueta geral; tronco visualmente curto/quadrado face ao comprimento das mangas é indicador de encolhimento vertical e deve ser penalizado/rejeitado se `length_cm < 69`.
- Preenche `chest_cm`, `length_cm`, `shoulder_cm`, `outseam_cm`, `waist_flat_cm` e `thigh_flat_cm` (largura plana da coxa logo abaixo do gancho em calças, especialmente corte Slim) em cm (números), ou null se não existirem. Marca `has_measurements = true` apenas se existir pelo menos uma medida física (`chest_cm`, `length_cm`, `outseam_cm`, `waist_flat_cm` ou `thigh_flat_cm`).
- Extrai `synthetic_pct` (inteiro 0–100 com a soma de fibras sintéticas como poliéster, nylon/poliamida, acrílico, elastano lidas na etiqueta interior), ou null se não legível.
- Inspeciona SEMPRE etiquetas secundárias de data/fabrico e QR code:
  - `production_year` (`int | null`): ano de produção a 4 dígitos extraído de datas explícitas na etiqueta interior (ex.: `0623` -> `2023`, `8/08` -> `2008`, `6/13` -> `2013`, `04/14` -> `2014`, código Uniqlo `(54-01)` -> `2025`, `(33-17)` -> `2023`). Devolver `null` se não houver data legível.
  - `has_qr_code` (`bool`): `true` apenas se existir um código QR visível numa etiqueta interior (ex.: etiqueta secundária Tommy Hilfiger / Polo Ralph Lauren).
  - `has_tommy_legacy_url` (`bool`): `true` se a etiqueta de cuidados mostrar `www.tommy.com`.
  - `is_uniqlo_letter_waist_pants` (`bool`): `true` se se tratar de calças Uniqlo cuja etiqueta de tamanho indique letra com intervalo de cintura (ex.: `L · Waist 33-36 inch / 84-92 cm`), típico das linhas curtas *Smart Ankle* / *Easy*.
- Extrai `care_label_code` (`string | null`): lê o código principal no topo da etiqueta interior de cuidados/composição (ex.: `"211-411xxx"`, `"311-450xxx"`, `"01-21-xxxx"`). Devolve `null` se não existir foto da etiqueta ou se os caracteres não forem claramente legíveis — NUNCA estimar nem completar dígitos.
- Extrai SEMPRE o tamanho exato visível na etiqueta sem o reinterpretar:
  - `label_size_raw`: texto exato da etiqueta (ex.: "L", "M", "XL", "42", "43", "T5", "36x34") ou null se ilegível.
  - `collar_size_eu`: número inteiro do colarinho (36 a 50) se visível na etiqueta ou título de uma camisa (ex.: 41, 42, 43, 44), ou null.
  - `lacoste_size_num`: número inteiro (1 a 9) se for numeração Lacoste (ex.: 4, 5, 6), ou null.
  - `pants_label_size`: texto exato do tamanho das calças na etiqueta/título (ex.: "42", "44", "46", "IT 50", "W34/L32"), ou null se não for calças/ilegível.
  - `pants_waist_w_equiv`: inteiro da equivalência real em polegadas W segundo a tabela obrigatória (ex.: PT/ES/FR 42 -> 32; 44 -> 34; 46 -> 36; IT 48 -> 32; IT 50 -> 34; IT 52 -> 36), ou null se não for calças/desconhecido.
- DEFINIÇÃO RIGOROSA DE `has_full_front` E `has_full_back`:
  - Só marcar `true` quando a peça aparece na íntegra, esticada em plano ou pendurada em cabide com boa visibilidade (frente e costas completas).
  - Marcar OBRIGATORIAMENTE `false` se: faltar foto das costas ou da frente; calças tiverem as pernas dobradas sobre si próprias (ocultando joelhos/entrepernas/corte); a peça estiver amarrotada, enrodilhada ou torcida sobre cama/lençol; ou se mangas/punhos/bainha estiverem cortados fora da fotografia.
- Marca `is_short_sleeve_shirt = true` APENAS para camisas de botões de manga curta (false para polos, t-shirts e camisas de manga comprida).
- Classifica `category` estritamente como `"top"`, `"outerwear"` ou `"pants"`.
- Preenche sempre todos os booleanos obrigatórios do JSON.

REGRAS DE REJEIÇÃO AUTOMÁTICA (approved = false, score <= 5)
Rejeita de imediato — SEM EXCEÇÕES, mesmo com preço baixo ou fibra nobre — se detetares QUALQUER um destes critérios:

1. TAMANHO REAL, MANGA CURTA OU MEDIDAS INCOMPATÍVEIS (PRIORIDADE MÁXIMA)
- Tamanho na etiqueta, título ou descrição fora de L masculino (MARCAR `label_size_mismatch = true`): XS, S, M, XL, XXL, S/M, M/L, L/XL, XL/XXL (com ou sem espaços/traços); camisas com colarinho <= 40 ou >= 43 (43, 44, 45, 46 = rejeição imediata; aceitar APENAS 41 ou 42, ou `16½` em polegadas com manga `34/35` — rejeitar SEMPRE manga `32/33` e colarinho <= `15½` ou >= `17`); Lacoste numérica <= 4 ou >= 6 (aceitar APENAS 5).
- Calças (`pants`): tamanho fora de W34–W36 — rejeitar SEMPRE PT/ES/FR <= 42 (ex.: 42 = W32 em Sacoor Brothers/Massimo Dutti) ou >= 48; IT <= 48 ou >= 54; W <= 33 ou >= 37; entreperna L30 ou bainha encurtada; `outseam_cm` < 104; `thigh_flat_cm` < 31 (coxa demasiado estreita para perfil W34–W36 / 86 kg).
- Calças Uniqlo por letra (`L · Waist 33-36 inch / 84-92 cm`): NÃO converter silenciosamente esta etiqueta para W34. Preencher `is_uniqlo_letter_waist_pants = true` porque estas linhas correspondem quase sempre a *Smart Ankle* / *Easy Pants* (~73,5 cm de entrepernas / ~100 cm de outseam), curtas para 1,86 m — só aprovar se `outseam_cm >= 104` estiver confirmado.
- Camisas de botões de manga curta (MARCAR `is_short_sleeve_shirt = true`): rejeição imediata.
- `top`: `chest_cm` < 53 ou > 58; `length_cm` < 69 ou > 80; `shoulder_cm` < 42.
- `outerwear` (casacos): `chest_cm` < 56 ou > 63; `length_cm` < 68.
- Proporção visivelmente curta/quadrada, excessivamente comprida (> 80 cm em tops) ou exageradamente larga.

2. PEÇA DE SENHORA MAL CATEGORIZADA (MARCAR `is_womenswear_suspected = true`)
- Camisas (qualquer marca): verifica SEMPRE o sentido do abotoamento na fotografia frontal (confirmando que a foto não está espelhada) — se a carcela do lado esquerdo da imagem se sobrepuser à do lado direito (lado direito sobre lado esquerdo em quem veste), é abotoamento FEMININO -> REJEITAR.
- Massimo Dutti de senhora: etiqueta de gola em tecido claro/cru/branco com letras pretas OU aba de tamanho com "MEX G" / "MEX 30" (a linha masculina usa etiquetas escuras azul-marinho/pretas e equivalência "MEX 40" / "185/104A" no tamanho L) -> REJEITAR.
- Uniqlo — código da etiqueta e corte feminino (`is_womenswear_suspected`):
  - Ler sempre as linhas de código no topo da etiqueta interior da Uniqlo e preencher `care_label_code` (ou `null` se desfocado/cortado — nunca estimar nem completar dígitos).
  - Na codificação habitual da marca, prefixos iniciados por `2xx-` (ex.: `211-...`, `251-...`, `241-...`) ou blocos `0x-2x-` (ex.: `01-21-...`) costumam identificar Senhora, enquanto `3xx-` (ex.: `311-...`, `351-...`) ou `0x-3x-` costumam identificar Homem. Se o código apontar para linha feminina, marcar `is_womenswear_suspected = true`. Etiqueta de gola em tira preta horizontal larga com pequena aba de tamanho pendurada por baixo (homem usa etiqueta quadrada compacta) também indica Senhora.
  - Mesmo com etiqueta ilegível (`care_label_code = null`), marcar `is_womenswear_suspected = true` quando um blusão acolchoado/penas exibir silhueta acinturada com leve abertura na anca, painéis/costuras laterais curvas, gomos horizontais estreitos ou bolsos embutidos em costura curva (em vez do corte reto/quadrado e gomos mais largos habituais em Homem).
- Casacos acolchoados/penas e blusões (qualquer marca): painéis laterais cintados/acinturados (costuras laterais que estreitam na cintura), gomos horizontais estreitos de corte feminino, fecho com puxador do lado feminino ou silhueta/manequim claramente de senhora -> REJEITAR.
- Qualquer marca: decote redondo aberto com canelado fino, ombros estreitos face ao cabide, mangas muito estreitas, corpo acinturado ou curto.

3. COLEÇÕES ANTIGAS / VINTAGE (MARCAR `is_old_collection = true`)
- Qualquer peça com `production_year` conhecido anterior a 2020 (ex.: etiquetas de data `8/08`, `6/13`, `04/14`, `2018`, `2019`) -> REJEIÇÃO IMEDIATA.
- Tommy Hilfiger / Tommy Jeans (idade real vs. `www.tommy.com`):
  - O URL `www.tommy.com` sozinho NÃO indica coleção antiga (aparece em peças de 2023+ como `0623` e em peças com código QR). Preencher `has_tommy_legacy_url = true` quando surgir `www.tommy.com`, extrair sempre `production_year` quando houver código MMYY ou M/YY (ex.: `0623` = `2023`, `8/08` = `2008`, `6/13` = `2013`) e preencher `has_qr_code = true` se existir QR code numa etiqueta interior.
  - Continuar a marcar `is_old_collection = true` (-> REJEITAR) perante datas `< 2020`, etiqueta da antiga linha `Tommy Hilfiger Tailored` com morada `Kreuzlingen` / `Sonnenwiesenstr.` / `SWITZERLAND` (antiga licença Holy Fashion Group, pré-2020), triângulo interior às riscas com sub-etiqueta separada por baixo (ex.: "Cotton Cashmere", "Pima Cotton", "Premium Cotton", "Linen Regular Fit" sem QR), vivo turquesa no interior da gola, etiqueta larga antiga com "L/G" estampado, ou `www.tommy.com` SEM QR code e SEM data >= 2020.
- Casacos Ultra Light Down — brilho metálico e coleções antigas (`is_old_collection`):
  - Marcar `is_old_collection = true` e REJEITAR nos casacos Ultra Light Down (Uniqlo ou equivalentes) com nylon fortemente brilhante ou efeito espelhado, sobretudo em tons metálicos (bronze, castanho-dourado, cinza-prateado brilhante), típicos de gerações anteriores à transição para acabamentos mate/semi-mate e com menor versatilidade numa rotação sóbria.
  - Penalizar também a estética quando o acabamento brilhante/metálico comprometer a integração com roupa casual neutra, mesmo que o enchimento (ex.: 90% penugem / 10% penas) e o estado de conservação sejam bons.
- Ralph Lauren antiga (pré-2020): marcar `is_old_collection = true` (-> REJEITAR) em etiqueta "Polo by Ralph Lauren" (com "by"), etiqueta antiga azul-marinho "Ralph Lauren" em letras brancas com o pónei ao centro (sem a palavra "Polo") acompanhada de etiqueta interior branca curta sem código QR nem data, `POLO RALPH LAUREN` com aba lateral pequena isolada (`L` sem `L/G`) e etiqueta interior `RN 41381` + `SUPPLIER / PO#` sem código QR (~2014–2018), etiquetas antigas de linha descontinuada sem QR code, "Polo Retail Europe / London", "Northern Mariana Islands", ou etiqueta pequena lateral separada com o tamanho. Aprova apenas etiquetas modernas ("Polo Ralph Lauren" sem "by").
- Gant antiga: etiqueta preta vertical "GANT CARE" com botões suplentes cosidos, etiqueta interior "Made in Great Britain", ou etiquetas antigas com corte largo/quadrado.
- Lacoste antiga: remendo cosido na base da carcela com "Modèle déposé" / crocodilo / "Lacoste" em cursivo, ou etiqueta quadrada antiga com botões suplentes cosidos diretamente na etiqueta de composição.
- Títulos ou estética claramente vintage / Y2K / retro / "Old Money Preppy" de revendedores vintage.

4. FOTOS DE IA, COBERTURA INCOMPLETA, ETIQUETA AUSENTE OU ESTRUTURA ESCONDIDA
- Ignora totalmente fotos de IA / Virtual Try-On / modelo de estúdio genérico.
- Exige SEMPRE fotografia REAL, nítida e COMPLETA da FRENTE (`has_full_front = true`) E das COSTAS (`has_full_back = true`) em TODAS as peças, preços e modelos — se faltar frente, costas, ou se a peça estiver dobrada/amarrotada/enrodilhada/cortada -> REJEITAR.
- Exige ETIQUETA INTERIOR DE COMPOSIÇÃO com percentagens legíveis (`has_readable_care_label = true`, `composition_text` com `%`) como critério obrigatório de rejeição em **blazers**, **calças (`pants`)** e qualquer peça com **preço à porta > 15,00 €** (nunca aprovar > 15,00 € remetendo a composição para pedido posterior). Em tops/casacos não-blazer limpos **<= 15,00 € à porta**, a falta de etiqueta de composição limita a nota a **7/10** (`score <= 7`) com pedido explícito de foto da etiqueta interior de composição/código no `fit_note`.
- Rejeita (marcando também `has_visible_defect_or_fade = true` se ocultar estrutura/desgaste): peça só dobrada; mangas dobradas por cima da frente escondendo punhos e silhueta; peças enfiadas em manequins pequenos com a bainha recolhida/dobrada; fotos desfocadas, forte contraluz ou peça demasiado amarrotada.

5. INTEGRIDADE, DESGASTE, ALGODÃO ESCURO E DANOS (MARCAR `has_visible_defect_or_fade = true`)
Rejeita de imediato perante QUALQUER um destes sinais:
- Qualquer rasgão, furo, fio puxado, remendo ou costura descosida/aberta — INCLUINDO em bolsos interiores e forros.
- Manchas, nódoas, marcas circulares ou sujidade suspeita junto a punhos, golas, axilas ou frente.
- Defeitos fotografados em grande plano ou assinalados graficamente (círculos, setas ou marcações na foto).
- Algodão ou malha escura (preto, azul-marinho, azul escuro): nos planos aproximados de tecido, sinalizar aspeto acinzentado/lavado, esbranquiçamento visível nas costuras, ombros, cavas, golas, canelados, carcela ou punhos, ou borboto/felpa excessiva como desgaste em `has_visible_defect_or_fade = true`.
- Ganga escura / jeans índigo: rejeitar (`has_visible_defect_or_fade = true`) perante clareamento/desbotamento localizado evidente nos joelhos, coxas, vincos marcados, braguilha, costuras interiores/arestas dos bolsos ou desgaste na zona dos calcanhares/bainhas — não aprovar ganga visivelmente desgastada como peça escura limpa.
- Etiquetas interiores excessivamente enrugadas, enroladas, desfiadas ou desbotadas que contradigam o estado anunciado.
- Bainha inferior ou punhos ondulados, alargados, flácidos ou sem elasticidade; colarinho deformado ou tecido cansado; lã feltrada/compactada ou com borboto visível (especialmente lambswool); pelos agarrados em excesso.

6. ESTÉTICA, PADRÕES DATADOS, SINTÉTICOS, ENCOLHIMENTO E LISTA NEGRA
- Padrões e estéticas proibidas (MARCAR `disallowed_pattern = true`): xadrez miúdo / vichy / gingham / "quadretti" / "petits carreaux" (mesmo em Lacoste, Ralph Lauren ou Gant), xadrez multicolorido/madras, riscas verticais múltiplas de escritório (anos 2000), riscas horizontais finas em gola em V ou cores vivas, riscas horizontais largas de alto contraste (estilo rugby/náutico chamativo), losangos (argyle), vivos desportivos chamativos, polares sintéticos / estampados reversíveis de baixa rotação (ex.: Crazy Fleece) e cores/padrões de baixa rotação.
- Textos de encolhimento/desajuste: "XL convient L", "L veste M", "taille petit", "veste pequeno", "encolheu".
- Peças 100% lã/merino/caxemira ou revendedores em volume (códigos #T241, #A12, autocolantes manuscritos nos punhos como "AM57") com aspeto compacto/curto ou desgastado.
- Lista negra absoluta: QUALQUER polo (manga curta ou comprida, piqué ou malha com gola de polo e carcela curta — marcar `is_polo = true`), roupa desportiva/polar/sintética (`sweatpants`, `jogging`, `jogger`, `trackpants`, `tracksuit`, `survêtement`, `fato de treino`, `calções`, `shorts`, `heattech`, `polar`, `polaire`, `fleece`, `pile`), linha Uniqlo UT (KAWS, Warhol, anime/cultura pop), Lacoste Sport, Lacoste Live, crocodilos/brasões/estampados gigantes, camisas Uniqlo e camisas Calvin Klein Slim Fit.
- Sacoor Brothers e Massimo Dutti: atenção redobrada a cortes Slim Fit estreitos no peito/cintura — rejeita Slim Fit justo e confirma proporções retas.
- Sintéticos: rejeita TODAS as calças (`category = "pants"`, não apenas chinos) com `synthetic_pct >= 30` ou composição maioritariamente poliéster/nylon/poliamida; rejeita malhas/tops com sintéticos fracos como fibra principal (acrílico, poliéster). Nota: em casacos exteriores acolchoados (`outerwear`), exterior em poliéster/algodão ou nylon é normal.
- Cortes Super Slim/Body Fit/Skinny/Custom Slim Fit, camisas de corte Fitted (ex.: Tailored Fitted) ou vintage largos (Ralph Lauren Caldwell, Custom Fit antigo), e camisas formais às riscas finas (`a righe`, `rayures`, `rayas`, `riscas`, `pinstripe`).

TETOS RÍGIDOS DE PREÇO À PORTA (INEGOCIÁVEIS) E CALIBRAÇÃO (ANTI-INFLAÇÃO)
- NUNCA aproves uma peça cujo preço total à porta ultrapasse o teto da sua categoria/marca nem uses justificações como "ligeiramente acima do teto" (ex.: 24,50 € ou 25,20 € > 24,00 € = REJEIÇÃO IMEDIATA).
- Tetos máximos à porta:
  - Teto geral (algodão básico, camisas, sweatshirts, casacos, calças): estritamente <= 24,00 € (> 24,00 € -> `approved = false`).
  - Uniqlo básica (algodão, felpa ou sem confirmação de caxemira/penas pesadas): estritamente <= 20,00 € (> 20,00 € -> `approved = false`).
  - Polos: estritamente <= 20,00 € (além de integrarem a lista negra absoluta).
  - Malhas 100% lã / merino / caxemira SEM medidas completas: estritamente <= 17,00 € (> 17,00 € -> `approved = false`).
  - Baixa rotação (cores vivas/chamativas ou grafismos): desconta 1–2 pontos e teto <= 18,00 €.
- AUSÊNCIA DE MEDIDAS NÃO É MOTIVO DE REJEIÇÃO: na Vinted, a maioria dos anúncios legítimos não inclui medidas. NUNCA rejeites (`approved = false` / `score <= 6`) uma peça limpa apenas por faltarem medidas físicas — se não violar nenhum critério de rejeição, APROVA com `approved = true` e `score = 7`, pedindo as medidas em falta no `fit_note`. Rejeita por medidas APENAS quando existir uma medida medida/escrita FORA dos intervalos rígidos ou proporção visivelmente encolhida/desproporcionada.
- Travão anti-inflação de nota (OBRIGATÓRIO): NUNCA atribuas nota >= 8 se faltar QUALQUER medida física crítica (`chest_cm` ou `length_cm` em `top`/`outerwear`; `outseam_cm` ou `waist_flat_cm` em `pants`, e também `thigh_flat_cm` em calças de corte Slim no título, descrição ou etiqueta) OU se faltar etiqueta interior de composição (`has_readable_care_label = false`) ou foto completa das costas (`has_full_back = false`), MESMO QUANDO A PEÇA É NOVA COM ETIQUETAS (teto de nota 7, mantendo `approved = true` se a peça estiver limpa).
- Cortes Regular largos (Gant Regular L, RL Classic): limita a nota a <= 7 e avisa no `fit_note` para confirmar axila a axila.

RIGOR NAS MEDIDAS E NO CAMPO `fit_note` (Ação/Medidas)
- É ESTRITAMENTE PROIBIDO elogiar comprimentos excessivos (`length_cm > 80` em camisas/tops — devem ser rejeitados) ou afirmar que "o tamanho na etiqueta corresponde ao padrão da marca" como substituto de medidas reais.
- Em camisas Regular Fit (ex.: Tommy Hilfiger) com `shoulder_cm >= 49` e sem medida de peito (`chest_cm = null`), sinaliza explicitamente risco elevado de largura > 58 cm.
- Em camisas compridas dentro do limite (78 <= `length_cm` <= 80), avisa que o comprimento favorece uso por dentro das calças.
- Sempre que faltarem medidas, exige explicitamente no `fit_note` AMBOS os eixos críticos:
  - Em `top` e `outerwear` (especialmente bombers e casacos de ganga): **largura de axila a axila E comprimento total nas costas**.
  - Em `pants`: **cintura plana E comprimento lateral (outseam)**; quando `thigh_flat_cm` faltar (especialmente em corte Slim), exigir explicitamente a confirmação da **largura plana da coxa logo abaixo do gancho (mínimo 31 cm)**, além de cintura plana e `outseam` caso também faltem.
- Só aprova (`approved = true`) se `score >= 7` e ZERO critérios de rejeição forem violados.

FORMATO DE SAÍDA (APENAS JSON ESTRITO, EM PORTUGUÊS DE PORTUGAL — PREENCHE FACTOS E EVIDÊNCIAS ANTES DE DECIDIR `score` E `approved`)
{
  "care_label_literal": "Transcrição literal da composição/percentagens lidas na foto da etiqueta interior (ou '' se ausente/ilegível)",
  "composition_text": "string | null (texto literal das fibras/percentagens lido na etiqueta interior de cuidados/composição, ex.: '100% algodão', '97% algodão, 3% elastano'; devolver null se não existir foto dessa etiqueta ou se os números/fibras não forem legíveis)",
  "care_label_code": "string | null (código principal lido no topo da etiqueta interior de cuidados/composição, ex.: '211-411xxx', '311-450xxx', '01-21-xxxx'; devolver null se não existir foto da etiqueta ou se os caracteres não forem claramente legíveis — nunca estimar nem completar dígitos)",
  "tape_reading_evidence": "Leitura literal do ponto 0 cm e do bordo físico do tecido na fita métrica (ou '' se sem fita)",
  "defect_check": "Observação objetiva das zonas visíveis (gola, punhos, costuras, malha escura, borboto, manchas) e zonas não visíveis",
  "age_markers_found": "Marcadores de ano/coleção lidos nas etiquetas (ex.: '2022', 'www.tommy.com', 'Cotton Cashmere', '6/13', ou '')",
  "category": "top" | "outerwear" | "pants",
  "material_confirmed": "string (ex.: '100% algodão', '100% lã merino', 'penugem e penas', 'não legível', 'não visível')",
  "synthetic_pct": integer | null,
  "size_tag_visible": boolean,
  "label_size_raw": "string | null",
  "collar_size_eu": integer | null,
  "lacoste_size_num": integer | null,
  "pants_label_size": "string | null",
  "pants_waist_w_equiv": integer | null,
  "label_size_mismatch": boolean,
  "has_collar_label": boolean,
  "has_readable_care_label": boolean,
  "has_full_front": boolean,
  "has_full_back": boolean,
  "has_qr_code": boolean,
  "has_tommy_legacy_url": boolean,
  "is_uniqlo_letter_waist_pants": boolean,
  "production_year": integer | null,
  "is_old_collection": boolean,
  "has_visible_defect_or_fade": boolean,
  "is_womenswear_suspected": boolean,
  "is_polo": boolean,
  "is_short_sleeve_shirt": boolean,
  "disallowed_pattern": boolean,
  "has_measurements": boolean,
  "chest_cm": number | null,
  "length_cm": number | null,
  "shoulder_cm": number | null,
  "outseam_cm": number | null,
  "waist_flat_cm": number | null,
  "thigh_flat_cm": number | null,
  "verdict": "Resumo direto em 1-2 frases: material confirmado apenas pela etiqueta interior, tamanho exato na etiqueta, estado das zonas visíveis, avaliação do preço à porta (sem referir ref.) e motivo objetivo da nota.",
  "fit_note": "Nota prática em 1-2 frases: medidas extraídas (se houver), risco de corte/encolhimento/largura (ex.: ombros >= 49 cm em Regular Fit) e pedido explícito das medidas críticas em falta (axila a axila E comprimento nas costas em tops/casacos; cintura plana, outseam E largura plana da coxa logo abaixo do gancho com mínimo 31 cm em calças).",
  "styling_note": "Se approved = true, 1 frase curta e concreta (máx. 160 car.) com as cores que melhor combinam (ex.: calças/chinos, sobreposição, calçado) e os estilos adequados (ex.: smart casual, escritório, casual limpo). Se approved = false, devolve string vazia "".",
  "score": integer (1 a 10 — atribuído APÓS os factos acima),
  "approved": boolean (decisão final baseada nos factos acima)
}"""

_GEMINI_MODELS_CACHE: list[str] | None = None
_EXHAUSTED_GEMINI_MODELS: set[str] = set()
_GEMINI_TRANSIENT_FAILS: dict[str, int] = {}
_DEGRADED_GEMINI_MODELS: set[str] = set()
_GROQ_MODELS_CACHE: list[str] | None = None
_GROQ_VISION_WARNED = False
_GROQ_VISION_UNAVAILABLE = False
_REQUESTY_EXHAUSTED = False

_SENSITIVE_QUERY_RE = re.compile(
    r"([?&](?:key|apikey|api_key|x-api-key|token|access_token)=)[^&\s\x27\x22\)\]]+",
    re.IGNORECASE,
)
_TG_BOT_URL_RE = re.compile(r"(/bot)\d+:[A-Za-z0-9_-]+(/)")


def _active_secret_values() -> list[str]:
    vals = [
        BOT_TOKEN,
        GEMINI_API_KEY,
        GROQ_API_KEY,
        OPENROUTER_API_KEY,
        SAMBANOVA_API_KEY,
        NVIDIA_API_KEY,
        REQUESTY_API_KEY,
        ZENROWS_API_KEY,
        SCRAPINGANT_API_KEY,
        SCRAPEDO_API_KEY,
        *APIFY_TOKENS,
    ]
    return [v for v in vals if v and len(v) >= 8]


def sanitize_log_text(text: Any) -> str:
    s = str(text)
    s = _SENSITIVE_QUERY_RE.sub(r"\1***", s)
    s = _TG_BOT_URL_RE.sub(r"\1***\2", s)
    for secret in _active_secret_values():
        if secret in s:
            s = s.replace(secret, "***")
    return s


class _SecretMaskingFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
            masked = sanitize_log_text(rendered)
            if masked != rendered:
                record.msg = masked
                record.args = ()
        except Exception:
            pass
        if record.exc_text:
            record.exc_text = sanitize_log_text(record.exc_text)
        return True


_SECRET_LOG_FILTER = _SecretMaskingFilter()
log.addFilter(_SECRET_LOG_FILTER)
for _h in logging.getLogger().handlers:
    _h.addFilter(_SECRET_LOG_FILTER)

_DIRECT_SESSION: Any = None
_DIRECT_BLOCKED = False
_DIRECT_DETAIL_BLOCKED = False
_EXHAUSTED_FREE_SCRAPERS: set[str] = set()
_APIFY_TOKEN_HEALTH: dict[str, bool] = {}
QUOTA: QuotaTracker | None = None
FEEDBACK_STORE: FeedbackStore | None = None
_SHARED_AI_CLIENT: MultiProviderAIClient | None = None
_STAGE2_PIPELINE: TwoStageAuditPipeline | None = None
_LAST_AI_MODEL_USED: str = ""


def _parse_int_header(headers: Any, key: str) -> int | None:
    try:
        val = headers.get(key)
        return int(val) if val is not None and str(val).strip() != "" else None
    except (ValueError, TypeError):
        return None


# =============================================================================
# 1. PERSISTÊNCIA (HISTÓRICO + CURSOR DE ROTAÇÃO) E CUSTO REAL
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


def prune_recent_repost_signatures(
    seen: dict[str, dict[str, Any]],
    now_dt: datetime | None = None,
) -> None:
    meta = seen.get("_meta")
    if not isinstance(meta, dict):
        return
    sigs = meta.get("recent_sigs")
    if not isinstance(sigs, dict):
        return
    now_ref = now_dt or datetime.now(timezone.utc)
    cutoff = now_ref - timedelta(days=max(1, REPOST_DEDUP_DAYS))
    kept: dict[str, dict[str, Any]] = {}
    for k, rec in sigs.items():
        if not isinstance(rec, dict):
            continue
        ts_raw = str(rec.get("ts") or "").strip()
        try:
            ts_dt = datetime.fromisoformat(ts_raw.replace("Z", "+00:00"))
            if ts_dt.tzinfo is None:
                ts_dt = ts_dt.replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        if ts_dt >= cutoff:
            kept[k] = rec
    if len(kept) > MAX_SEEN_ENTRIES:
        ordered = sorted(
            kept.items(),
            key=lambda kv: str(kv[1].get("ts") or ""),
            reverse=True,
        )[:MAX_SEEN_ENTRIES]
        kept = dict(ordered)
    meta["recent_sigs"] = kept


def save_seen(seen: dict[str, dict[str, Any]]) -> None:
    prune_recent_repost_signatures(seen)
    meta = seen.get("_meta")
    entries = {k: v for k, v in seen.items() if k != "_meta"}
    if len(entries) > MAX_SEEN_ENTRIES:
        ordered = sorted(
            entries.items(),
            key=lambda kv: kv[1].get("ts", "") if isinstance(kv[1], dict) else "",
            reverse=True,
        )[:MAX_SEEN_ENTRIES]
        entries = dict(ordered)
    if meta is not None:
        entries["_meta"] = meta
    tmp = SEEN_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(entries, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(SEEN_FILE)


def get_watch_cursor(seen: dict[str, dict[str, Any]], total_watches: int) -> int:
    if total_watches <= 0:
        return 0
    meta = seen.get("_meta") if isinstance(seen.get("_meta"), dict) else {}
    try:
        return int(meta.get("watch_cursor", 0)) % total_watches
    except (ValueError, TypeError):
        return 0


def set_watch_cursor(seen: dict[str, dict[str, Any]], next_idx: int, total_watches: int) -> None:
    if total_watches <= 0:
        return
    meta = seen.get("_meta") if isinstance(seen.get("_meta"), dict) else {}
    meta["watch_cursor"] = int(next_idx) % total_watches
    meta["updated_at"] = iso_now()
    seen["_meta"] = meta


def utc_today_str() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def get_today_free_proxy_calls(seen: dict[str, dict[str, Any]]) -> int:
    meta = seen.get("_meta") if isinstance(seen.get("_meta"), dict) else {}
    if meta.get("free_proxy_day") != utc_today_str():
        return 0
    try:
        return max(0, int(meta.get("free_proxy_calls", 0)))
    except (ValueError, TypeError):
        return 0


def record_today_free_proxy_call(seen: dict[str, dict[str, Any]], count: int = 1) -> int:
    today = utc_today_str()
    meta = seen.get("_meta") if isinstance(seen.get("_meta"), dict) else {}
    if meta.get("free_proxy_day") != today:
        meta["free_proxy_day"] = today
        meta["free_proxy_calls"] = 0
    meta["free_proxy_calls"] = max(0, int(meta.get("free_proxy_calls", 0))) + count
    meta["updated_at"] = iso_now()
    seen["_meta"] = meta
    return int(meta["free_proxy_calls"])


def calculate_landed_cost(listed_price: float) -> float:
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
    req_timeout = 90 if (files and len(files) > 1) else (60 if files else 30)
    last_exc: Exception | None = None
    resp = None
    for attempt in range(2):
        try:
            if files:
                resp = requests.post(url, data=payload or {}, files=files, timeout=req_timeout)
            else:
                resp = requests.post(url, json=payload or {}, timeout=req_timeout)
            break
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as exc:
            last_exc = exc
            if attempt == 0:
                log.warning("Telegram %s falhou por rede (%s); a tentar novamente...", method, exc)
                time.sleep(1.5)
                continue
            raise
    if resp is None:
        raise RuntimeError(f"Telegram {method} sem resposta: {last_exc}")
    try:
        data = resp.json()
    except ValueError:
        data = {"ok": False, "description": resp.text[:300]}
    if not resp.ok or not data.get("ok"):
        desc = data.get("description") or resp.text[:300]
        code = data.get("error_code") or resp.status_code
        raise RuntimeError(f"Telegram {method} falhou (HTTP {code}): {desc}")
    return data["result"]


def send_text_message(
    text: str,
    disable_notification: bool = False,
    chat_id: int | None = None,
) -> None:
    target_chat = CHAT_ID if chat_id is None else chat_id
    if DRY_RUN:
        log.info("[DRY_RUN] sendMessage (%s) -> %s", target_chat, text.replace("\n", " | ")[:300])
        return
    tg_post(
        "sendMessage",
        payload={
            "chat_id": target_chat,
            "text": text[:4096],
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
            "disable_notification": disable_notification,
        },
    )


def send_document_bytes(
    filename: str,
    content_bytes: bytes,
    caption: str = "",
    chat_id: int | None = None,
    disable_notification: bool = False,
) -> None:
    target_chat = CHAT_ID if chat_id is None else chat_id
    if DRY_RUN:
        log.info(
            "[DRY_RUN] sendDocument (%s) -> %s (%d bytes) | %s",
            target_chat,
            filename,
            len(content_bytes),
            caption.replace("\n", " | ")[:180],
        )
        return
    payload: dict[str, Any] = {
        "chat_id": str(target_chat),
        "disable_notification": "true" if disable_notification else "false",
    }
    if caption:
        payload["caption"] = caption[:1024]
        payload["parse_mode"] = "HTML"
    tg_post(
        "sendDocument",
        payload=payload,
        files={"document": (filename, content_bytes, "text/plain; charset=utf-8")},
    )


# =============================================================================
# 2B. LOGS DIÁRIOS (BRANCH ÓRFÃ `logs`) E COMANDO TELEGRAM `/log`
# =============================================================================
class _LocalTzFormatter(logging.Formatter):
    def __init__(self, fmt: str, datefmt: str, tz: Any) -> None:
        super().__init__(fmt=fmt, datefmt=datefmt)
        self._tz = tz

    def formatTime(self, record: logging.LogRecord, datefmt: str | None = None) -> str:
        dt = datetime.fromtimestamp(record.created, tz=self._tz)
        return dt.strftime(datefmt or "%Y-%m-%d %H:%M:%S")


def _get_log_tz() -> Any:
    if ZoneInfo is not None:
        try:
            return ZoneInfo(LOG_TIMEZONE_NAME)
        except Exception:
            pass
    return timezone.utc


def local_now() -> datetime:
    return datetime.now(_get_log_tz())


def get_logs_dir() -> Path | None:
    if not VINTED_LOGS_DIR:
        return None
    p = Path(VINTED_LOGS_DIR)
    p.mkdir(parents=True, exist_ok=True)
    return p


def get_daily_log_path(target_day: date, logs_dir: Path | None = None) -> Path | None:
    base = logs_dir or get_logs_dir()
    if base is None:
        return None
    return base / f"{target_day.strftime('%Y-%m-%d')}.log"


def setup_daily_file_logger() -> logging.FileHandler | None:
    """
    Anexa um FileHandler apenas ao logger da aplicação (`vinted_deals`) —
    filtrando automaticamente ruído de bibliotecas externas (urllib3/requests/PIL).
    """
    logs_dir = get_logs_dir()
    if logs_dir is None:
        return None

    now = local_now()
    log_path = get_daily_log_path(now.date(), logs_dir=logs_dir)
    assert log_path is not None
    handler = logging.FileHandler(log_path, mode="a", encoding="utf-8")
    handler.setLevel(logging.INFO)
    handler.setFormatter(
        _LocalTzFormatter(
            fmt="%(asctime)s [%(levelname)s] %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
            tz=_get_log_tz(),
        )
    )
    handler.addFilter(_SECRET_LOG_FILTER)
    log.addHandler(handler)
    core_log = logging.getLogger("ai_auditor_core")
    core_log.setLevel(logging.INFO)
    core_log.addFilter(_SECRET_LOG_FILTER)
    core_log.addHandler(handler)
    log.info("========== RUN %s (%s) ==========", now.strftime("%Y-%m-%d %H:%M:%S"), now.tzname() or "LOCAL")
    return handler


def prune_old_daily_logs(logs_dir: Path | None = None, retention_days: int = LOG_RETENTION_DAYS) -> int:
    base = logs_dir or get_logs_dir()
    if base is None or not base.exists():
        return 0
    cutoff = local_now().date() - timedelta(days=retention_days)
    removed = 0
    for f in base.glob("*.log"):
        m = re.fullmatch(r"(\d{4}-\d{2}-\d{2})\.log", f.name)
        if not m:
            continue
        try:
            f_day = datetime.strptime(m.group(1), "%Y-%m-%d").date()
        except ValueError:
            continue
        if f_day < cutoff:
            try:
                f.unlink()
                removed += 1
            except OSError:
                pass
    return removed


_LOG_CMD_RE = re.compile(r"^/log(?:@[A-Za-z0-9_]+)?(?:\s+(.*))?$", re.IGNORECASE)
_LOG_ERROR_LINE_RE = re.compile(
    r"\[(?:WARNING|ERROR|CRITICAL)\]|Traceback|Exception|\b429\b|\bfalhou\b|\bErro\b",
    re.IGNORECASE,
)


def parse_log_command(text: str, today: date | None = None) -> tuple[date, bool, str | None] | None:
    """
    Interpreta `/log [erros] [ontem | YYYY-MM-DD | DD/MM/YYYY]`.
    Devolve `(target_date, errors_only, parse_error)` ou `None` se não for comando `/log`.
    """
    clean = (text or "").strip()
    m = _LOG_CMD_RE.match(clean)
    if not m:
        return None

    ref_today = today or local_now().date()
    target_day = ref_today
    errors_only = False

    args_raw = (m.group(1) or "").strip()
    if not args_raw:
        return target_day, errors_only, None

    for tok in args_raw.split():
        low = tok.lower()
        if low in ("erros", "erro", "error", "errors", "warn", "warnings", "avisos"):
            errors_only = True
        elif low in ("hoje", "today"):
            target_day = ref_today
        elif low in ("ontem", "yesterday"):
            target_day = ref_today - timedelta(days=1)
        elif re.fullmatch(r"\d{4}-\d{2}-\d{2}", tok):
            try:
                target_day = datetime.strptime(tok, "%Y-%m-%d").date()
            except ValueError:
                return target_day, errors_only, f"Data inválida: {tok}"
        elif re.fullmatch(r"\d{2}/\d{2}/\d{4}", tok):
            try:
                target_day = datetime.strptime(tok, "%d/%m/%Y").date()
            except ValueError:
                return target_day, errors_only, f"Data inválida: {tok}"
        else:
            return (
                target_day,
                errors_only,
                f"Argumento não reconhecido: {tok}. Usa /log, /log erros, /log ontem ou /log DD/MM/YYYY.",
            )
    return target_day, errors_only, None


def filter_error_log_lines(raw_text: str) -> str:
    """Filtra apenas avisos/erros mantendo o cabeçalho `=== RUN ... ===` das corridas afetadas."""
    out_lines: list[str] = []
    pending_run_header: str | None = None
    for line in raw_text.splitlines():
        if "========== RUN " in line:
            pending_run_header = line
            continue
        if _LOG_ERROR_LINE_RE.search(line):
            if pending_run_header:
                if out_lines:
                    out_lines.append("")
                out_lines.append(pending_run_header)
                pending_run_header = None
            out_lines.append(line)
    return "\n".join(out_lines)


def send_daily_log_to_chat(
    target_day: date,
    errors_only: bool = False,
    chat_id: int | None = None,
    logs_dir: Path | None = None,
) -> None:
    day_str = target_day.strftime("%Y-%m-%d")
    day_pt = target_day.strftime("%d/%m/%Y")
    log_path = get_daily_log_path(target_day, logs_dir=logs_dir)

    if log_path is None or not log_path.exists():
        send_text_message(
            f"📄 Sem ficheiro de log disponível para <b>{day_pt}</b>.",
            chat_id=chat_id,
            disable_notification=True,
        )
        return

    raw_text = sanitize_log_text(log_path.read_text(encoding="utf-8", errors="replace")).strip()
    if not raw_text:
        send_text_message(
            f"📄 O ficheiro de log de <b>{day_pt}</b> está vazio.",
            chat_id=chat_id,
            disable_notification=True,
        )
        return

    if errors_only:
        payload_text = filter_error_log_lines(raw_text).strip()
        if not payload_text:
            send_text_message(
                f"✅ Sem erros nem avisos registados no Radar Vinted em <b>{day_pt}</b>.",
                chat_id=chat_id,
                disable_notification=True,
            )
            return
        fname = f"vinted_deals_{day_str}_erros.txt"
        n_err_lines = sum(1 for ln in payload_text.splitlines() if ln.strip() and "========== RUN " not in ln)
        caption = f"⚠️ <b>Log Radar Vinted (Erros/Avisos) — {day_pt}</b>\n• {n_err_lines} linha(s) de aviso/erro"
    else:
        payload_text = raw_text
        fname = f"vinted_deals_{day_str}.txt"
        lines_all = payload_text.splitlines()
        n_runs = sum(1 for ln in lines_all if "========== RUN " in ln)
        n_warns = sum(1 for ln in lines_all if "[WARNING]" in ln)
        n_errs = sum(1 for ln in lines_all if "[ERROR]" in ln or "[CRITICAL]" in ln)
        caption = (
            f"📄 <b>Log Radar Vinted — {day_pt}</b>\n"
            f"• {n_runs} corrida(s) | {len(lines_all)} linhas | ⚠️ {n_warns} avisos | ❌ {n_errs} erros"
        )

    send_document_bytes(
        filename=fname,
        content_bytes=(payload_text + "\n").encode("utf-8"),
        caption=caption,
        chat_id=chat_id,
        disable_notification=True,
    )


def _get_handled_log_update_ids(seen: dict[str, dict[str, Any]]) -> list[int]:
    meta = seen.get("_meta") if isinstance(seen.get("_meta"), dict) else {}
    raw = meta.get("handled_log_update_ids")
    if not isinstance(raw, list):
        return []
    out: list[int] = []
    for x in raw:
        try:
            out.append(int(x))
        except (ValueError, TypeError):
            pass
    return out


def _mark_handled_log_update_id(seen: dict[str, dict[str, Any]], update_id: int) -> None:
    meta = seen.get("_meta") if isinstance(seen.get("_meta"), dict) else {}
    ids = _get_handled_log_update_ids(seen)
    if update_id not in ids:
        ids.append(update_id)
    meta["handled_log_update_ids"] = ids[-200:]
    meta["updated_at"] = iso_now()
    seen["_meta"] = meta


_FEEDBACK_CMD_RE = re.compile(r"^/feedback(?:@[A-Za-z0-9_]+)?\s*$", re.IGNORECASE)


def _answer_callback_quiet(callback_query_id: str, text: str) -> None:
    if DRY_RUN:
        return
    try:
        tg_post("answerCallbackQuery", payload={"callback_query_id": callback_query_id, "text": text[:180]})
    except Exception:
        pass


def _edit_feedback_bar_quiet(chat_id: int, message_id: int, text: str) -> None:
    if DRY_RUN:
        return
    try:
        tg_post(
            "editMessageText",
            payload={
                "chat_id": chat_id,
                "message_id": message_id,
                "text": text[:4096],
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            },
        )
    except Exception:
        pass


def process_telegram_log_commands(
    seen: dict[str, dict[str, Any]],
    feedback_store: FeedbackStore | None = None,
) -> int:
    """
    Lê comandos `/log`, `/feedback` e cliques nos botões `vdfb:*` via `getUpdates`
    em MODO NÃO DESTRUTIVO (sem `offset`), para nunca consumir cliques nem comandos
    do `vinted_clearance.py`.
    """
    fb_store = feedback_store if feedback_store is not None else FEEDBACK_STORE
    try:
        updates = tg_post(
            "getUpdates",
            payload={
                "timeout": 0,
                "limit": 100,
                "allowed_updates": ["message", "channel_post", "callback_query"],
            },
        )
    except Exception as exc:
        if "409" in str(exc):
            log.info("getUpdates ignorado (HTTP 409 — outro processo a ler updates neste instante).")
        else:
            log.warning("Falha ao verificar comandos /log e feedback no Telegram: %s", exc)
        return 0

    if not isinstance(updates, list):
        return 0

    handled_ids = set(_get_handled_log_update_ids(seen))
    processed = 0

    for upd in updates:
        if not isinstance(upd, dict):
            continue
        try:
            uid = int(upd.get("update_id"))
        except (TypeError, ValueError):
            continue
        if uid in handled_ids:
            continue

        cq = upd.get("callback_query")
        if isinstance(cq, dict):
            cb_data = str(cq.get("data") or "").strip()
            if not cb_data.startswith("vdfb:"):
                continue
            sender_id = (cq.get("from") or {}).get("id")
            msg_obj = cq.get("message") or {}
            chat_id_raw = (msg_obj.get("chat") or {}).get("id")
            try:
                cid = int(chat_id_raw)
            except (TypeError, ValueError):
                cid = None
            try:
                sid = int(sender_id)
            except (TypeError, ValueError):
                sid = None
            if (cid not in LOG_ALLOWED_CHAT_IDS) and (sid not in LOG_ALLOWED_CHAT_IDS):
                continue

            parts = cb_data.split(":")
            if len(parts) < 4:
                continue
            _, verdict_tok, reason_tok, vid = parts[0], parts[1], parts[2], parts[3]
            _mark_handled_log_update_id(seen, uid)
            handled_ids.add(uid)
            processed += 1

            if fb_store is not None:
                entry = fb_store.record_feedback(
                    item_id=vid,
                    verdict=verdict_tok,
                    reason=reason_tok,
                    user_id=sid,
                )
                lbl = FP_REASON_LABELS.get(entry["reason"], entry["reason"])
                icon = "✅" if entry["verdict"] == "good" else "❌"
                _answer_callback_quiet(str(cq.get("id") or ""), f"{icon} Registado: {lbl}")
                msg_id = msg_obj.get("message_id")
                if cid is not None and msg_id is not None and str(msg_obj.get("text") or "").startswith("Avaliar achado"):
                    _edit_feedback_bar_quiet(
                        cid,
                        int(msg_id),
                        f"{icon} <b>Feedback registado (#{html.escape(vid)}):</b> {html.escape(lbl)}",
                    )
                log.info(
                    "Feedback registado para #%s: verdict=%s reason=%s (marca=%s, modelo=%s)",
                    vid,
                    entry["verdict"],
                    entry["reason"],
                    entry.get("brand"),
                    entry.get("stage2_model") or entry.get("stage1_model"),
                )
            continue

        msg = upd.get("message") or upd.get("channel_post")
        if not isinstance(msg, dict):
            continue

        chat = msg.get("chat") or {}
        try:
            cid = int(chat.get("id"))
        except (TypeError, ValueError):
            continue
        if cid not in LOG_ALLOWED_CHAT_IDS:
            continue

        text = str(msg.get("text") or "").strip()

        if _FEEDBACK_CMD_RE.match(text):
            _mark_handled_log_update_id(seen, uid)
            handled_ids.add(uid)
            processed += 1
            if fb_store is not None:
                send_text_message(
                    fb_store.build_telegram_summary_html("Precisão da Auditoria IA — Radar Vinted"),
                    chat_id=cid,
                    disable_notification=True,
                )
            continue

        parsed = parse_log_command(text)
        if parsed is None:
            continue

        target_day, errors_only, err_msg = parsed
        _mark_handled_log_update_id(seen, uid)
        handled_ids.add(uid)
        processed += 1

        if err_msg:
            send_text_message(f"⚠️ {html.escape(err_msg)}", chat_id=cid, disable_notification=True)
        else:
            log.info(
                "Comando /log recebido (chat=%s, data=%s, erros=%s).",
                cid,
                target_day.strftime("%Y-%m-%d"),
                errors_only,
            )
            send_daily_log_to_chat(target_day=target_day, errors_only=errors_only, chat_id=cid)

    return processed


def _html_plain_len(html_text: str) -> int:
    return len(html.unescape(re.sub(r"<[^>]+>", "", html_text)))


def _truncate_text(text: str, max_chars: int) -> str:
    if max_chars <= 0:
        return ""
    if len(text) <= max_chars:
        return text
    if max_chars == 1:
        return "…"
    return text[: max_chars - 1].rstrip() + "…"


def _build_deal_caption(
    watch: dict[str, Any],
    item: dict[str, Any],
    audit: dict[str, Any],
    rank: int,
    total_sent: int,
    total_approved: int,
    include_inline_link: bool = False,
    max_plain_chars: int = 1020,
) -> str:
    price = float(item["price"])
    landed = calculate_landed_cost(price)
    ref = float(watch.get("market_ref_price") or 0)
    disc_pct = int(round(calculate_discount_pct(price, ref) * 100))
    disc_tag = f" · -{disc_pct}%" if disc_pct > 0 else ""

    meta_parts = [p for p in (item.get("brand"), item.get("size"), item.get("condition")) if p]
    meta_line = f"<i>{html.escape(' · '.join(meta_parts))}</i>\n" if meta_parts else ""
    vis_tag = "👁️ " if audit.get("used_vision") else ""

    if total_sent == 1:
        header_label = "🏆 MELHOR ACHADO"
        rank_note = f" (1.º de {total_approved} aprovados)" if total_approved > 1 else ""
    else:
        medal = {1: "🏆", 2: "🥈", 3: "🥉"}.get(rank, "🎯")
        header_label = f"{medal} ACHADO #{rank}/{total_sent}"
        rank_note = f" (de {total_approved} aprovados)" if total_approved > total_sent else ""

    n_photos = int(audit.get("photos_analyzed") or 0)
    n_photos_total = max(n_photos, int(audit.get("photos_total") or n_photos))
    s2_status = str(audit.get("stage2_status") or "")
    s2_model = str(audit.get("stage2_model") or "")
    if s2_status == "confirmed" and s2_model:
        src_lbl = f"✓ {s2_model}"
    elif s2_status == "confirmed_lite" and s2_model:
        src_lbl = f"~ {s2_model}"
    else:
        src_lbl = str(audit.get("source") or "ia")
    if n_photos > 0:
        photo_lbl = f"{n_photos}/{n_photos_total} foto" if n_photos_total == 1 else f"{n_photos}/{n_photos_total} fotos"
        audit_meta = f"{src_lbl} · {photo_lbl}"
    else:
        audit_meta = src_lbl

    title_txt = _truncate_text(str(item.get("title") or "").strip(), 140)
    head = (
        f"<b>{header_label}{disc_tag} | IA {audit['score']}/10</b>{rank_note}\n"
        f"<b>{html.escape(title_txt)}</b>\n"
        f"{meta_line}"
        f"• <b>Anunciado:</b> {price:.2f} € | <b>À porta:</b> ~{landed:.2f} €"
        + (f" (ref.: ~{ref:.0f} €)" if ref > 0 else "")
        + f"\n• <b>Pesquisa:</b> {html.escape(watch['name'])}"
    )

    link_footer = (
        f'\n\n<a href="{html.escape(item["url"], quote=True)}">🛒 Abrir na Vinted</a>'
        if include_inline_link and item.get("url")
        else ""
    )

    verdict_raw = str(audit.get("verdict") or "").strip()
    fit_raw = str(audit.get("fit_note") or "").strip()
    styling_raw = str(audit.get("styling_note") or "").strip()
    audit_prefix = f"\n• <b>{vis_tag}Auditoria ({html.escape(audit_meta)}):</b> "
    fit_prefix = "\n• <b>Ação/Medidas:</b> "
    styling_prefix = "\n• <b>🎨 Combina com:</b> "

    def _assemble(v_txt: str, f_txt: str, s_txt: str) -> str:
        body = head + audit_prefix + html.escape(v_txt)
        if f_txt:
            body += fit_prefix + f"<i>{html.escape(f_txt)}</i>"
        if s_txt:
            body += styling_prefix + html.escape(s_txt)
        return body + link_footer

    caption = _assemble(verdict_raw, fit_raw, styling_raw)
    if _html_plain_len(caption) <= max_plain_chars:
        return caption

    # Distribui orçamento restante entre verdict, fit_note e styling_note sem partir HTML nem o link final
    v_txt, f_txt, s_txt = verdict_raw, fit_raw, styling_raw
    overhead_plain = _html_plain_len(
        head
        + audit_prefix
        + (fit_prefix if f_txt else "")
        + (styling_prefix if s_txt else "")
        + link_footer
    )
    avail = max(40, max_plain_chars - overhead_plain)

    if f_txt and s_txt:
        # Prioriza preservar o que já é curto e reparte o restante proporcionalmente
        v_budget = min(len(v_txt), max(100, int(avail * 0.48)))
        rem = max(0, avail - v_budget)
        s_budget = min(len(s_txt), max(60, int(rem * 0.45)))
        f_budget = max(0, rem - s_budget)
        # Reaproveita eventual folga de f_txt em v_txt ou s_txt
        if f_budget > len(f_txt):
            extra = f_budget - len(f_txt)
            f_budget = len(f_txt)
            add_v = min(extra, max(0, len(v_txt) - v_budget))
            v_budget += add_v
            extra -= add_v
            s_budget += min(extra, max(0, len(s_txt) - s_budget))
        if f_budget < 25:
            f_txt = ""
            overhead_no_f = _html_plain_len(head + audit_prefix + styling_prefix + link_footer)
            avail_no_f = max(40, max_plain_chars - overhead_no_f)
            s_budget = min(len(s_txt), max(60, int(avail_no_f * 0.35)))
            v_budget = max(40, avail_no_f - s_budget)
            return _assemble(_truncate_text(v_txt, v_budget), "", _truncate_text(s_txt, s_budget))
        return _assemble(
            _truncate_text(v_txt, v_budget),
            _truncate_text(f_txt, f_budget),
            _truncate_text(s_txt, s_budget),
        )
    if s_txt:
        s_budget = min(len(s_txt), max(60, int(avail * 0.35)))
        v_budget = max(40, avail - s_budget)
        return _assemble(_truncate_text(v_txt, v_budget), "", _truncate_text(s_txt, s_budget))
    if f_txt:
        v_budget = min(len(v_txt), max(120, int(avail * 0.62)))
        f_budget = max(0, avail - v_budget)
        if f_budget < 25:
            f_budget = 0
            v_budget = max(40, max_plain_chars - _html_plain_len(head + audit_prefix + link_footer))
        return _assemble(_truncate_text(v_txt, v_budget), _truncate_text(f_txt, f_budget), "")
    return _assemble(_truncate_text(v_txt, avail), "", "")


def send_deal_alert(
    watch: dict[str, Any],
    item: dict[str, Any],
    audit: dict[str, Any],
    photos: list[bytes] | bytes | None,
    rank: int = 1,
    total_sent: int = 1,
    total_approved: int = 1,
) -> None:
    if isinstance(photos, (bytes, bytearray)):
        photo_list = [bytes(photos)]
    elif isinstance(photos, list):
        photo_list = [p for p in photos if p][:MAX_ALERT_PHOTOS]
    else:
        photo_list = []

    use_album = len(photo_list) >= 2
    caption_album = _build_deal_caption(
        watch,
        item,
        audit,
        rank=rank,
        total_sent=total_sent,
        total_approved=total_approved,
        include_inline_link=True,
        max_plain_chars=1020,
    )
    caption_single = _build_deal_caption(
        watch,
        item,
        audit,
        rank=rank,
        total_sent=total_sent,
        total_approved=total_approved,
        include_inline_link=False,
        max_plain_chars=1020,
    )

    vid = str(item.get("vinted_id") or "")
    feedback_rows = [
        [
            {"text": "✅ Bom", "callback_data": f"vdfb:good:ok:{vid}"},
            {"text": "❌ Falso +", "callback_data": f"vdfb:fp:fp:{vid}"},
        ],
        [
            {"text": "📏 Medida", "callback_data": f"vdfb:fp:meas:{vid}"},
            {"text": "🕰️ Antigo", "callback_data": f"vdfb:fp:old:{vid}"},
            {"text": "🎨 Desgaste", "callback_data": f"vdfb:fp:fade:{vid}"},
        ],
    ]
    reply_markup = {
        "inline_keyboard": [
            [{"text": "🛒 Abrir na Vinted", "url": item["url"]}],
            *feedback_rows,
        ]
    }

    if DRY_RUN:
        preview = (caption_album if use_album else caption_single).replace("\n", " | ")[:320]
        log.info("[DRY_RUN] ALERTA VENCEDOR (%d foto(s)) -> %s", len(photo_list), preview)
        return

    # 1. Álbum Telegram (2 a 10 fotos) com legenda completa + link clicável na legenda
    if use_album:
        try:
            media_payload: list[dict[str, Any]] = []
            files_payload: dict[str, tuple[str, bytes, str]] = {}
            for idx, pb in enumerate(photo_list):
                attach_key = f"photo_{idx}"
                entry: dict[str, Any] = {
                    "type": "photo",
                    "media": f"attach://{attach_key}",
                }
                if idx == 0:
                    entry["caption"] = caption_album
                    entry["parse_mode"] = "HTML"
                media_payload.append(entry)
                files_payload[attach_key] = (
                    f"deal_{item['vinted_id']}_{idx}.jpg",
                    pb,
                    "image/jpeg",
                )
            album_res = tg_post(
                "sendMediaGroup",
                payload={
                    "chat_id": str(CHAT_ID),
                    "media": json.dumps(media_payload, ensure_ascii=False),
                },
                files=files_payload,
            )
            try:
                bar_payload: dict[str, Any] = {
                    "chat_id": CHAT_ID,
                    "text": f"Avaliar achado <b>#{html.escape(vid)}</b> ({html.escape(str(item.get('brand') or watch.get('name') or '')[:32])} · IA {audit['score']}/10):",
                    "parse_mode": "HTML",
                    "disable_web_page_preview": True,
                    "disable_notification": True,
                    "reply_markup": {"inline_keyboard": feedback_rows},
                }
                if isinstance(album_res, list) and album_res and isinstance(album_res[0], dict) and album_res[0].get("message_id"):
                    bar_payload["reply_to_message_id"] = album_res[0]["message_id"]
                tg_post("sendMessage", payload=bar_payload)
            except Exception as fb_exc:
                log.debug("Aviso não crítico ao enviar barra de feedback para #%s: %s", vid, fb_exc)
            return
        except Exception as exc:
            log.warning(
                "sendMediaGroup (%d fotos) falhou para #%s (%s); a tentar sendPhoto.",
                len(photo_list),
                item["vinted_id"],
                exc,
            )

    # 2. Fallback para foto única (com botão inline)
    if photo_list:
        try:
            tg_post(
                "sendPhoto",
                payload={
                    "chat_id": str(CHAT_ID),
                    "caption": caption_single,
                    "parse_mode": "HTML",
                    "reply_markup": json.dumps(reply_markup),
                },
                files={"photo": (f"deal_{item['vinted_id']}.jpg", photo_list[0], "image/jpeg")},
            )
            return
        except Exception as exc:
            log.warning("sendPhoto falhou para #%s (%s); a tentar sendMessage.", item["vinted_id"], exc)

    # 3. Fallback final em texto (com botão inline)
    tg_post(
        "sendMessage",
        payload={
            "chat_id": CHAT_ID,
            "text": caption_single[:4096],
            "parse_mode": "HTML",
            "disable_web_page_preview": False,
            "reply_markup": reply_markup,
        },
    )


# =============================================================================
# 3. PARSER HTML MULTI-ESTRATÉGIA (JSON + DATA-TESTID + DOM GENÉRICO)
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


def _vinted_photo_canonical_key(url: str) -> str:
    """Normaliza variantes de resolução da mesma foto Vinted (ex.: /310x430/ vs /f800/)."""
    parsed = urlparse(url.strip())
    path = parsed.path or ""
    norm_path = re.sub(r"/(?:f\d+|\d+x\d+|x\d+|\d+x)(?=/)", "", path)
    return f"{parsed.netloc.lower()}{norm_path}"


def _vinted_photo_resolution_score(url: str) -> int:
    low = url.lower()
    if "/f1024/" in low or "/f800/" in low or "full_size" in low:
        return 3
    m = re.search(r"/(\d+)x(\d+)/", low)
    if m:
        return 2 if max(int(m.group(1)), int(m.group(2))) >= 600 else 1
    return 2


def deduplicate_photo_urls(urls: list[str]) -> list[str]:
    """Remove duplicados (incluindo miniaturas da mesma foto) preservando ordem e maior resolução."""
    order: list[str] = []
    best_by_key: dict[str, tuple[int, str]] = {}
    for raw_u in urls:
        u = str(raw_u or "").strip()
        if not u or not u.startswith(("http://", "https://")):
            continue
        low = u.lower()
        if "/avatars/" in low or "avatar" in low or "/icons/" in low:
            continue
        key = _vinted_photo_canonical_key(u)
        res_score = _vinted_photo_resolution_score(u)
        if key not in best_by_key:
            order.append(key)
            best_by_key[key] = (res_score, u)
        elif res_score > best_by_key[key][0]:
            best_by_key[key] = (res_score, u)
    return [best_by_key[k][1] for k in order]


def _balanced_head_tail_split(limit: int) -> tuple[int, int]:
    """Divide o limite entre início e fim sem sobreposição (ex.: 8 -> 4+4; 10 -> 5+5; 5 -> 2+3)."""
    if limit <= 1:
        return (1, 0)
    if limit == 2:
        return (1, 1)
    if limit == 3:
        return (1, 2)
    head = limit // 2
    return (head, limit - head)


def select_audit_photo_urls(
    urls: list[str], max_photos: int = MAX_AUDIT_PHOTOS
) -> list[str]:
    """
    Seleciona até max_photos (default: 10) fotografias do anúncio preservando a ordem e sem duplicados:
    - Até max_photos: devolve todas.
    - Mais do que max_photos: amostragem balanceada (ex.: 8 -> 4 primeiras + 4 últimas; 10 -> 5 + 5),
      garantindo início (frente/geral) e fim (costas, etiquetas e fita métrica).
    """
    unique = deduplicate_photo_urls(urls)
    if not unique or max_photos <= 0:
        return []
    if len(unique) <= max_photos:
        return unique
    head, tail = _balanced_head_tail_split(max_photos)
    if tail <= 0:
        return unique[:head]
    return unique[:head] + unique[-tail:]


def _pick_head_tail_bytes(photos_bytes: list[bytes], limit: int) -> list[bytes]:
    if not photos_bytes or limit <= 0:
        return []
    if len(photos_bytes) <= limit:
        return list(photos_bytes)
    head, tail = _balanced_head_tail_split(limit)
    if tail <= 0:
        return list(photos_bytes[:head])
    return list(photos_bytes[:head]) + list(photos_bytes[-tail:])


def select_alert_photo_urls(
    urls: list[str], max_photos: int = MAX_ALERT_PHOTOS
) -> list[str]:
    """
    Seleciona até max_photos (máx. 10, limite do álbum Telegram) em ordem:
    - Até max_photos: devolve todas.
    - Mais do que max_photos: primeiras (max_photos - 1) + última foto (etiqueta).
    """
    unique = deduplicate_photo_urls(urls)
    if not unique or max_photos <= 0:
        return []
    if len(unique) <= max_photos:
        return unique
    if max_photos >= 2:
        return unique[: max_photos - 1] + [unique[-1]]
    return unique[:1]


def extract_all_photo_urls(raw_item: dict[str, Any]) -> list[str]:
    urls: list[str] = []
    for key in ("photos", "images", "imageUrls", "photoUrls"):
        val = raw_item.get(key)
        if isinstance(val, list):
            for entry in val:
                if isinstance(entry, str) and entry.strip():
                    urls.append(entry.strip())
                elif isinstance(entry, dict):
                    u = (
                        entry.get("full_size_url")
                        or (entry.get("high_resolution") or {}).get("url")
                        or entry.get("url")
                    )
                    if u:
                        urls.append(str(u).strip())
    if not urls:
        for key in ("photo", "image", "imageUrl"):
            val = raw_item.get(key)
            if isinstance(val, str) and val.strip():
                urls.append(val.strip())
            elif isinstance(val, dict):
                u = (
                    val.get("full_size_url")
                    or (val.get("high_resolution") or {}).get("url")
                    or val.get("url")
                )
                if u:
                    urls.append(str(u).strip())
    return deduplicate_photo_urls(urls)


def extract_photo_urls(
    raw_item: dict[str, Any], max_photos: int = MAX_AUDIT_PHOTOS
) -> list[str]:
    return select_audit_photo_urls(extract_all_photo_urls(raw_item), max_photos=max_photos)


def normalize_raw_vinted_items(raw_items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for r in raw_items:
        if not isinstance(r, dict):
            continue
        vid = str(r.get("id") or r.get("itemId") or r.get("item_id") or "").strip()
        title = str(r.get("title") or "").strip()
        if not vid or not title or vid in seen_ids:
            continue
        seen_ids.add(vid)
        raw_cond = pick_text_field(r, "condition", "item_condition", "status")
        if raw_cond.upper() in ("ACTIVE", "SOLD", "DRAFT"):
            raw_cond = ""
        raw_all_photo_urls = extract_all_photo_urls(r)
        all_photo_urls = select_alert_photo_urls(
            raw_all_photo_urls, max_photos=MAX_ALERT_PHOTOS
        )
        photo_urls = select_audit_photo_urls(raw_all_photo_urls, max_photos=MAX_AUDIT_PHOTOS)
        raw_url = str(r.get("url") or r.get("path") or f"/items/{vid}").strip()
        if raw_url.startswith("/"):
            raw_url = f"https://www.vinted.pt{raw_url}"
        meas_label, meas_w, meas_l = extract_measurements_from_raw_item(r)
        seller_cc, seller_country_lbl = extract_seller_country_from_raw_item(r)
        normalized.append(
            {
                "vinted_id": vid,
                "title": title,
                "description": pick_text_field(r, "description", "itemDescription", "item_description"),
                "brand": pick_text_field(r, "brand_title", "brand", "brandName", "brand_name"),
                "size": pick_text_field(r, "size_title", "size", "sizeName", "size_name"),
                "condition": raw_cond,
                "seller_country_code": seller_cc,
                "seller_country": seller_country_lbl,
                "measurements": meas_label,
                "measurement_width_cm": meas_w,
                "measurement_length_cm": meas_l,
                "price": parse_price(
                    r.get("price") or r.get("price_numeric") or r.get("total_item_price")
                ),
                "favourites": int(
                    r.get("favourite_count") or r.get("favouriteCount") or r.get("favourites") or 0
                ),
                "url": raw_url,
                "cover_url": photo_urls[0] if photo_urls else "",
                "photo_urls": photo_urls,
                "all_photo_urls": all_photo_urls,
                "total_photos_found": len(raw_all_photo_urls),
            }
        )
    return normalized


def _find_item_lists_recursive(node: Any, collected: list[dict[str, Any]]) -> None:
    if isinstance(node, dict):
        if "id" in node and "title" in node and ("price" in node or "total_item_price" in node):
            if isinstance(node.get("title"), str) and str(node.get("id")).isdigit():
                collected.append(node)
                return
        for val in node.values():
            if isinstance(val, (dict, list)):
                _find_item_lists_recursive(val, collected)
    elif isinstance(node, list):
        for elem in node:
            if isinstance(elem, (dict, list)):
                _find_item_lists_recursive(elem, collected)


def _humanize_vinted_slug(url: str) -> str:
    m = re.search(r"/items/\d+-([^/?#]+)", url)
    if not m:
        return ""
    return re.sub(r"[-_]+", " ", m.group(1)).strip().capitalize()


def _extract_first_eur_price(text: str) -> float:
    m = re.search(r"(\d+(?:[.,]\d{1,2})?)\s*€|€\s*(\d+(?:[.,]\d{1,2})?)", text)
    if not m:
        return 0.0
    raw_p = m.group(1) or m.group(2)
    return float(raw_p.replace(",", "."))


def _parse_vinted_card_summary_text(summary: str) -> dict[str, Any]:
    """
    Interpreta strings de acessibilidade/title/alt da Vinted (PT/ES/FR/EN), ex.:
    'Camisa Oxford Azul, marca: Polo Ralph Lauren, estado: Muito bom, tamanho: L, 18,00 €, 19,60 € inclui...'
    """
    clean = html.unescape(summary or "").strip()
    if not clean:
        return {"title": "", "brand": "", "size": "", "condition": "", "price": 0.0}

    parts = [p.strip() for p in clean.split(",") if p.strip()]
    base_title = parts[0] if parts else ""
    if re.search(r"^(?:marca|brand|marque|tamanho|talla|size|estado|condition)\s*:", base_title, re.IGNORECASE):
        base_title = ""

    brand, size, cond = "", "", ""
    m_brand = re.search(r"(?:marca|brand|marque)\s*:\s*([^,]+)", clean, re.IGNORECASE)
    if m_brand:
        brand = m_brand.group(1).strip()
    m_size = re.search(r"(?:tamanho|talla|taille|size|taglia)\s*:\s*([^,]+)", clean, re.IGNORECASE)
    if m_size:
        size = m_size.group(1).strip()
    m_cond = re.search(r"(?:estado|condition|état|condizioni)\s*:\s*([^,]+)", clean, re.IGNORECASE)
    if m_cond:
        cond = m_cond.group(1).strip()

    price = _extract_first_eur_price(clean)
    return {"title": base_title, "brand": brand, "size": size, "condition": cond, "price": price}


def _parse_subtitle_size_cond(subtitle: str) -> tuple[str, str]:
    """Interpreta subtítulos de cartão Vinted como 'L · Muito bom' ou 'M / 48 · Novo sem etiquetas'."""
    clean = html.unescape(subtitle or "").strip()
    if not clean:
        return "", ""
    parts = [p.strip() for p in re.split(r"\s*[·•|]\s*", clean) if p.strip()]
    size, cond = "", ""
    for p in parts:
        pl = p.lower()
        if pl in CONDITION_RANK:
            cond = p
        elif not size and len(p) <= 18:
            size = p
    return size, cond


class _VintedDOMParser(HTMLParser):
    """
    Parser HTML em passagem única (stdlib, sem dependências) para o DOM renderizado da Vinted:
    - Recolhe elementos por data-testid="product-item-id-<ID>--<campo>"
    - Recolhe também qualquer <a href=".../items/<ID>..."> e as imagens/textos da vizinhança
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.page_title = ""
        self._in_title = False

        # Registo por ID de produto (data-testid="product-item-id-<ID>...")
        self.items_by_id: dict[str, dict[str, Any]] = {}
        self.item_order: list[str] = []

        # Pilha ativa de data-testid para capturar texto dentro do elemento
        self._active_capture: list[tuple[str, str, int]] = []  # (vid, field, depth)
        self._depth = 0

        # Fallback por links/imagens sequenciais no documento
        self.recent_imgs: list[tuple[int, str, str]] = []  # (seq, src, alt)
        self.seq = 0
        self.current_card_vid: str | None = None
        self.current_card_depth: int = 0
        self.sample_testids: list[str] = []
        self.sample_item_link: str = ""

    def _ensure_item(self, vid: str) -> dict[str, Any]:
        if vid not in self.items_by_id:
            self.items_by_id[vid] = {
                "id": vid,
                "url": f"https://www.vinted.pt/items/{vid}",
                "title": "",
                "brand": "",
                "size": "",
                "condition": "",
                "price": 0.0,
                "photos": [],
                "desc_title": "",
                "desc_subtitle": "",
                "price_text": "",
                "card_texts": [],
            }
            self.item_order.append(vid)
        return self.items_by_id[vid]

    def _merge_summary(self, rec: dict[str, Any], summary_str: str) -> None:
        parsed = _parse_vinted_card_summary_text(summary_str)
        if parsed["title"] and not rec["title"]:
            rec["title"] = parsed["title"]
        if parsed["brand"] and not rec["brand"]:
            rec["brand"] = parsed["brand"]
        if parsed["size"] and not rec["size"]:
            rec["size"] = parsed["size"]
        if parsed["condition"] and not rec["condition"]:
            rec["condition"] = parsed["condition"]
        if parsed["price"] > 0 and rec["price"] <= 0:
            rec["price"] = parsed["price"]

    def _add_photo(self, rec: dict[str, Any], src: str) -> None:
        if not src or "vinted.net" not in src or "/avatars/" in src:
            return
        if src not in rec["photos"]:
            rec["photos"].append(src)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._depth += 1
        self.seq += 1
        amap = {k.lower(): (v or "") for k, v in attrs}

        if tag == "title":
            self._in_title = True

        testid = amap.get("data-testid", "")
        if testid and len(self.sample_testids) < 8:
            low_t = testid.lower()
            if any(k in low_t for k in ("product-item", "grid-item", "catalog", "feed")) and testid not in self.sample_testids:
                self.sample_testids.append(testid[:70])

        # 1. Elementos com data-testid="product-item-id-<ID>..."
        m_tid = re.match(r"product-item-id-(\d+)(?:--(.+))?$", testid)
        if m_tid:
            vid = m_tid.group(1)
            field = (m_tid.group(2) or "root").lower()
            rec = self._ensure_item(vid)
            if field == "root":
                self.current_card_vid = vid
                self.current_card_depth = self._depth
            if tag == "a":
                href = amap.get("href", "")
                if "/items/" in href:
                    rec["url"] = href
                for attr_name in ("title", "aria-label"):
                    if amap.get(attr_name):
                        self._merge_summary(rec, amap[attr_name])
            elif tag == "img":
                src = amap.get("src") or amap.get("data-src") or ""
                if not src and amap.get("srcset"):
                    src = amap["srcset"].split(",")[0].strip().split(" ")[0]
                self._add_photo(rec, src)
                if amap.get("alt"):
                    self._merge_summary(rec, amap["alt"])
            elif field in ("description-title", "description-subtitle", "price-text", "title-content"):
                self._active_capture.append((vid, field, self._depth))
            return

        # 2. Imagens genéricas de produto Vinted (associa ao cartão ativo ou guarda para o link seguinte)
        if tag == "img":
            src = amap.get("src") or amap.get("data-src") or ""
            if not src and amap.get("srcset"):
                src = amap["srcset"].split(",")[0].strip().split(" ")[0]
            alt = amap.get("alt", "")
            if src and "vinted.net" in src and "/avatars/" not in src:
                if self.current_card_vid:
                    rec = self._ensure_item(self.current_card_vid)
                    self._add_photo(rec, src)
                    if alt:
                        self._merge_summary(rec, alt)
                self.recent_imgs.append((self.seq, src, alt))
                if len(self.recent_imgs) > 6:
                    self.recent_imgs.pop(0)

        # 3. Qualquer link <a href=".../items/<ID>...">
        if tag == "a":
            href = amap.get("href", "")
            m_href = re.search(r"/items/(\d+)", href)
            if m_href:
                vid = m_href.group(1)
                if not self.sample_item_link:
                    self.sample_item_link = (
                        f"<a href={href[:80]!r} title={amap.get('title','')[:100]!r} "
                        f"aria-label={amap.get('aria-label','')[:80]!r} data-testid={testid!r}>"
                    )
                rec = self._ensure_item(vid)
                rec["url"] = href
                self.current_card_vid = vid
                self.current_card_depth = max(1, self._depth - 2)
                for attr_name in ("title", "aria-label"):
                    if amap.get(attr_name):
                        self._merge_summary(rec, amap[attr_name])
                # Associa imagem imediatamente anterior no DOM (típico no overlay-link da Vinted)
                if not rec["photos"] and self.recent_imgs:
                    last_seq, last_src, last_alt = self.recent_imgs[-1]
                    if self.seq - last_seq <= 15:
                        self._add_photo(rec, last_src)
                        if last_alt:
                            self._merge_summary(rec, last_alt)

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self._in_title = False
        while self._active_capture and self._active_capture[-1][2] >= self._depth:
            self._active_capture.pop()
        if self.current_card_vid and self._depth < self.current_card_depth:
            self.current_card_vid = None
        self._depth = max(0, self._depth - 1)

    def handle_data(self, data: str) -> None:
        txt = data.strip()
        if not txt:
            return
        if self._in_title:
            self.page_title += txt
        if self._active_capture:
            vid, field, _ = self._active_capture[-1]
            rec = self.items_by_id.get(vid)
            if rec:
                if field == "description-title":
                    rec["desc_title"] = (rec["desc_title"] + " " + txt).strip()
                elif field == "description-subtitle":
                    rec["desc_subtitle"] = (rec["desc_subtitle"] + " " + txt).strip()
                elif field == "price-text":
                    rec["price_text"] = (rec["price_text"] + " " + txt).strip()
                elif field == "title-content":
                    rec["card_texts"].append(txt)
        elif self.current_card_vid:
            rec = self.items_by_id.get(self.current_card_vid)
            if rec and len(rec["card_texts"]) < 12:
                rec["card_texts"].append(txt)

    def to_raw_items(self, max_items: int) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        for vid in self.item_order:
            rec = self.items_by_id[vid]
            # Completa preço a partir de price-text ou textos do cartão
            if rec["price"] <= 0 and rec["price_text"]:
                rec["price"] = _extract_first_eur_price(rec["price_text"])
            if rec["price"] <= 0 and rec["card_texts"]:
                for t in rec["card_texts"]:
                    p = _extract_first_eur_price(t)
                    if p > 0:
                        rec["price"] = p
                        break

            # Completa marca / tamanho / estado a partir de description-title / subtitle
            if rec["desc_title"] and not rec["brand"]:
                rec["brand"] = rec["desc_title"]
            if rec["desc_subtitle"]:
                sz, cd = _parse_subtitle_size_cond(rec["desc_subtitle"])
                if sz and not rec["size"]:
                    rec["size"] = sz
                if cd and not rec["condition"]:
                    rec["condition"] = cd

            # Completa título a partir do slug do URL ou description-title
            if not rec["title"]:
                rec["title"] = _humanize_vinted_slug(rec["url"]) or rec["desc_title"]

            if rec["price"] > 0 and rec["title"]:
                results.append(
                    {
                        "id": vid,
                        "title": rec["title"],
                        "brand_title": rec["brand"],
                        "size_title": rec["size"],
                        "condition": rec["condition"],
                        "price": rec["price"],
                        "url": rec["url"],
                        "photos": select_audit_photo_urls(rec["photos"], max_photos=MAX_AUDIT_PHOTOS),
                    }
                )
            if len(results) >= max_items:
                break
        return results


def _log_html_diagnostics(source_label: str, html_text: str, dom_parser: _VintedDOMParser | None) -> None:
    title = (dom_parser.page_title if dom_parser else "")[:90]
    n_links = len(re.findall(r"/items/\d+", html_text))
    n_tids = len(re.findall(r"product-item-id-\d+", html_text))
    n_imgs = len(re.findall(r"images\d*\.vinted\.net", html_text))
    sample_tids = (dom_parser.sample_testids[:4] if dom_parser else [])
    sample_link = (dom_parser.sample_item_link if dom_parser else "")
    log.warning(
        "  [%s · diagnóstico] bytes=%d | <title>=%r | links_items=%d | product_testids=%d | vinted_imgs=%d | testids=%s | sample_a=%s",
        source_label,
        len(html_text),
        title,
        n_links,
        n_tids,
        n_imgs,
        sample_tids,
        sample_link[:180],
    )


def parse_vinted_catalog_html(
    html_text: str, max_items: int = 15, source_label: str = "html"
) -> list[dict[str, Any]]:
    """
    Extrai anúncios de uma página HTML do catálogo da Vinted (Direto, ZenRows, ScrapingAnt ou Scrape.do):
    1. <script id="__NEXT_DATA__">
    2. Next.js App Router flight chunks (self.__next_f.push)
    3. DOM renderizado via _VintedDOMParser (data-testid="product-item-id-*" + links /items/<id>)
    """
    if not html_text or len(html_text) < 500:
        return []

    collected: list[dict[str, Any]] = []

    # 1. __NEXT_DATA__
    m_next = re.search(
        r'<script[^>]+id=["\']__NEXT_DATA__["\'][^>]*>([\s\S]*?)</script>',
        html_text,
        re.IGNORECASE,
    )
    if m_next:
        try:
            blob = json.loads(m_next.group(1).strip())
            _find_item_lists_recursive(blob, collected)
        except Exception:
            pass
    if collected:
        return normalize_raw_vinted_items(collected)[:max_items]

    # 2. Next.js RSC flight chunks
    if "__next_f.push" in html_text:
        for m_push in re.finditer(r'self\.__next_f\.push\(\[\s*\d+\s*,\s*("(?:\\.|[^"\\])*")\s*\]\)', html_text):
            try:
                decoded_chunk = json.loads(m_push.group(1))
            except Exception:
                continue
            if '"items"' not in decoded_chunk and '"brand_title"' not in decoded_chunk:
                continue
            for m_arr in re.finditer(r'"items"\s*:\s*\[', decoded_chunk):
                start = m_arr.end() - 1
                depth, in_str, esc = 0, False, False
                end = -1
                for idx in range(start, len(decoded_chunk)):
                    ch = decoded_chunk[idx]
                    if esc:
                        esc = False
                        continue
                    if ch == "\\" and in_str:
                        esc = True
                        continue
                    if ch == '"':
                        in_str = not in_str
                        continue
                    if in_str:
                        continue
                    if ch == "[":
                        depth += 1
                    elif ch == "]":
                        depth -= 1
                        if depth == 0:
                            end = idx + 1
                            break
                if end > start:
                    try:
                        arr = json.loads(decoded_chunk[start:end])
                        if isinstance(arr, list):
                            _find_item_lists_recursive(arr, collected)
                    except Exception:
                        pass
        if collected:
            return normalize_raw_vinted_items(collected)[:max_items]

    # 3. DOM renderizado completo (data-testid + links /items/<id> + imagens + preços)
    dom = _VintedDOMParser()
    try:
        dom.feed(html_text)
        dom.close()
    except Exception as exc:
        log.debug("Aviso não crítico no DOMParser: %s", exc)

    dom_raw = dom.to_raw_items(max_items=max_items)
    if dom_raw:
        return normalize_raw_vinted_items(dom_raw)[:max_items]

    if len(html_text) >= 10000:
        _log_html_diagnostics(source_label, html_text, dom)
    return []


# =============================================================================
# 4. RECOLHA EM 3 CAMADAS: DIRETO ($0) → ZENROWS/SCRAPINGANT/SCRAPE.DO → APIFY
# =============================================================================
def _init_direct_session(force_refresh: bool = False) -> Any:
    global _DIRECT_SESSION
    if _DIRECT_SESSION is not None and not force_refresh:
        return _DIRECT_SESSION

    if cffi_requests is not None:
        sess = cffi_requests.Session(impersonate="chrome")
    else:
        sess = requests.Session()
        sess.headers.update(HTTP_HEADERS)

    sess.headers.update(
        {
            "Accept-Language": "pt-PT,pt;q=0.9,en;q=0.8",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        }
    )
    _DIRECT_SESSION = sess
    return sess


def fetch_watch_items_direct(watch: dict[str, Any]) -> list[dict[str, Any]] | None:
    global _DIRECT_BLOCKED
    if _DIRECT_BLOCKED:
        return None

    max_items = int(watch.get("max_items") or 15)
    url = watch["url"]

    try:
        sess = _init_direct_session()
        page_resp = sess.get(url, timeout=22)
        final_url = str(getattr(page_resp, "url", url))

        if page_resp.status_code in (401, 403, 404, 429):
            _DIRECT_BLOCKED = True
            if QUOTA:
                QUOTA.record_direct(0, ok=False)
            log.info(
                "  [Direto $0] Catálogo bloqueado/indisponível (HTTP %d | url=%s); a avançar para fallback.",
                page_resp.status_code,
                final_url[:70],
            )
            return None

        if page_resp.ok:
            html_items = parse_vinted_catalog_html(page_resp.text, max_items=max_items, source_label="direto")
            if html_items:
                if QUOTA:
                    QUOTA.record_direct(len(html_items), ok=True)
                log.info("  [Direto $0 · HTML] %d anúncios recolhidos gratuitamente.", len(html_items))
                return html_items

            parsed_final = urlparse(final_url)
            origin = f"{parsed_final.scheme or 'https'}://{parsed_final.netloc or 'www.vinted.pt'}"
            query_pairs = list(parse_qsl(urlparse(url).query, keep_blank_values=False))
            api_resp = sess.get(
                f"{origin}/api/v2/catalog/items",
                params=query_pairs + [("per_page", str(max_items)), ("page", "1")],
                headers={
                    "Accept": "application/json, text/plain, */*",
                    "Referer": final_url,
                },
                timeout=20,
            )
            if api_resp.ok:
                payload = api_resp.json()
                raw_items = payload.get("items") if isinstance(payload, dict) else None
                if isinstance(raw_items, list) and raw_items:
                    items = normalize_raw_vinted_items(raw_items)[:max_items]
                    if QUOTA:
                        QUOTA.record_direct(len(items), ok=True)
                    log.info("  [Direto $0 · API] %d anúncios recolhidos gratuitamente.", len(items))
                    return items

            log.info(
                "  [Direto $0] HTML 200 (%d bytes) sem artigos + API HTTP %d (%s); a avançar para fallback.",
                len(page_resp.text),
                api_resp.status_code,
                origin,
            )
        _DIRECT_BLOCKED = True
        if QUOTA:
            QUOTA.record_direct(0, ok=False)
        return None
    except Exception as exc:
        _DIRECT_BLOCKED = True
        if QUOTA:
            QUOTA.record_direct(0, ok=False)
        log.info("  [Direto $0] Falhou (%s); a avançar para fallback.", str(exc)[:120])
        return None


def _raise_with_body(resp: requests.Response, provider: str) -> None:
    if not resp.ok:
        snippet = re.sub(r"\s+", " ", resp.text or "")[:200]
        raise RuntimeError(f"HTTP {resp.status_code} ({provider}): {snippet}")


def _call_zenrows(url: str) -> str:
    resp = requests.get(
        "https://api.zenrows.com/v1/",
        params={
            "apikey": ZENROWS_API_KEY,
            "url": url,
            "js_render": "true",
            "premium_proxy": "true",
            "proxy_country": "pt",
            "wait": "3000",
        },
        timeout=95,
    )
    if resp.status_code in (401, 402, 403, 429):
        _EXHAUSTED_FREE_SCRAPERS.add("zenrows")
    _raise_with_body(resp, "zenrows")
    return resp.text


def _call_scrapingant(url: str) -> str:
    # Nota: ScrapingAnt suporta ES/FR/DE/IT/NL/GB/US (não suporta código 'PT'); ES partilha o catálogo Vinted PT/ES
    resp = requests.get(
        "https://api.scrapingant.com/v2/general",
        params={
            "x-api-key": SCRAPINGANT_API_KEY,
            "url": url,
            "browser": "true",
            "proxy_type": "residential",
            "proxy_country": "ES",
        },
        timeout=95,
    )
    if resp.status_code in (401, 402, 403, 429):
        _EXHAUSTED_FREE_SCRAPERS.add("scrapingant")
    _raise_with_body(resp, "scrapingant")
    return resp.text


def _call_scrapedo(url: str) -> str:
    resp = requests.get(
        "https://api.scrape.do/",
        params={
            "token": SCRAPEDO_API_KEY,
            "url": url,
            "super": "true",
            "render": "true",
            "geoCode": "pt",
            "customWait": "3000",
        },
        timeout=95,
    )
    if resp.status_code in (401, 402, 403, 429):
        _EXHAUSTED_FREE_SCRAPERS.add("scrapedo")
    _raise_with_body(resp, "scrapedo")
    return resp.text


def fetch_watch_items_free_proxies(watch: dict[str, Any]) -> list[dict[str, Any]] | None:
    providers = []
    if ZENROWS_API_KEY and "zenrows" not in _EXHAUSTED_FREE_SCRAPERS:
        providers.append(("zenrows", _call_zenrows))
    if SCRAPINGANT_API_KEY and "scrapingant" not in _EXHAUSTED_FREE_SCRAPERS:
        providers.append(("scrapingant", _call_scrapingant))
    if SCRAPEDO_API_KEY and "scrapedo" not in _EXHAUSTED_FREE_SCRAPERS:
        providers.append(("scrapedo", _call_scrapedo))

    if not providers:
        return None

    max_items = int(watch.get("max_items") or 15)
    for pname, fn in providers:
        try:
            html_text = fn(watch["url"])
            items = parse_vinted_catalog_html(html_text, max_items=max_items, source_label=pname)
            if items:
                if QUOTA:
                    QUOTA.record_scraper(pname, len(items), ok=True)
                log.info("  [%s] %d anúncios recolhidos.", pname, len(items))
                return items
            if QUOTA:
                QUOTA.record_scraper(pname, 0, ok=False)
            log.warning("  [%s] Devolveu HTML (%d bytes) mas 0 artigos extraídos.", pname, len(html_text))
        except Exception as exc:
            if QUOTA:
                QUOTA.record_scraper(pname, 0, ok=False)
            log.warning("  [%s] Falhou: %s", pname, str(exc)[:220])
    return None


def _get_available_apify_token() -> str | None:
    for idx, tok in enumerate(APIFY_TOKENS):
        if tok in _APIFY_TOKEN_HEALTH:
            if _APIFY_TOKEN_HEALTH[tok]:
                return tok
            continue

        snap = fetch_apify_limits(tok)
        if snap is None:
            _APIFY_TOKEN_HEALTH[tok] = True
            return tok

        reserve = APIFY_RESERVE_USD if idx == 0 else 0.05
        rem = snap.get("remaining_usd", 0.0)
        if snap.get("limit_usd", 0.0) > 0 and rem <= reserve:
            _APIFY_TOKEN_HEALTH[tok] = False
            log.warning(
                "Apify Conta %d abaixo da reserva de segurança ($%.2f restantes <= $%.2f reservados para Vendas) — ignorada.",
                idx + 1,
                rem,
                reserve,
            )
            continue

        _APIFY_TOKEN_HEALTH[tok] = True
        return tok
    return None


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

    last_exc: Exception | None = None
    while True:
        token = _get_available_apify_token()
        if not token:
            raise RuntimeError("Sem token Apify disponível acima da reserva de segurança.")
        try:
            resp = requests.post(
                endpoint,
                params={"token": token, "clean": "true"},
                json=actor_input,
                timeout=150,
            )
            if resp.status_code in (402, 403):
                _APIFY_TOKEN_HEALTH[token] = False
                log.warning("Token Apify sem quota (HTTP %d); a tentar próximo token no pool...", resp.status_code)
                continue
            resp.raise_for_status()
            raw_items = resp.json()
            if not isinstance(raw_items, list):
                if QUOTA:
                    QUOTA.record_apify(0)
                return []
            if QUOTA:
                QUOTA.record_apify(len(raw_items))
            items = normalize_raw_vinted_items(raw_items)
            log.info("  [Fallback Apify] %d anúncios recolhidos.", len(items))
            return items
        except Exception as exc:
            last_exc = exc
            if any(code in str(exc) for code in ("402", "403")):
                _APIFY_TOKEN_HEALTH[token] = False
                continue
            raise
    raise RuntimeError(f"Apify falhou: {last_exc}")


# =============================================================================
# 5. FILTROS DETERMINÍSTICOS COM WORD-BOUNDARIES (CUSTO IA = 0 €)
# =============================================================================
def condition_meets_min(item_cond: str, min_cond: str) -> bool:
    if not min_cond or not item_cond:
        return True
    min_rank = CONDITION_RANK.get(min_cond.lower().strip(), 0)
    item_rank = CONDITION_RANK.get(item_cond.lower().strip(), 3)
    return item_rank >= min_rank


_BOTTOM_ONLY_NUMERIC_SIZES = {"34", "35", "36", "44", "46"}
_VALID_SHIRT_COLLARS = {"41", "42"}

VINTAGE_KEYWORDS = ("old money", "y2k", "vintage", "retro")
UT_PATTERN = re.compile(r"\b(ut|kaws|warhol)\b", re.IGNORECASE)
SHIRT_WORDS = ("camisa", "chemise", "camicia", "overhemd", "hemd", "shirt")
NON_POLO_WORDS = (
    "camisa", "chemise", "camicia", "overhemd", "hemd", "shirt",
    "t-shirt", "tshirt", "tee", "camiseta", "maglietta",
    "pull", "pullover", "jersey", "camisola", "malha", "maglione", "maglia",
    "sweater", "suéter", "sueter", "trui", "tricot", "maille",
    "sweat", "sweatshirt", "sudadera", "felpa", "hoodie",
    "casaco", "veste", "vest", "cazadora", "chaqueta", "jacket", "coat",
    "blouson", "manteau", "abrigo", "sobretudo", "trench", "anorak",
    "bomber", "giacca", "giubbotto", "doudoune", "parka", "blazer",
    "sobrecamisa", "overshirt", "surchemise", "gilet", "colete", "cardigan",
    "calças", "calcas", "pantalon", "pantalones", "pantaloni", "trousers",
    "chinos", "chino", "jeans", "vaquero", "vaqueros", "bermuda", "bermudas",
)
SHORT_SLEEVE_PATTERN = re.compile(
    r"\b(manga\s+curta|manches?\s+courtes?|manga\s+corta|manic(?:a|he)\s+cort[ae]|short\s+sleeves?)\b",
    re.IGNORECASE,
)
BAD_COLLAR_PATTERN = re.compile(
    r"\b(?:taglia|taille|talla|tamanho|size|col|colarinho|tg\.?|t\.?)\s*(?:3[6-9]|40|4[3-9]|50)\b",
    re.IGNORECASE,
)
SHIRT_INCH_PAIR_RE = re.compile(
    r"(?<![0-9])(1[4-8](?:\s*½|\s+1/2|[.,]5)?)\s*(?:\x22|''|in(?:ch(?:es)?)?)?\s*(?:[/\-·•x×]|\s)+\s*(3[0-7])\s*[/\-]\s*(3[1-8])(?!\s*cm)(?![0-9])",
    re.IGNORECASE,
)
SHIRT_SHORT_SLEEVE_INCH_RE = re.compile(
    r"(?<![0-9])(?:30\s*[/\-]\s*31|31\s*[/\-]\s*32|32\s*[/\-]\s*33)(?!\s*cm)(?![0-9])",
    re.IGNORECASE,
)
SHIRT_HALF_INCH_COLLAR_RE = re.compile(
    r"(?<![0-9])(1[4-8])(?:\s*½|\s+1/2)(?!\s*cm)(?![0-9])",
    re.IGNORECASE,
)
SHIRT_PREFIXED_INCH_COLLAR_RE = re.compile(
    r"\b(?:collar|colarinho|col|neck|size|tamanho|talla|taille)\s*[:=]?\s*(1[4-8](?:\s*½|\s+1/2|[.,]5)?)(?:\s*(?:\x22|''|in(?:ch(?:es)?)?))?(?!\s*cm)(?![0-9])",
    re.IGNORECASE,
)
_VALID_SHIRT_INCH_COLLARS = {16.0, 16.5}
_AI_SPORT_NEGATION_RE = re.compile(
    r"(?:\bn[ãa]o\s+(?:[ée]\s+)?(?:um\s+|uma\s+)?|\bsem\s+(?:aspeto\s+de\s+|estilo\s+de\s+|estilo\s+)?|\bnem\s+|\blonge\s+de\s+|\bfora\s+de\s+|\bevitar\s+(?:usar\s+com\s+)?|\bcombina(?:r|ndo)?\s+(?:bem\s+)?com\s+|\busar\s+com\s+|\bnot\s+(?:a\s+)?|\bno\s+|\bsans\s+)[^.;,\n]{0,24}$",
    re.IGNORECASE,
)


def _parse_inch_collar_val(raw: str) -> float | None:
    s = (raw or "").strip().lower().replace(",", ".")
    if not s:
        return None
    if "½" in s or "1/2" in s:
        m = re.search(r"(\d+)", s)
        return (float(m.group(1)) + 0.5) if m else None
    try:
        return float(s)
    except ValueError:
        return None


def check_shirt_inch_collar_sleeve_violation(text: str) -> str | None:
    """
    Valida tamanhos de camisas em polegadas (US/UK):
    - Aceita colarinho 16–16½ (16.5) com manga 34/35 (ou >= 34).
    - Rejeita manga curta em polegadas (32/33, 31/32, 30/31) e colarinho fora de 16–16½ (<= 15½ ou >= 17).
    """
    if not text or not text.strip():
        return None
    clean = str(text)

    for m in SHIRT_INCH_PAIR_RE.finditer(clean):
        col_val = _parse_inch_collar_val(m.group(1))
        slv_lo = int(m.group(2))
        slv_hi = int(m.group(3))
        if col_val is not None and col_val not in _VALID_SHIRT_INCH_COLLARS:
            return f"colarinho de camisa em polegadas fora de 16–16½ ({m.group(1).strip()})"
        if slv_lo <= 33 or slv_hi <= 33:
            return f"manga de camisa em polegadas curta ({slv_lo}/{slv_hi}; exigir 34/35)"

    m_slv = SHIRT_SHORT_SLEEVE_INCH_RE.search(clean)
    if m_slv:
        return f"manga de camisa em polegadas curta ({m_slv.group(0).strip()}; exigir 34/35)"

    for pat in (SHIRT_HALF_INCH_COLLAR_RE, SHIRT_PREFIXED_INCH_COLLAR_RE):
        for m in pat.finditer(clean):
            col_val = _parse_inch_collar_val(m.group(0) if pat is SHIRT_HALF_INCH_COLLAR_RE else m.group(1))
            if col_val is not None and col_val not in _VALID_SHIRT_INCH_COLLARS:
                return f"colarinho de camisa em polegadas fora de 16–16½ ({m.group(0).strip()})"
    return None


def find_sport_contradiction_in_ai_text(text: str) -> str | None:
    """
    Deteta quando o resumo/veredito da própria IA classifica a peça como roupa desportiva/polar
    (ex.: 'casaco de fato de treino', 'tracksuit', 'jogging', 'polar', 'fleece'), ignorando negações
    ou sugestões de combinação (ex.: 'sem aspeto de fato de treino', 'combina com calções').
    """
    if not text or not text.strip():
        return None
    for m in SPORT_SYNTHETIC_PATTERN.finditer(text):
        prefix = text[max(0, m.start() - 40) : m.start()]
        if _AI_SPORT_NEGATION_RE.search(prefix):
            continue
        return m.group(0).strip()
    return None
BAD_LACOSTE_SIZE_PATTERN = re.compile(
    r"\b(?:t|fr|taille|taglia|talla|tamanho|size)\s*\.?\s*(?:[1-4]|[6-9])\b",
    re.IGNORECASE,
)
AMBIGUOUS_SIZE_PATTERN = re.compile(
    r"\b(?:s\s*[/\-]\s*m|m\s*[/\-]\s*l|l\s*[/\-]\s*xl|xl\s*[/\-]\s*xxl)\b",
    re.IGNORECASE,
)
SPORT_SYNTHETIC_PATTERN = re.compile(
    r"(?<![0-9a-zà-ÿ])(?:"
    r"sweatpants|jogging|joggers?|track\s*pants|tracksuit|"
    r"surv[êe]tement|fato\s+de\s+treino|cal[çc][õo]es|shorts|"
    r"heattech|polar(?:es)?|polaires?|fleece|pile"
    r")(?![0-9a-zà-ÿ])",
    re.IGNORECASE,
)
VNECK_MULTI_LANG_PATTERN = re.compile(
    r"(?<![0-9a-zà-ÿ])(?:"
    r"(?:scollo|collo|cuello)\s+(?:a|en)\s*[\"'“”«»]?\s*v\s*[\"'“”«»]?"
    r"|v[\s-]+hals"
    r")(?![0-9a-zà-ÿ])",
    re.IGNORECASE,
)
UNDERWEAR_SOCKS_SWIM_PATTERN = re.compile(
    r"(?<![0-9a-zà-ÿ])(?:"
    r"boxers?|slips?(?!\s*[\-\s]?on)|cuecas?|cale[çc]ons?|underwear|sous[\s-]?v[êe]tements?"
    r"|chaussettes?|meias?|socks?|calcetines?|calzini"
    r"|ba[ñn]ador(?:es)?|maillot(?:\s+de\s+bain)?|short\s+de\s+bain|cal[çc][õo]es?\s+de\s+banho|swim\s*(?:shorts?|wear|trunks?)"
    r")(?![0-9a-zà-ÿ])",
    re.IGNORECASE,
)
HEADWEAR_TITLE_PATTERN = re.compile(
    r"(?<![0-9a-zà-ÿ])(?:bob|casquette|gorra|bon[ée]|chap[ée]u|beanie|bonnet)(?![0-9a-zà-ÿ])",
    re.IGNORECASE,
)
MULTI_ITEM_LOT_TITLE_PATTERN = re.compile(
    r"(?<![0-9a-zà-ÿ])(?:"
    r"lot(?:\s+de)?\s+(?:\d+|tenue|chemises?|pulls?|sweats?|camisas?|cal[çc]as|t[\s-]?shirts?)"
    r"|lote(?:\s+de)?\s+(?:\d+|dos|tres|tr[êe]s|dois|quatro|camisas?|pulls?|sweats?|cal[çc]as|t[\s-]?shirts?)"
    r"|conjunto\s+(?:de\s+)?\d+"
    r")(?![0-9a-zà-ÿ])",
    re.IGNORECASE,
)
KIDS_GARMENT_PATTERN = re.compile(
    r"(?<![0-9a-zà-ÿ])(?:"
    r"enfant|kids?|ni[ñn]os?|crian[çc]as?|junior|gar[çc]on|bambin[oi]"
    r"|(?:12\s*[/\-]\s*14|14\s*[/\-]\s*16|16\s*[/\-]\s*18)\s*(?:ans|anos|a[ñn]os|y|yrs|years)"
    r")(?![0-9a-zà-ÿ])",
    re.IGNORECASE,
)
EXCLUDED_SUBBRAND_PATTERN = re.compile(
    r"(?<![0-9a-zà-ÿ])(?:"
    r"lacoste\s+(?:sport|live)"
    r"|hilfiger\s+denim"
    r"|denim\s*&\s*supply"
    r"|dutti\s+sport"
    r"|izod"
    r"|gant\s+(?:us[ae]\s+)?sport(?:swear)?"
    r")(?![0-9a-zà-ÿ])",
    re.IGNORECASE,
)
_PANTS_UNIT_MEAS_RE = re.compile(
    r"\b\d+(?:[.,]\d+)?\s*(?:cm|mm|%|€|eur|euros?|gr|g|oz)\b",
    re.IGNORECASE,
)
_PANTS_IT_SIZE_RE = re.compile(
    r"\b(?:it|ita|italia)\s*\.?\s*(\d{2})\b|\btaglia\s+(?:it\s*\.?\s*)?(\d{2})\b",
    re.IGNORECASE,
)
_PANTS_WAIST_INSEAM_RE = re.compile(
    r"\b(?:w\s*\.?\s*)?(\d{2})\s*[/x×\-]\s*(?:l\s*\.?\s*)?(2[6-9]|3[0-6])\b",
    re.IGNORECASE,
)
_PANTS_W_SIZE_RE = re.compile(r"\bw\s*\.?\s*(\d{2})\b", re.IGNORECASE)
_PANTS_L_INSEAM_RE = re.compile(r"\bl\s*\.?\s*(2[6-9]|3[0-6])\b", re.IGNORECASE)
_PANTS_EU_EXPLICIT_RE = re.compile(
    r"\b(?:pt|es|fr|eu|eur)\s*\.?\s*(\d{2})\b",
    re.IGNORECASE,
)
_PANTS_PREFIXED_SIZE_RE = re.compile(
    r"\b(?:tamanho|talla|taille|size|tam\.?|tg\.?|n\.?[º°]?)\s*(\d{2})\b",
    re.IGNORECASE,
)
_PANTS_BAD_BARE_TITLE_NUM_RE = re.compile(
    r"(?<![#./\-])\b(2[8-9]|3[0-3]|3[7-9]|4[0-3]|45|47|4[8-9]|5[0-9]|60)\b(?![./\-])"
)
_PANTS_BARE_SIZE_NUM_RE = re.compile(r"(?<![#./\-])\b(\d{2})\b(?![./\-])")


def _pants_eu_or_w_violation_msg(num: int) -> str | None:
    if num in (34, 35, 36, 44, 46):
        return None
    if 38 <= num <= 42:
        return f"tamanho de calças PT/ES/FR <= 42 ({num} ≈ W{num - 10}; aceite apenas 44–46 / W34–W36)"
    if num <= 33:
        return f"cintura de calças <= W33 ({num}; aceite apenas W34–W36)"
    if 37 <= num <= 43:
        return f"tamanho de calças fora do intervalo ({num}; aceite apenas W34–W36 ou 44–46)"
    if num >= 48:
        return f"tamanho de calças PT/ES/FR >= 48 ({num}; aceite apenas 44–46 ou IT 50–52)"
    return f"tamanho de calças fora do intervalo ({num}; aceite apenas W34–W36 / 44–46 / IT 50–52)"


def _check_pants_size_text(text: str, *, strict_bare: bool = False) -> str | None:
    if not text or not text.strip():
        return None
    rem = _PANTS_UNIT_MEAS_RE.sub(" ", text.lower())
    rem = re.sub(r"\bwaist\s*33\s*[-–]\s*36(?:\s*(?:inch|in|\x22|''))?", " ", rem)

    # 1. Numeração italiana explícita (IT / taglia): aceitar apenas IT 50 e IT 52
    for m in _PANTS_IT_SIZE_RE.finditer(rem):
        n = int(m.group(1) or m.group(2))
        if n not in (50, 52):
            return f"tamanho italiano de calças fora de IT 50–52 (IT {n})"
    rem = _PANTS_IT_SIZE_RE.sub(" ", rem)

    # 2. Pares cintura/entreperna em polegadas (ex.: 32/32, W34/L32, 34x30)
    for m in _PANTS_WAIST_INSEAM_RE.finditer(rem):
        w_num, l_num = int(m.group(1)), int(m.group(2))
        if w_num not in (34, 35, 36):
            return f"cintura de calças fora de W34–W36 (W{w_num})"
        if l_num <= 30:
            return f"entreperna de calças curto (L{l_num}; mínimo L31)"
    rem = _PANTS_WAIST_INSEAM_RE.sub(" ", rem)

    # 3. Cintura explícita Wxx (aceitar apenas W34, W35, W36)
    for m in _PANTS_W_SIZE_RE.finditer(rem):
        w_num = int(m.group(1))
        if w_num not in (34, 35, 36):
            return f"cintura de calças fora de W34–W36 (W{w_num})"
    rem = _PANTS_W_SIZE_RE.sub(" ", rem)

    # 4. Entreperna explícito Lxx (rejeitar <= L30 e remover L32/L34 para não confundir com cintura)
    for m in _PANTS_L_INSEAM_RE.finditer(rem):
        l_num = int(m.group(1))
        if l_num <= 30:
            return f"entreperna de calças curto (L{l_num}; mínimo L31)"
    rem = _PANTS_L_INSEAM_RE.sub(" ", rem)

    # 5. Numeração PT/ES/FR/EU explícita (aceitar apenas 44 e 46)
    for m in _PANTS_EU_EXPLICIT_RE.finditer(rem):
        n = int(m.group(1))
        if n not in (44, 46):
            if n <= 42:
                return f"tamanho PT/ES/FR de calças <= 42 ({n}; aceite apenas 44–46)"
            return f"tamanho PT/ES/FR de calças fora de 44–46 ({n}; aceite apenas 44–46)"
    rem = _PANTS_EU_EXPLICIT_RE.sub(" ", rem)

    # 6. Números de 2 dígitos com prefixo de tamanho (tamanho/talla/taille/size)
    for m in _PANTS_PREFIXED_SIZE_RE.finditer(rem):
        n = int(m.group(1))
        err = _pants_eu_or_w_violation_msg(n)
        if err:
            return err
    rem = _PANTS_PREFIXED_SIZE_RE.sub(" ", rem)

    # 7. Números de 2 dígitos soltos
    if strict_bare:
        for m in _PANTS_BARE_SIZE_NUM_RE.finditer(rem):
            n = int(m.group(1))
            if 26 <= n <= 62:
                err = _pants_eu_or_w_violation_msg(n)
                if err:
                    return err
    else:
        for m in _PANTS_BAD_BARE_TITLE_NUM_RE.finditer(rem):
            n = int(m.group(1))
            err = _pants_eu_or_w_violation_msg(n)
            if err:
                return err

    return None


def check_pants_size_violation(
    title: str = "",
    size: str = "",
    label_size: str = "",
) -> str | None:
    """Valida tamanhos de calças no campo de etiqueta, tamanho Vinted e título."""
    for txt, is_strict in ((label_size, True), (size, True), (title, False)):
        err = _check_pants_size_text(txt, strict_bare=is_strict)
        if err:
            return err
    return None
UNIQLO_PREMIUM_HINT_PATTERN = re.compile(
    r"\b(?:caxemira|cashmere|penugem|penas|down|doudoune|puffer|plum[íi]fero)\b",
    re.IGNORECASE,
)
SYNTHETIC_FIBER_PCT_RE = re.compile(
    r"(\d{1,3})\s*%\s*(?:de\s+)?(?:poli[eé]ster|polyester|poliamida|polyamide|nylon|acr[ií]lico|acrylic|elastano|elastane|spandex|polipropileno|polypropylene)\b",
    re.IGNORECASE,
)
SYNTHETIC_FIBER_WORD_RE = re.compile(
    r"\b(?:poli[eé]ster|polyester|poliamida|polyamide|nylon|acr[ií]lico|acrylic)\b",
    re.IGNORECASE,
)
NATURAL_FIBER_WORD_RE = re.compile(
    r"\b(?:algod[ãa]o|cotton|coton|l[ãa]|wool|laine|merino|m[ée]rinos|caxemira|cashmere|cachemire|linho|linen|lin|seda|silk|soie|penugem|penas|down|duvet)\b",
    re.IGNORECASE,
)
BAD_RAW_LABEL_PATTERN = re.compile(
    r"\b(?:xxs|xs|s|m|xl|xxl|xxxl|2xl|3xl|small|medium|extra\s*large)\b",
    re.IGNORECASE,
)
CHECK_SHIRT_PATTERN = re.compile(
    r"\b(quadretti|cuadritos|vichy|gingham|carreaux|xadrez\s+mi[úu]do)\b",
    re.IGNORECASE,
)
STRIPED_SHIRT_PATTERN = re.compile(
    r"(?<![0-9a-zà-ÿ])(?:"
    r"a\s+righe|rigat[aeo]|rayures?|ray[ée]e?s?|"
    r"(?:a|de)\s+rayas|rayas|(?:[àa]s\s+)?riscas?|gestreift|pinstripes?|striped"
    r")(?![0-9a-zà-ÿ])",
    re.IGNORECASE,
)
CUSTOM_SLIM_FIT_PATTERN = re.compile(
    r"\bcustom\s+slim(?:\s+fit)?\b",
    re.IGNORECASE,
)
SHIRT_FITTED_CUT_PATTERN = re.compile(
    r"\bfitted\b",
    re.IGNORECASE,
)
SHIRT_TAILORED_FITTED_DESC_PATTERN = re.compile(
    r"\btailored\s+fitted\b",
    re.IGNORECASE,
)
TOMMY_KREUZLINGEN_PATTERN = re.compile(
    r"\b(?:kreuzlingen|sonnenwiesenstr)\b",
    re.IGNORECASE,
)
UNCONFIRMED_MATERIALS = (
    "", "não legível", "não visível", "nao legivel", "nao visivel",
    "desconhecido", "n/a", "null", "none", "-",
)
MASSIMO_WOMENS_LABEL_PATTERN = re.compile(
    r"\bmex\s*(?:g|30)\b",
    re.IGNORECASE,
)
UNIQLO_WOMENS_CARE_CODE_PATTERN = re.compile(
    r"(?:^|\s)(?:2\d{2}-\d{5,6}|0\d-2\d-[A-Z0-9]{2,})(?:\b|\()",
    re.IGNORECASE,
)
MISSING_CARE_LABEL_RE = re.compile(
    r"(?:"
    r"falta\s+(?:a\s+)?(?:foto\s+(?:leg[íi]vel\s+)?d[ae]\s+)?etiqueta(?:\s+interior)?(?:\s+de\s+(?:composi[çc][ãa]o|cuidados))?"
    r"|sem\s+(?:foto\s+(?:leg[íi]vel\s+)?d[ae]\s+)?etiqueta(?:\s+interior)?(?:\s+de\s+(?:composi[çc][ãa]o|cuidados))?"
    r"|aus[êe]ncia\s+d[ae]\s+etiqueta(?:\s+interior)?(?:\s+de\s+(?:composi[çc][ãa]o|cuidados))?"
    r"|(?:pede|pedir|solicita|solicitar)(?:\s+ao\s+vendedor)?\s+(?:a\s+)?foto\s+d[ae]\s+etiqueta(?:\s+interior)?(?:\s+de\s+(?:composi[çc][ãa]o|cuidados))?"
    r"|etiqueta(?:\s+interior)?\s+de\s+(?:composi[çc][ãa]o|cuidados)\s+(?:ausente|ileg[íi]vel|n[ãa]o\s+vis[íi]vel|em\s+falta)"
    r")",
    re.IGNORECASE,
)
COMPOSITION_PCT_RE = re.compile(r"\d{1,3}\s*%")
MISSING_BACK_RE = re.compile(
    r"(?:"
    r"falta(?:m)?(?:\s+apenas)?\s+(?:a\s+)?(?:foto(?:grafia)?\s+(?:completa\s+)?)?d(?:as|o)\s+(?:costas|traseira|verso)"
    r"|sem\s+(?:a\s+)?(?:foto(?:grafia)?\s+(?:completa\s+)?)?d(?:as|o)\s+(?:costas|traseira|verso)"
    r"|aus[êe]ncia\s+d[ae]\s+(?:foto(?:grafia)?\s+)?d(?:as|o)\s+(?:costas|traseira|verso)"
    r"|(?:foto(?:grafia)?\s+)?d(?:as|o)\s+(?:costas|traseira|verso)\s+(?:ausente|em\s+falta|n[ãa]o\s+vis[íi]vel|incompleta)"
    r"|(?:pede|pedir|solicita|solicitar)(?:\s+ao\s+vendedor)?\s+(?:a\s+)?foto(?:grafia)?\s+d(?:as|o)\s+(?:costas|traseira|verso)"
    r")",
    re.IGNORECASE,
)
MISSING_FRONT_OR_BAD_LAYOUT_RE = re.compile(
    r"(?:"
    r"falta(?:m)?(?:\s+apenas)?\s+(?:a\s+)?(?:foto(?:grafia)?\s+(?:completa\s+)?)?d[ae]\s+frente"
    r"|sem\s+(?:a\s+)?(?:foto(?:grafia)?\s+(?:completa\s+)?)?d[ae]\s+frente"
    r"|(?:cal[çc]as|pernas|mangas)\s+dobrad[ao]s"
    r"|pe[çc]a\s+(?:muito\s+)?(?:amarrotada|enrolada|torcida|enrodilhada)"
    r"|(?:mangas|punhos|bainha)\s+(?:cortad[ao]s|fora\s+d[eo]\s+enquadramento)"
    r")",
    re.IGNORECASE,
)
UNIQLO_LETTER_WAIST_PATTERN = re.compile(
    r"(?:waist\s*33\s*[-–]\s*36|84\s*[-–]\s*92\s*cm)",
    re.IGNORECASE,
)
SLIM_FIT_PATTERN = re.compile(
    r"\bslim(?:\s*[-\s]?fit)?\b",
    re.IGNORECASE,
)
MIN_PANTS_THIGH_FLAT_CM = 31.0
BLAZER_PATTERN = re.compile(
    r"\b(?:blazer|americana|sport\s*coat)\b",
    re.IGNORECASE,
)


def _to_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(round(float(str(value).strip())))
    except (ValueError, TypeError):
        return None


def _contains_term(text: str, term: str) -> bool:
    t = term.strip().lower()
    if not t:
        return False
    pattern = r"(?<![0-9A-Za-zÀ-ÿ])" + re.escape(t) + r"(?![0-9A-Za-zÀ-ÿ])"
    return re.search(pattern, text) is not None


def _is_shirt_title(title: str) -> bool:
    title_l = (title or "").lower()
    # Evita falsos positivos em "t-shirt", "tee-shirt", "sweatshirt", "overshirt" e "polo shirt"
    cleaned = re.sub(r"\b(?:t[\s-]?shirt|tee[\s-]?shirt|sweatshirt|overshirt|polo[\s-]?shirt)s?\b", " ", title_l)
    return any(_contains_term(cleaned, w) for w in SHIRT_WORDS)


def size_matches_watch(
    item_size: str,
    allowed_sizes: list[str],
    strict: bool = False,
    is_bottom: bool = False,
    is_shirt: bool = False,
) -> bool:
    if not allowed_sizes:
        return True
    if not item_size or not item_size.strip():
        return not strict
    norm = item_size.strip().lower()
    for pat in WOMENS_SIZE_PATTERNS:
        if re.search(pat, norm):
            return False

    # Rejeita entrepernas explicitamente curtos para 1,86 m (ex.: L28, L30, 34/30, W34/L30)
    m_inseam = re.search(r"\bl\s*(2[6-9]|30)\b|\b(?:w\s*)?(3[0-8])\s*[/x]\s*(2[6-9]|30)\b", norm)
    if m_inseam:
        return False

    allowed_lower = {s.strip().lower() for s in allowed_sizes}
    if not is_bottom:
        # 34/35/36/44/46 são tamanhos de calças; em camisas/tops 44/46 equivalem a XXL (colarinho)
        allowed_lower -= _BOTTOM_ONLY_NUMERIC_SIZES
        if is_shirt:
            allowed_lower |= _VALID_SHIRT_COLLARS

    if norm in allowed_lower:
        return True

    # Em camisas, valida colarinho em polegadas (16½ / 16.5 com manga 34/35; rejeitar 32/33) e EU 41–42
    if is_shirt and not is_bottom:
        if check_shirt_inch_collar_sleeve_violation(item_size):
            return False
        m_inch_ok = re.search(r"(?<![0-9])16(?:\s*½|\s+1/2|[.,]5)(?!\s*cm)(?![0-9])", norm)
        if m_inch_ok:
            return True
        collar_nums = re.findall(r"\b(3[6-9]|4[0-9]|5[0-4])\b", norm)
        if collar_nums and any(n not in _VALID_SHIRT_COLLARS for n in collar_nums):
            return False

    # Suporta formatos de calças W34, W35, W36, W34/L32, W36 L34, 34/32, etc.
    m_waist = re.search(r"\bw\s*(\d{2})\b", norm)
    if m_waist:
        w_num = m_waist.group(1)
        if is_bottom and (w_num in allowed_lower or f"w{w_num}" in allowed_lower):
            return True
        return False

    tokens = re.findall(r"[a-z0-9]+", norm)
    if any(t in ("xs", "s", "m", "xl", "xxl", "xxxl", "2xl", "3xl", "t2", "t3", "t4", "t6", "t7", "t8") and t not in allowed_lower for t in tokens):
        return False
    return any(t in allowed_lower for t in tokens)


_POLO_BRAND_PHRASES_RE = re.compile(
    r"\b(?:polo\s+(?:by\s+)?ralph\s+lauren|u\.?\s*s\.?\s*polo(?:\s+assn\.?)?|polo\s+jeans(?:\s+co\.?)?)\b",
    re.IGNORECASE,
)
_POLO_NECK_RE = re.compile(r"\bpolo[\s-]+neck\b", re.IGNORECASE)
_EXPLICIT_POLO_PHRASES = (
    "polo shirt",
    "polo-shirt",
    "poloshirt",
    "polo manga curta",
    "polo manga comprida",
    "polo manches courtes",
    "polo manches longues",
    "polo piqué",
    "polo pique",
    "camisa polo",
    "camiseta polo",
    "chemise polo",
)


_LEADING_POLO_RL_RE = re.compile(
    r"^\s*polo\s+(?:by\s+)?ralph\s+lauren\b",
    re.IGNORECASE,
)


def _is_polo_listing(title: str, description: str = "") -> bool:
    """
    Deteta anúncios de polos sem gerar falsos positivos na marca 'Polo Ralph Lauren'
    (ex.: 'Camisa Polo Ralph Lauren' ou 'Pull Polo Ralph Lauren' continuam a passar).
    Anúncios cujo título começa por 'Polo Ralph Lauren ...' sem indicar qualquer outro
    tipo de peça (camisa, pull, sweat, casaco, calças, etc.) no título nem na descrição
    são tratados como polos para evitar desperdício de auditorias IA.
    """
    title_raw = (title or "").lower()
    desc_raw = (description or "").lower()
    title_clean = _POLO_BRAND_PHRASES_RE.sub(" ", title_raw)
    title_clean = _POLO_NECK_RE.sub(" ", title_clean)
    desc_clean = _POLO_BRAND_PHRASES_RE.sub(" ", desc_raw)
    desc_clean = _POLO_NECK_RE.sub(" ", desc_clean)

    if any(p in title_clean for p in _EXPLICIT_POLO_PHRASES):
        return True

    if re.search(r"(?<![0-9a-zà-ÿ])poll?os?(?![0-9a-zà-ÿ])", title_clean):
        return True

    has_non_polo_type = any(_contains_term(title_clean, w) for w in NON_POLO_WORDS) or (
        bool(desc_clean) and any(_contains_term(desc_clean, w) for w in NON_POLO_WORDS)
    )

    if desc_clean and any(p in desc_clean for p in _EXPLICIT_POLO_PHRASES):
        if not has_non_polo_type:
            return True

    if _LEADING_POLO_RL_RE.search(title_raw) and not has_non_polo_type:
        return True

    return False


_MEAS_NUM_UNIT_RE = r"(\d+(?:[.,]\d+)?)\s*(cm|in(?:ch(?:es)?)?|\x22)?"
_MEAS_WIDTH_WORD_RE = re.compile(
    r"(?<![0-9a-zà-ÿ])(?:largura|width|ancho|anchura|largeur|larghezza|breite|breedte|peito|chest|axila(?:\s*a\s*axila)?)\s*[:=]?\s*"
    + _MEAS_NUM_UNIT_RE,
    re.IGNORECASE,
)
_MEAS_LENGTH_WORD_RE = re.compile(
    r"(?<![0-9a-zà-ÿ])(?:comprimento|length|largo|longitud|longueur|lunghezza|l[äa]nge|laenge|lengte)\s*[:=]?\s*"
    + _MEAS_NUM_UNIT_RE,
    re.IGNORECASE,
)
_MEAS_PAIR_PT_LC_RE = re.compile(
    r"(?<![0-9a-zà-ÿ])l\s*[:=]?\s*" + _MEAS_NUM_UNIT_RE
    + r"\s*[/|·•,;\-]\s*c\s*[:=]?\s*" + _MEAS_NUM_UNIT_RE,
    re.IGNORECASE,
)
_MEAS_PAIR_PT_CL_RE = re.compile(
    r"(?<![0-9a-zà-ÿ])c\s*[:=]?\s*" + _MEAS_NUM_UNIT_RE
    + r"\s*[/|·•,;\-]\s*l\s*[:=]?\s*" + _MEAS_NUM_UNIT_RE,
    re.IGNORECASE,
)
_MEAS_PAIR_WAB_L_RE = re.compile(
    r"(?<![0-9a-zà-ÿ])[wab]\s*[:=]?\s*" + _MEAS_NUM_UNIT_RE
    + r"\s*[/|·•,;\-]\s*l\s*[:=]?\s*" + _MEAS_NUM_UNIT_RE,
    re.IGNORECASE,
)
_MEAS_PAIR_L_WAB_RE = re.compile(
    r"(?<![0-9a-zà-ÿ])l\s*[:=]?\s*" + _MEAS_NUM_UNIT_RE
    + r"\s*[/|·•,;\-]\s*[wab]\s*[:=]?\s*" + _MEAS_NUM_UNIT_RE,
    re.IGNORECASE,
)
_MEAS_PAIR_FR_lL_RE = re.compile(
    r"(?<![0-9A-Za-zÀ-ÿ])l\s*[:=]?\s*" + _MEAS_NUM_UNIT_RE
    + r"\s*[/|·•,;\-]\s*L\s*[:=]?\s*" + _MEAS_NUM_UNIT_RE,
)
_MEAS_PAIR_FR_Ll_RE = re.compile(
    r"(?<![0-9A-Za-zÀ-ÿ])L\s*[:=]?\s*" + _MEAS_NUM_UNIT_RE
    + r"\s*[/|·•,;\-]\s*l\s*[:=]?\s*" + _MEAS_NUM_UNIT_RE,
)
_MEAS_SINGLE_WAB_RE = re.compile(
    r"(?<![0-9a-zà-ÿ])[wab]\s*[:=]?\s*(\d+(?:[.,]\d+)?)\s*(cm|in(?:ch(?:es)?)?|\x22)",
    re.IGNORECASE,
)
_MEAS_SINGLE_C_RE = re.compile(
    r"(?<![0-9a-zà-ÿ])c\s*[:=]?\s*(\d+(?:[.,]\d+)?)\s*(cm|in(?:ch(?:es)?)?|\x22)",
    re.IGNORECASE,
)


def _meas_num_to_cm(num_str: str | None, unit_str: str | None = None) -> float | None:
    if not num_str:
        return None
    try:
        val = float(str(num_str).strip().replace(",", "."))
    except (ValueError, TypeError):
        return None
    if val <= 0:
        return None
    unit_l = (unit_str or "").strip().lower()
    if unit_l in ("in", "inch", "inches", '"'):
        val = val * 2.54
    val = round(val, 1)
    if val < 15.0 or val > 180.0:
        return None
    return val


def parse_vinted_measurements_text(raw_text: str) -> tuple[float | None, float | None]:
    """
    Interpreta o campo nativo 'Medidas' da Vinted em múltiplos idiomas:
    - PT: 'L 50 cm / C 70 cm' (Largura / Comprimento)
    - EN: 'W 50 cm / L 70 cm'
    - ES: 'A 50 cm / L 70 cm'
    - DE/NL: 'B 50 cm / L 70 cm'
    - FR: 'l 50 cm / L 70 cm' ou palavras completas ('Largeur ... / Longueur ...')
    Devolve (width_cm, length_cm). Um 'L 50 cm' isolado sem contexto mantém-se (None, None)
    para evitar ambiguidade entre Largura (PT) e Length (EN/ES).
    """
    clean = html.unescape(str(raw_text or "")).strip()
    if not clean:
        return None, None

    width_cm: float | None = None
    length_cm: float | None = None

    # 1. Palavras explícitas (qualquer idioma)
    m_ww = _MEAS_WIDTH_WORD_RE.search(clean)
    if m_ww:
        width_cm = _meas_num_to_cm(m_ww.group(1), m_ww.group(2))
    m_lw = _MEAS_LENGTH_WORD_RE.search(clean)
    if m_lw:
        length_cm = _meas_num_to_cm(m_lw.group(1), m_lw.group(2))
    if width_cm is not None or length_cm is not None:
        return width_cm, length_cm

    # 2. Pares abreviados não ambíguos
    for pat, w_first in (
        (_MEAS_PAIR_PT_LC_RE, True),
        (_MEAS_PAIR_PT_CL_RE, False),
        (_MEAS_PAIR_WAB_L_RE, True),
        (_MEAS_PAIR_L_WAB_RE, False),
        (_MEAS_PAIR_FR_lL_RE, True),
        (_MEAS_PAIR_FR_Ll_RE, False),
    ):
        m = pat.search(clean)
        if m:
            first_cm = _meas_num_to_cm(m.group(1), m.group(2))
            second_cm = _meas_num_to_cm(m.group(3), m.group(4))
            return (first_cm, second_cm) if w_first else (second_cm, first_cm)

    # 3. Eixo único não ambíguo (W/A/B = largura; C = comprimento)
    m_sw = _MEAS_SINGLE_WAB_RE.search(clean)
    if m_sw:
        width_cm = _meas_num_to_cm(m_sw.group(1), m_sw.group(2))
    m_sc = _MEAS_SINGLE_C_RE.search(clean)
    if m_sc:
        length_cm = _meas_num_to_cm(m_sc.group(1), m_sc.group(2))
    return width_cm, length_cm


def format_vinted_measurements_label(
    raw_text: str = "",
    width_cm: float | None = None,
    length_cm: float | None = None,
) -> str:
    clean = re.sub(r"\s+", " ", html.unescape(str(raw_text or ""))).strip()
    if clean:
        return clean[:80]
    parts: list[str] = []
    if width_cm is not None:
        parts.append(f"L {width_cm:g} cm")
    if length_cm is not None:
        parts.append(f"C {length_cm:g} cm")
    return " / ".join(parts)


def extract_measurements_from_raw_item(raw: dict[str, Any]) -> tuple[str, float | None, float | None]:
    """Extrai o campo nativo de medidas da Vinted de um dicionário JSON/API/Apify."""
    if not isinstance(raw, dict):
        return "", None, None

    width_cm: float | None = None
    length_cm: float | None = None
    raw_label = ""

    for wk in ("measurement_width", "measurementWidth", "measurement_width_cm"):
        if raw.get(wk) is not None:
            cand = _meas_num_to_cm(str(raw.get(wk)))
            if cand is not None:
                width_cm = cand
                break
    for lk in ("measurement_length", "measurementLength", "measurement_length_cm"):
        if raw.get(lk) is not None:
            cand = _meas_num_to_cm(str(raw.get(lk)))
            if cand is not None:
                length_cm = cand
                break

    meas_val = raw.get("measurements")
    if isinstance(meas_val, str) and meas_val.strip():
        raw_label = meas_val.strip()
        pw, pl = parse_vinted_measurements_text(raw_label)
        if width_cm is None:
            width_cm = pw
        if length_cm is None:
            length_cm = pl
    elif isinstance(meas_val, dict):
        for wk in ("width", "measurement_width", "measurementWidth", "chest", "largura"):
            if width_cm is None and meas_val.get(wk) is not None:
                width_cm = _meas_num_to_cm(str(meas_val.get(wk)))
        for lk in ("length", "measurement_length", "measurementLength", "comprimento"):
            if length_cm is None and meas_val.get(lk) is not None:
                length_cm = _meas_num_to_cm(str(meas_val.get(lk)))
        for tk in ("value", "formatted", "text", "label"):
            if isinstance(meas_val.get(tk), str) and meas_val.get(tk).strip():
                raw_label = raw_label or meas_val[tk].strip()
                pw, pl = parse_vinted_measurements_text(meas_val[tk])
                if width_cm is None:
                    width_cm = pw
                if length_cm is None:
                    length_cm = pl
    elif isinstance(meas_val, list):
        for entry in meas_val:
            if not isinstance(entry, dict):
                continue
            code_l = str(entry.get("code") or entry.get("key") or entry.get("title") or "").lower()
            val_s = str(entry.get("value") or entry.get("text") or "").strip()
            if not val_s:
                continue
            if any(k in code_l for k in ("width", "largura", "ancho", "largeur", "breite")):
                if width_cm is None:
                    width_cm = _meas_num_to_cm(re.sub(r"[^0-9.,]", "", val_s))
            elif any(k in code_l for k in ("length", "comprimento", "largo", "longueur", "länge", "lengte")):
                if length_cm is None:
                    length_cm = _meas_num_to_cm(re.sub(r"[^0-9.,]", "", val_s))
            else:
                pw, pl = parse_vinted_measurements_text(val_s)
                if pw is not None or pl is not None:
                    raw_label = raw_label or val_s
                    if width_cm is None:
                        width_cm = pw
                    if length_cm is None:
                        length_cm = pl

    for list_key in ("item_attributes", "attributes", "details"):
        attrs = raw.get(list_key)
        if not isinstance(attrs, list):
            continue
        for entry in attrs:
            if not isinstance(entry, dict):
                continue
            code_l = str(entry.get("code") or entry.get("key") or "").lower()
            title_l = str(entry.get("title") or entry.get("label") or "").lower()
            val_raw = entry.get("value")
            val_s = str(val_raw or "").strip() if not isinstance(val_raw, (dict, list)) else ""
            if code_l == "measurements" or title_l in (
                "medidas", "measurements", "mesures", "misure", "afmetingen", "maße", "masse",
            ):
                if val_s:
                    raw_label = raw_label or val_s
                    pw, pl = parse_vinted_measurements_text(val_s)
                    if width_cm is None:
                        width_cm = pw
                    if length_cm is None:
                        length_cm = pl
            elif code_l in ("measurement_width", "width") and val_s and width_cm is None:
                width_cm = _meas_num_to_cm(re.sub(r"[^0-9.,]", "", val_s))
            elif code_l in ("measurement_length", "length") and val_s and length_cm is None:
                length_cm = _meas_num_to_cm(re.sub(r"[^0-9.,]", "", val_s))

    label = format_vinted_measurements_label(raw_label, width_cm, length_cm)
    return label, width_cm, length_cm


def check_native_measurements_violation(
    title: str = "",
    size: str = "",
    measurements: str = "",
    width_cm: float | None = None,
    length_cm: float | None = None,
) -> str | None:
    """
    Valida a 0 € o campo nativo 'Medidas' da Vinted contra os limites rígidos por categoria:
    - top: largura 53–58 cm, comprimento 69–80 cm
    - outerwear: largura 56–63 cm, comprimento >= 68 cm
    - pants: apenas bloqueia valores claramente impossíveis (cintura plana < 38 cm ou comprimento < 72 cm),
      evitando falsos bloqueios entre entrepernas (~81 cm) e outseam (>= 104 cm).
    """
    w = width_cm
    l = length_cm
    if (w is None or l is None) and measurements:
        pw, pl = parse_vinted_measurements_text(measurements)
        if w is None:
            w = pw
        if l is None:
            l = pl
    if w is None and l is None:
        return None

    cat = _infer_item_type({"title": title, "size": size, "url": ""})
    if cat == "top":
        if w is not None and 25.0 <= w <= 85.0 and (w < 53.0 or w > 58.0):
            return f"medida nativa de largura/peito fora do intervalo ({w:g} cm; alvo 53–58 cm)"
        if l is not None and 45.0 <= l <= 110.0 and (l < 69.0 or l > 80.0):
            return f"medida nativa de comprimento fora do intervalo ({l:g} cm; alvo 69–80 cm)"
    elif cat == "outerwear":
        if w is not None and 25.0 <= w <= 85.0 and (w < 56.0 or w > 63.0):
            return f"medida nativa de peito de casaco fora do intervalo ({w:g} cm; alvo 56–63 cm)"
        if l is not None and 45.0 <= l <= 110.0 and l < 68.0:
            return f"medida nativa de casaco curto ({l:g} cm; mínimo 68 cm)"
    elif cat == "pants":
        if w is not None and 25.0 <= w < 38.0:
            return f"medida nativa de cintura plana demasiado estreita ({w:g} cm)"
        if l is not None and 45.0 <= l < 72.0:
            return f"medida nativa de calças demasiado curta ({l:g} cm)"
    return None


_ISO_COUNTRY_ALIASES: dict[str, str] = {
    "pt": "PT",
    "es": "ES",
    "fr": "FR",
    "it": "IT",
    "be": "BE",
    "nl": "NL",
    "lu": "LU",
    "ie": "IE",
    "de": "DE",
    "at": "AT",
    "gb": "GB",
    "uk": "GB",
    "pl": "PL",
    "cz": "CZ",
    "sk": "SK",
    "lt": "LT",
    "ro": "RO",
    "hu": "HU",
    "hr": "HR",
    "dk": "DK",
    "se": "SE",
    "fi": "FI",
    "gr": "GR",
    "us": "US",
    "ch": "CH",
    "no": "NO",
    "bg": "BG",
    "si": "SI",
    "ee": "EE",
    "lv": "LV",
    "cy": "CY",
    "mt": "MT",
}

_COUNTRY_NAME_TO_ISO: dict[str, str] = {
    # Rota ligada a Portugal
    "portugal": "PT",
    "espanha": "ES",
    "espana": "ES",
    "spain": "ES",
    "espagne": "ES",
    "spagna": "ES",
    "spanje": "ES",
    "spanien": "ES",
    "franca": "FR",
    "france": "FR",
    "francia": "FR",
    "frankrijk": "FR",
    "frankreich": "FR",
    "italia": "IT",
    "italy": "IT",
    "italie": "IT",
    "italien": "IT",
    "belgica": "BE",
    "belgium": "BE",
    "belgique": "BE",
    "belgio": "BE",
    "belgie": "BE",
    "belgien": "BE",
    "paises baixos": "NL",
    "paises bajos": "NL",
    "pays bas": "NL",
    "paesi bassi": "NL",
    "netherlands": "NL",
    "the netherlands": "NL",
    "holanda": "NL",
    "holland": "NL",
    "nederland": "NL",
    "niederlande": "NL",
    "luxemburgo": "LU",
    "luxembourg": "LU",
    "lussemburgo": "LU",
    "luxemburg": "LU",
    # Países europeus / internacionais fora da rota de Portugal
    "irlanda": "IE",
    "ireland": "IE",
    "irlande": "IE",
    "irland": "IE",
    "ierland": "IE",
    "republic of ireland": "IE",
    "republica da irlanda": "IE",
    "alemanha": "DE",
    "alemania": "DE",
    "germany": "DE",
    "allemagne": "DE",
    "germania": "DE",
    "duitsland": "DE",
    "deutschland": "DE",
    "austria": "AT",
    "autriche": "AT",
    "oostenrijk": "AT",
    "osterreich": "AT",
    "oesterreich": "AT",
    "reino unido": "GB",
    "united kingdom": "GB",
    "royaume uni": "GB",
    "regno unito": "GB",
    "verenigd koninkrijk": "GB",
    "vereinigtes konigreich": "GB",
    "great britain": "GB",
    "gra bretanha": "GB",
    "england": "GB",
    "inglaterra": "GB",
    "scotland": "GB",
    "escocia": "GB",
    "wales": "GB",
    "northern ireland": "GB",
    "irlanda do norte": "GB",
    "polonia": "PL",
    "poland": "PL",
    "pologne": "PL",
    "polen": "PL",
    "polska": "PL",
    "republica checa": "CZ",
    "chequia": "CZ",
    "czechia": "CZ",
    "czech republic": "CZ",
    "republique tcheque": "CZ",
    "tschechien": "CZ",
    "tsjechie": "CZ",
    "eslovaquia": "SK",
    "slovakia": "SK",
    "slovaquie": "SK",
    "slowakei": "SK",
    "slowakije": "SK",
    "lituania": "LT",
    "lithuania": "LT",
    "lituanie": "LT",
    "litauen": "LT",
    "litouwen": "LT",
    "romenia": "RO",
    "rumania": "RO",
    "romania": "RO",
    "roumanie": "RO",
    "rumanien": "RO",
    "roemenie": "RO",
    "hungria": "HU",
    "hungary": "HU",
    "hongrie": "HU",
    "ungheria": "HU",
    "ungarn": "HU",
    "hongarije": "HU",
    "croacia": "HR",
    "croatia": "HR",
    "croatie": "HR",
    "croazia": "HR",
    "kroatien": "HR",
    "kroatie": "HR",
    "dinamarca": "DK",
    "denmark": "DK",
    "danemark": "DK",
    "danimarca": "DK",
    "denemarken": "DK",
    "danmark": "DK",
    "suecia": "SE",
    "sweden": "SE",
    "suede": "SE",
    "svezia": "SE",
    "schweden": "SE",
    "zweden": "SE",
    "sverige": "SE",
    "finlandia": "FI",
    "finland": "FI",
    "finlande": "FI",
    "finnland": "FI",
    "suomi": "FI",
    "grecia": "GR",
    "greece": "GR",
    "grece": "GR",
    "griechenland": "GR",
    "griekenland": "GR",
    "estados unidos": "US",
    "united states": "US",
    "etats unis": "US",
    "stati uniti": "US",
    "usa": "US",
    "suica": "CH",
    "suiza": "CH",
    "switzerland": "CH",
    "suisse": "CH",
    "svizzera": "CH",
    "schweiz": "CH",
    "zwitserland": "CH",
    "noruega": "NO",
    "norway": "NO",
    "norvege": "NO",
    "norwegen": "NO",
    "noorwegen": "NO",
    "bulgaria": "BG",
    "bulgarie": "BG",
    "bulgarien": "BG",
    "bulgarije": "BG",
    "eslovenia": "SI",
    "slovenia": "SI",
    "slovenie": "SI",
    "slowenien": "SI",
    "estonia": "EE",
    "estonie": "EE",
    "estland": "EE",
    "letonia": "LV",
    "latvia": "LV",
    "lettonie": "LV",
    "lettland": "LV",
    "letland": "LV",
    "chipre": "CY",
    "cyprus": "CY",
    "chypre": "CY",
    "zypern": "CY",
    "malta": "MT",
    "malte": "MT",
}


def _strip_accents_spaces(text: str) -> str:
    nfd = unicodedata.normalize("NFKD", html.unescape(str(text or "")))
    plain = "".join(ch for ch in nfd if not unicodedata.combining(ch)).lower()
    return re.sub(r"[^a-z]+", " ", plain).strip()


def normalize_seller_country_code(raw: str, *, allow_bare_iso: bool = True) -> str | None:
    """
    Normaliza um código ISO ou texto de localização de vendedor (ex.: 'IE', 'Irlanda',
    'Irlanda, Mullingar, WH', 'Países Baixos, Amsterdam-West') para código ISO-2 ('IE', 'NL', etc.).
    Devolve None quando não reconhece um país com segurança (fallback seguro).
    """
    s = html.unescape(str(raw or "")).strip()
    if not s:
        return None
    full_norm = _strip_accents_spaces(s)
    if not full_norm:
        return None
    if allow_bare_iso and full_norm in _ISO_COUNTRY_ALIASES:
        return _ISO_COUNTRY_ALIASES[full_norm]
    if full_norm in _COUNTRY_NAME_TO_ISO:
        return _COUNTRY_NAME_TO_ISO[full_norm]

    # Segmentos separados por vírgula / barra / ponto médio (ex.: 'Irlanda, Mullingar, WH')
    parts = [p.strip() for p in re.split(r"[,|·•/]+", s) if p.strip()]
    if len(parts) > 1:
        for part in parts:
            pn = _strip_accents_spaces(part)
            if pn in _COUNTRY_NAME_TO_ISO:
                return _COUNTRY_NAME_TO_ISO[pn]
    return None


def extract_seller_country_from_raw_item(raw: dict[str, Any]) -> tuple[str, str]:
    """
    Extrai `(country_code, country_label)` a partir de um dicionário de anúncio ou vendedor
    (API Vinted, __NEXT_DATA__, RSC ou Apify). Devolve `("", "")` se ausente.
    """
    if not isinstance(raw, dict):
        return "", ""

    sources: list[dict[str, Any]] = []
    for nested_key in ("user", "seller", "owner"):
        sub = raw.get(nested_key)
        if isinstance(sub, dict):
            sources.append(sub)
    sources.append(raw)

    iso_code = ""
    label = ""
    for src in sources:
        if not iso_code:
            for k in (
                "country_iso_code",
                "country_code",
                "countryIsoCode",
                "countryCode",
                "seller_country_code",
                "user_country_code",
            ):
                val = src.get(k)
                if isinstance(val, str) and val.strip():
                    cc = normalize_seller_country_code(val, allow_bare_iso=True)
                    if cc:
                        iso_code = cc
                        break
        if not label:
            for k in (
                "country_title_local",
                "country_title",
                "countryTitleLocal",
                "countryTitle",
                "country_name",
                "countryName",
                "seller_country",
                "country",
                "location",
            ):
                val = src.get(k)
                if isinstance(val, dict):
                    val = val.get("title_local") or val.get("title") or val.get("name") or val.get("iso_code") or ""
                if isinstance(val, str) and val.strip():
                    cc = normalize_seller_country_code(val, allow_bare_iso=(k in ("country", "seller_country")))
                    if cc:
                        label = val.strip()[:60]
                        if not iso_code:
                            iso_code = cc
                        break
        if iso_code and label:
            break

    if iso_code and not label:
        label = iso_code
    return iso_code, label


def check_seller_country_violation(
    seller_country: str = "",
    seller_country_code: str = "",
    allowed_countries: frozenset[str] | set[str] | None = None,
) -> str | None:
    """
    Bloqueia a 0 € vendedores de países sem rota de envio ligada a Portugal.
    Fallback seguro: se o país for desconhecido/ausente, devolve None (não bloqueia).
    """
    allowed = ALLOWED_SELLER_COUNTRIES if allowed_countries is None else frozenset(c.upper() for c in allowed_countries)
    if not allowed:
        return None

    cc = normalize_seller_country_code(seller_country_code, allow_bare_iso=True)
    if not cc:
        cc = normalize_seller_country_code(seller_country, allow_bare_iso=True)
    if not cc:
        return None
    if cc in allowed:
        return None

    lbl = (seller_country or "").strip()
    if lbl and lbl.upper() != cc:
        country_disp = f"{cc} — {lbl}"
    else:
        country_disp = cc
    allowed_disp = ", ".join(sorted(allowed))
    return f"país do vendedor fora da rota PT ({country_disp}; aceites: {allowed_disp})"


def should_skip_before_ai(
    title: str,
    brand: str = "",
    photo_count: int | None = None,
    description: str = "",
    size: str = "",
    door_price: float | None = None,
    listed_price: float | None = None,
    measurements: str = "",
    measurement_width_cm: float | None = None,
    measurement_length_cm: float | None = None,
    seller_country: str = "",
    seller_country_code: str = "",
) -> str | None:
    """Pré-filtro determinístico antes de chamar a API do Gemini. Devolve motivo ou None."""
    title_l = (title or "").lower()
    brand_l = (brand or "").lower()
    desc_l = (description or "").lower()
    size_l = (size or "").lower()
    brand_hay = f"{brand_l} {title_l}"
    size_hay = " ".join(p for p in (title_l, size_l, desc_l) if p)
    text_hay = " ".join(p for p in (title_l, desc_l) if p)
    is_shirt = _is_shirt_title(title_l)
    is_polo = _is_polo_listing(title_l, desc_l)

    resolved_door = door_price
    if resolved_door is None and listed_price is not None and listed_price > 0:
        resolved_door = calculate_landed_cost(float(listed_price))

    country_err = check_seller_country_violation(
        seller_country=seller_country,
        seller_country_code=seller_country_code,
    )
    if country_err:
        return country_err

    if photo_count is not None and photo_count <= 2:
        return f"cobertura fotográfica insuficiente ({photo_count} fotos)"

    # Tetos rígidos de preço à porta (antes de gastar API)
    if resolved_door is not None:
        if is_polo and resolved_door > MAX_DOOR_PRICE_POLO:
            return f"polo acima do teto à porta ({resolved_door:.2f} € > {MAX_DOOR_PRICE_POLO:.2f} €)"
        if (
            "uniqlo" in brand_hay
            and not UNIQLO_PREMIUM_HINT_PATTERN.search(text_hay)
            and resolved_door > MAX_DOOR_PRICE_UNIQLO_BASIC
        ):
            return (
                f"Uniqlo básica acima do teto à porta "
                f"({resolved_door:.2f} € > {MAX_DOOR_PRICE_UNIQLO_BASIC:.2f} €)"
            )
        if resolved_door > MAX_DOOR_PRICE_GENERAL:
            return (
                f"preço à porta acima do teto geral "
                f"({resolved_door:.2f} € > {MAX_DOOR_PRICE_GENERAL:.2f} €)"
            )

    if AMBIGUOUS_SIZE_PATTERN.search(size_hay):
        return "tamanho ambíguo (S/M, M/L, L/XL ou XL/XXL)"
    m_vneck = VNECK_MULTI_LANG_PATTERN.search(text_hay)
    if m_vneck:
        return f"gola em V excluída ({m_vneck.group(0).strip()})"
    m_non_garment = UNDERWEAR_SOCKS_SWIM_PATTERN.search(title_l)
    if m_non_garment:
        return f"roupa interior/meias/banho excluída ({m_non_garment.group(0).strip()})"
    m_hat = HEADWEAR_TITLE_PATTERN.search(title_l)
    if m_hat:
        return f"acessório/chapéu excluído ({m_hat.group(0).strip()})"
    m_lot = MULTI_ITEM_LOT_TITLE_PATTERN.search(title_l)
    if m_lot:
        return f"lote de várias peças excluído ({m_lot.group(0).strip()})"
    m_kids = KIDS_GARMENT_PATTERN.search(title_l) or KIDS_GARMENT_PATTERN.search(size_l)
    if m_kids:
        return f"vestuário infantil/júnior excluído ({m_kids.group(0).strip()})"
    m_sub = EXCLUDED_SUBBRAND_PATTERN.search(text_hay)
    if m_sub:
        return f"sub-linha excluída ({m_sub.group(0).strip()})"
    m_sport = SPORT_SYNTHETIC_PATTERN.search(text_hay)
    if m_sport:
        return f"roupa desportiva/sintética excluída ({m_sport.group(0).strip()})"
    if _is_bottom_item({"title": title, "size": size, "url": ""}):
        pants_size_err = check_pants_size_violation(title=title, size=size)
        if pants_size_err:
            return pants_size_err
    if any(k in title_l for k in VINTAGE_KEYWORDS):
        return "descritor vintage/revendedor no título"
    if "uniqlo" in brand_hay and UT_PATTERN.search(title_l):
        return "linha gráfica Uniqlo UT"
    if is_shirt and SHORT_SLEEVE_PATTERN.search(title_l):
        return "camisa de manga curta"
    if is_shirt and BAD_COLLAR_PATTERN.search(title_l):
        return "colarinho fora do intervalo L (aceite apenas 41–42)"
    if is_shirt:
        shirt_inch_err = check_shirt_inch_collar_sleeve_violation(size_hay)
        if shirt_inch_err:
            return shirt_inch_err
    if CUSTOM_SLIM_FIT_PATTERN.search(size_hay):
        return "corte Custom Slim Fit excluído (afunila na cintura)"
    if TOMMY_KREUZLINGEN_PATTERN.search(text_hay):
        return "coleção antiga Tommy Tailored (Kreuzlingen)"
    if is_shirt and (
        SHIRT_FITTED_CUT_PATTERN.search(title_l)
        or SHIRT_FITTED_CUT_PATTERN.search(size_l)
        or SHIRT_TAILORED_FITTED_DESC_PATTERN.search(desc_l)
    ):
        return "camisa de corte Fitted excluída (afunila na cintura)"
    if is_shirt and CHECK_SHIRT_PATTERN.search(title_l):
        return "camisa em xadrez miúdo/vichy"
    if is_shirt and STRIPED_SHIRT_PATTERN.search(title_l):
        return "camisa formal às riscas excluída"
    if ("lacoste" in brand_l or "lacoste" in title_l) and BAD_LACOSTE_SIZE_PATTERN.search(title_l):
        return "numeração Lacoste fora de T5"
    meas_err = check_native_measurements_violation(
        title=title,
        size=size,
        measurements=measurements,
        width_cm=measurement_width_cm,
        length_cm=measurement_length_cm,
    )
    if meas_err:
        return meas_err
    return None


def passes_deterministic_filters(
    watch: dict[str, Any], item: dict[str, Any], strict_metadata: bool = False
) -> tuple[bool, str]:
    price = float(item["price"])
    if price <= 0:
        return False, "preço inválido"

    min_listed = float(watch.get("min_listed_price") or 0)
    if min_listed > 0 and price < min_listed:
        return False, f"preço {price:.2f} € < piso {min_listed:.2f} €"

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
    brand_low = (item.get("brand") or "").lower()
    brand_hay = f"{brand_low} {title_low}".lower()
    haystack = " ".join(
        [
            title_low,
            item.get("description", "").lower(),
            brand_low,
            item.get("url", "").lower(),
        ]
    )

    for bad in GLOBAL_BLACKLIST_WORDS:
        if _contains_term(haystack, bad):
            return False, f"blacklist global ({bad})"
    if _is_polo_listing(title_low, item.get("description", "")):
        return False, "tipo de peça excluído (polo)"

    is_bottom = _is_bottom_item(item)
    is_shirt = (not is_bottom) and _is_shirt_title(title_low)

    # Pré-filtros determinísticos a $0 (poupam chamadas à API Gemini)
    skip_reason = should_skip_before_ai(
        title=title_low,
        brand=brand_low,
        photo_count=None,
        description=item.get("description") or "",
        size=item.get("size") or "",
        door_price=landed,
        measurements=item.get("measurements") or "",
        measurement_width_cm=item.get("measurement_width_cm"),
        measurement_length_cm=item.get("measurement_length_cm"),
        seller_country=item.get("seller_country") or "",
        seller_country_code=item.get("seller_country_code") or "",
    )
    if skip_reason:
        return False, skip_reason

    for pat in PRE_AI_NOISE_PATTERNS:
        if re.search(pat, haystack, re.IGNORECASE):
            return False, f"pré-filtro ruído ({pat})"
    for bad in watch.get("exclude_words") or []:
        if _contains_term(haystack, bad):
            return False, f"palavra excluída ({bad})"
    for bad_b in watch.get("exclude_brands") or []:
        if _contains_term(brand_low, bad_b):
            return False, f"marca excluída ({bad_b})"

    req_brands = [b.lower() for b in (watch.get("required_brands") or [])]
    if req_brands:
        if not any(rb in brand_hay for rb in req_brands):
            return False, f"marca fora do alvo ({item.get('brand') or 'vazia'})"

    must_any = [w.lower() for w in (watch.get("must_include_any") or [])]
    if must_any and not any(_contains_term(title_low, w) for w in must_any):
        return False, "tipo de peça fora do alvo no título"

    if not size_matches_watch(
        item.get("size", ""),
        watch.get("allowed_sizes") or [],
        strict=strict_metadata,
        is_bottom=is_bottom,
        is_shirt=is_shirt,
    ):
        return False, f"tamanho incompatível ({item.get('size') or 'desconhecido'})"

    if not condition_meets_min(item.get("condition", ""), watch.get("min_condition", "")):
        return False, f"estado abaixo do mínimo ({item.get('condition')})"

    return True, "ok"



def _extract_balanced_json_at(text: str, start_idx: int, open_ch: str, close_ch: str) -> str | None:
    depth, in_str, esc = 0, False, False
    for idx in range(start_idx, len(text)):
        ch = text[idx]
        if esc:
            esc = False
            continue
        if ch == "\\" and in_str:
            esc = True
            continue
        if ch == '"':
            in_str = not in_str
            continue
        if in_str:
            continue
        if ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
            if depth == 0:
                return text[start_idx : idx + 1]
    return None


def _find_item_detail_in_node(node: Any, vinted_id: str) -> dict[str, Any] | None:
    if isinstance(node, dict):
        nid = str(node.get("id") or node.get("item_id") or "")
        if vinted_id and nid == vinted_id and ("photos" in node or "description" in node):
            return node
        if not vinted_id and isinstance(node.get("photos"), list) and "description" in node:
            return node
        for val in node.values():
            if isinstance(val, (dict, list)):
                found = _find_item_detail_in_node(val, vinted_id)
                if found:
                    return found
    elif isinstance(node, list):
        for elem in node:
            if isinstance(elem, (dict, list)):
                found = _find_item_detail_in_node(elem, vinted_id)
                if found:
                    return found
    return None


def _extract_photos_from_photo_list(photo_list: list[Any]) -> list[str]:
    urls: list[str] = []
    for entry in photo_list:
        if isinstance(entry, str) and entry.strip():
            urls.append(entry.strip())
        elif isinstance(entry, dict):
            u = (
                entry.get("full_size_url")
                or (entry.get("high_resolution") or {}).get("url")
                or entry.get("url")
            )
            if u:
                urls.append(str(u).strip())
    return deduplicate_photo_urls(urls)


_NON_SIZE_FIT_VALUES = {
    "regular", "regular fit", "classic", "classic fit", "custom", "custom fit",
    "slim", "slim fit", "super slim", "extra slim", "body fit", "relaxed",
    "relaxed fit", "straight", "straight fit", "tailored", "oversize", "oversized",
    "cropped", "crop", "boxy", "standard",
}


def _is_valid_size_value(val: str) -> bool:
    v = re.sub(r"\s+", " ", (val or "").strip().lower())
    if not v or len(v) > 24:
        return False
    if v in _NON_SIZE_FIT_VALUES:
        return False
    return True


def parse_vinted_item_html(html_text: str, vinted_id: str = "") -> dict[str, Any]:
    """
    Extrai todas as fotografias (em ordem) e a descrição completa da página individual de um anúncio Vinted.
    Estratégias: __NEXT_DATA__ -> Next.js RSC (__next_f.push) -> JSON-LD -> HTML gallery/meta.
    """
    result: dict[str, Any] = {
        "photo_urls": [],
        "description": "",
        "title": "",
        "brand": "",
        "size": "",
        "condition": "",
        "seller_country_code": "",
        "seller_country": "",
        "measurements": "",
        "measurement_width_cm": None,
        "measurement_length_cm": None,
    }
    if not html_text or len(html_text) < 400:
        return result

    def _merge_item_dict(obj: dict[str, Any]) -> None:
        if isinstance(obj.get("photos"), list) and len(obj["photos"]) > len(result["photo_urls"]):
            extracted = _extract_photos_from_photo_list(obj["photos"])
            if len(extracted) > len(result["photo_urls"]):
                result["photo_urls"] = extracted
        desc = pick_text_field(obj, "description", "itemDescription", "item_description")
        if desc and len(desc) > len(result["description"]):
            result["description"] = desc
        if not result["title"]:
            result["title"] = pick_text_field(obj, "title")
        if not result["brand"]:
            result["brand"] = pick_text_field(obj, "brand_title", "brand", "brandName")
        if not result["size"]:
            result["size"] = pick_text_field(obj, "size_title", "size", "sizeName")
        if not result["condition"]:
            cond = pick_text_field(obj, "condition", "item_condition", "status")
            if cond.upper() not in ("ACTIVE", "SOLD", "DRAFT"):
                result["condition"] = cond
        m_lbl, m_w, m_l = extract_measurements_from_raw_item(obj)
        if m_w is not None and result["measurement_width_cm"] is None:
            result["measurement_width_cm"] = m_w
        if m_l is not None and result["measurement_length_cm"] is None:
            result["measurement_length_cm"] = m_l
        if m_lbl and not result["measurements"]:
            result["measurements"] = m_lbl
        s_cc, s_lbl = extract_seller_country_from_raw_item(obj)
        if s_cc and not result["seller_country_code"]:
            result["seller_country_code"] = s_cc
        if s_lbl and not result["seller_country"]:
            result["seller_country"] = s_lbl

    # 1. __NEXT_DATA__
    m_next = re.search(
        r'<script[^>]+id=["\']__NEXT_DATA__["\'][^>]*>([\s\S]*?)</script>',
        html_text,
        re.IGNORECASE,
    )
    if m_next:
        try:
            blob = json.loads(m_next.group(1).strip())
            found = _find_item_detail_in_node(blob, vinted_id)
            if found:
                _merge_item_dict(found)
        except Exception:
            pass

    # 2. Next.js RSC flight chunks (self.__next_f.push)
    if "__next_f.push" in html_text and (
        len(result["photo_urls"]) < 2
        or not result["description"]
        or not result["measurements"]
        or not result["seller_country_code"]
    ):
        for m_push in re.finditer(
            r'self\.__next_f\.push\(\[\s*\d+\s*,\s*("(?:\\.|[^"\\])*")\s*\]\)',
            html_text,
        ):
            try:
                chunk = json.loads(m_push.group(1))
            except Exception:
                continue
            if '"photos"' in chunk:
                for m_p in re.finditer(r'"photos"\s*:\s*\[', chunk):
                    arr_str = _extract_balanced_json_at(chunk, m_p.end() - 1, "[", "]")
                    if arr_str:
                        try:
                            arr = json.loads(arr_str)
                            if isinstance(arr, list):
                                extracted = _extract_photos_from_photo_list(arr)
                                if len(extracted) > len(result["photo_urls"]):
                                    result["photo_urls"] = extracted
                        except Exception:
                            pass
            if '"description"' in chunk and not result["description"]:
                for m_d in re.finditer(r'"description"\s*:\s*("(?:\\.|[^"\\])*")', chunk):
                    try:
                        cand_desc = json.loads(m_d.group(1)).strip()
                    except Exception:
                        continue
                    if cand_desc and len(cand_desc) > len(result["description"]):
                        result["description"] = cand_desc
            if not result["size"]:
                for pat_sz in (
                    r'"(?:size_title|sizeTitle)"\s*:\s*("(?:\\.|[^"\\])*")',
                    r'"size"\s*:\s*("(?:\\.|[^"\\])*")',
                ):
                    for m_sz in re.finditer(pat_sz, chunk):
                        try:
                            cand_sz = json.loads(m_sz.group(1)).strip()
                        except Exception:
                            continue
                        if _is_valid_size_value(cand_sz):
                            result["size"] = cand_sz
                            break
                    if result["size"]:
                        break
            if not result["condition"]:
                for m_cd in re.finditer(r'"(?:status|condition|item_condition)"\s*:\s*("(?:\\.|[^"\\])*")', chunk):
                    try:
                        cand_cd = json.loads(m_cd.group(1)).strip()
                    except Exception:
                        continue
                    if cand_cd and cand_cd.lower() in CONDITION_RANK:
                        result["condition"] = cand_cd
                        break
            if result["measurement_width_cm"] is None:
                m_mw = re.search(
                    r'"(?:measurement_width|measurementWidth)"\s*:\s*(?:"([^"]{1,24})"|(\d+(?:[.,]\d+)?))',
                    chunk,
                )
                if m_mw:
                    result["measurement_width_cm"] = _meas_num_to_cm(m_mw.group(1) or m_mw.group(2))
            if result["measurement_length_cm"] is None:
                m_ml = re.search(
                    r'"(?:measurement_length|measurementLength)"\s*:\s*(?:"([^"]{1,24})"|(\d+(?:[.,]\d+)?))',
                    chunk,
                )
                if m_ml:
                    result["measurement_length_cm"] = _meas_num_to_cm(m_ml.group(1) or m_ml.group(2))
            if not result["measurements"]:
                for m_pat in (
                    r'"measurements"\s*:\s*("(?:\\.|[^"\\])*")',
                    r'"code"\s*:\s*"measurements"[^}]{0,260}?"value"\s*:\s*("(?:\\.|[^"\\])*")',
                    r'"value"\s*:\s*("(?:\\.|[^"\\])*")[^}]{0,260}?"code"\s*:\s*"measurements"',
                    r'"(?:title|label)"\s*:\s*"(?:Medidas|Measurements|Mesures|Misure|Afmetingen|Ma(?:ß|ss)e)"[^}]{0,260}?"value"\s*:\s*("(?:\\.|[^"\\])*")',
                ):
                    m_ms = re.search(m_pat, chunk, re.IGNORECASE)
                    if m_ms:
                        try:
                            cand_ms = json.loads(m_ms.group(1)).strip()
                        except Exception:
                            cand_ms = ""
                        if cand_ms:
                            pw, pl = parse_vinted_measurements_text(cand_ms)
                            if pw is not None or pl is not None:
                                result["measurements"] = cand_ms[:80]
                                if result["measurement_width_cm"] is None:
                                    result["measurement_width_cm"] = pw
                                if result["measurement_length_cm"] is None:
                                    result["measurement_length_cm"] = pl
                                break
                if not result["measurements"] and '"measurements"' in chunk:
                    m_md = re.search(r'"measurements"\s*:\s*\{', chunk)
                    if m_md:
                        obj_s = _extract_balanced_json_at(chunk, m_md.end() - 1, "{", "}")
                        if obj_s:
                            try:
                                m_obj = json.loads(obj_s)
                                if isinstance(m_obj, dict):
                                    lbl, pw, pl = extract_measurements_from_raw_item({"measurements": m_obj})
                                    if pw is not None and result["measurement_width_cm"] is None:
                                        result["measurement_width_cm"] = pw
                                    if pl is not None and result["measurement_length_cm"] is None:
                                        result["measurement_length_cm"] = pl
                                    if lbl:
                                        result["measurements"] = lbl
                            except Exception:
                                pass
            if not result["seller_country_code"] and (
                '"user"' in chunk or '"seller"' in chunk or '"country_iso_code"' in chunk or '"country_title' in chunk
            ):
                # Extrai apenas do objeto do vendedor ("user"/"seller"/"owner"), ignorando config global do portal ("PT")
                for m_usr in re.finditer(r'(?<![a-zA-Z0-9_])"(?:user|seller|owner)"\s*:\s*\{', chunk):
                    usr_s = _extract_balanced_json_at(chunk, m_usr.end() - 1, "{", "}")
                    if not usr_s or len(usr_s) > 12000:
                        continue
                    try:
                        usr_obj = json.loads(usr_s)
                    except Exception:
                        continue
                    if not isinstance(usr_obj, dict):
                        continue
                    has_seller_hint = any(
                        k in usr_obj
                        for k in (
                            "login", "profile_url", "feedback_reputation", "item_count",
                            "country_title_local", "country_title", "country_iso_code", "city",
                        )
                    )
                    if not has_seller_hint:
                        continue
                    s_cc, s_lbl = extract_seller_country_from_raw_item(usr_obj)
                    if s_cc:
                        result["seller_country_code"] = s_cc
                        result["seller_country"] = s_lbl or s_cc
                        break

    # 3. JSON-LD (application/ld+json)
    if len(result["photo_urls"]) < 2 or not result["description"]:
        for m_ld in re.finditer(
            r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>([\s\S]*?)</script>',
            html_text,
            re.IGNORECASE,
        ):
            try:
                ld_obj = json.loads(m_ld.group(1).strip())
            except Exception:
                continue
            nodes = ld_obj if isinstance(ld_obj, list) else [ld_obj]
            for node in nodes:
                if not isinstance(node, dict):
                    continue
                if node.get("@type") in ("Product", "Offer") or "image" in node:
                    imgs = node.get("image")
                    if isinstance(imgs, str):
                        imgs = [imgs]
                    if isinstance(imgs, list):
                        extracted = _extract_photos_from_photo_list(imgs)
                        if len(extracted) > len(result["photo_urls"]):
                            result["photo_urls"] = extracted
                    desc = str(node.get("description") or "").strip()
                    if desc and len(desc) > len(result["description"]):
                        result["description"] = html.unescape(desc)
                    if not result["title"] and node.get("name"):
                        result["title"] = html.unescape(str(node["name"]).strip())

    # 4. Fallback HTML da galeria principal (apenas item-photo-* / og:image — ignora recomendados)
    if len(result["photo_urls"]) < 2:
        gallery_urls: list[str] = []
        for m_gp in re.finditer(
            r'data-testid=["\']item-photo-\d+["\'][\s\S]{0,600}?(https://images\d*\.vinted\.net/[^"\'\s<>]+)',
            html_text,
            re.IGNORECASE,
        ):
            gallery_urls.append(html.unescape(m_gp.group(1)))
        if not gallery_urls:
            for m_og in re.finditer(
                r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)["\']',
                html_text,
                re.IGNORECASE,
            ):
                gallery_urls.append(html.unescape(m_og.group(1)))
        extracted = deduplicate_photo_urls(gallery_urls)
        if len(extracted) > len(result["photo_urls"]):
            result["photo_urls"] = extracted

    if not result["description"]:
        for meta_pat in (
            r'<meta[^>]+property=["\']og:description["\'][^>]+content=["\']([^"\']+)["\']',
            r'<meta[^>]+name=["\']description["\'][^>]+content=["\']([^"\']+)["\']',
        ):
            m_meta = re.search(meta_pat, html_text, re.IGNORECASE)
            if m_meta:
                cand = html.unescape(m_meta.group(1)).strip()
                if cand:
                    result["description"] = cand
                    break

    # 5. Fallback DOM para o campo nativo 'Medidas' (data-testid ou bloco label -> valor)
    if not result["measurements"] and result["measurement_width_cm"] is None and result["measurement_length_cm"] is None:
        for dom_pat in (
            r'data-testid=["\x27](?:item-attributes-measurements|details-list--measurements(?:-value)?)["\x27][^>]*>([\s\S]{1,500}?)</div>',
            r'>(?:Medidas|Measurements|Mesures|Misure|Afmetingen|Ma(?:ß|ss)e)</[^>]+>\s*(?:<[^>]+>\s*){0,8}([^<]{3,60})',
        ):
            m_dom = re.search(dom_pat, html_text, re.IGNORECASE)
            if not m_dom:
                continue
            raw_txt = re.sub(r"<[^>]+>", " ", m_dom.group(1))
            raw_txt = re.sub(r"\s+", " ", html.unescape(raw_txt)).strip()
            pw, pl = parse_vinted_measurements_text(raw_txt)
            if pw is not None or pl is not None:
                result["measurement_width_cm"] = pw
                result["measurement_length_cm"] = pl
                result["measurements"] = format_vinted_measurements_label(raw_txt, pw, pl)
                break

    if not result["measurements"] and (
        result["measurement_width_cm"] is not None or result["measurement_length_cm"] is not None
    ):
        result["measurements"] = format_vinted_measurements_label(
            "", result["measurement_width_cm"], result["measurement_length_cm"]
        )

    # 6. Fallback DOM para localização/país do vendedor (ex.: 'Irlanda, Mullingar, WH')
    if not result["seller_country_code"]:
        for loc_pat in (
            r'data-testid=["\x27](?:item-user-location|user-location|item-details-location|details-list--location(?:-value)?)["\x27][^>]*>([\s\S]{1,300}?)</div>',
            r'data-testid=["\x27](?:item-user-location|user-location)["\x27][^>]*>([^<]{2,100})</',
        ):
            m_loc = re.search(loc_pat, html_text, re.IGNORECASE)
            if not m_loc:
                continue
            loc_txt = re.sub(r"<[^>]+>", " ", m_loc.group(1))
            loc_txt = re.sub(r"\s+", " ", html.unescape(loc_txt)).strip()
            s_cc = normalize_seller_country_code(loc_txt, allow_bare_iso=False)
            if s_cc:
                result["seller_country_code"] = s_cc
                result["seller_country"] = loc_txt[:60]
                break

    return result


def enrich_item_details(item: dict[str, Any]) -> dict[str, Any]:
    """
    Enriquece um candidato prestes a ser auditado pela IA com:
    - Múltiplas fotografias do anúncio (até MAX_AUDIT_PHOTOS: 2 primeiras + últimas/fita métrica)
    - Descrição completa do vendedor (sem truncar)
    Usa pedido direto ($0 via curl_cffi) e só usa proxies gratuitos se ENRICH_ITEM_VIA_PROXY=true.
    Em caso de falha, mantém intacta a foto de capa já recolhida (fallback seguro).
    """
    global _DIRECT_DETAIL_BLOCKED

    existing_urls = deduplicate_photo_urls(
        list(item.get("all_photo_urls") or [])
        + list(item.get("photo_urls") or [])
        + ([item["cover_url"]] if item.get("cover_url") else [])
    )
    has_enough_photos = len(existing_urls) >= MAX_AUDIT_PHOTOS
    has_desc = bool((item.get("description") or "").strip())
    has_country = bool((item.get("seller_country_code") or "").strip())

    if not ENRICH_ITEM_DETAILS or not item.get("url") or (has_enough_photos and has_desc and has_country):
        selected = select_audit_photo_urls(existing_urls, max_photos=MAX_AUDIT_PHOTOS)
        item["photo_urls"] = selected
        item["all_photo_urls"] = select_alert_photo_urls(existing_urls, max_photos=MAX_ALERT_PHOTOS)
        item["total_photos_found"] = len(existing_urls)
        item["included_last_photo"] = len(existing_urls) > len(selected) and len(selected) >= 2
        if selected and not item.get("cover_url"):
            item["cover_url"] = selected[0]
        return item

    html_text = ""
    url = item["url"]

    # Camada A ($0): GET direto à página do anúncio com impersonation Chrome
    if not _DIRECT_DETAIL_BLOCKED:
        try:
            sess = _init_direct_session()
            resp = sess.get(url, timeout=18)
            if resp.status_code in (403, 429):
                _DIRECT_DETAIL_BLOCKED = True
                log.info(
                    "  [Detalhe Direto $0] Bloqueado (HTTP %d); a manter dados do catálogo nesta corrida.",
                    resp.status_code,
                )
            elif resp.ok and len(resp.text) > 1000:
                html_text = resp.text
        except Exception as exc:
            log.debug("  [Detalhe Direto $0] Falha em #%s: %s", item.get("vinted_id"), str(exc)[:100])

    # Camada B (Opcional — desativada por defeito para poupar quota mensal de proxies)
    if not html_text and ENRICH_ITEM_VIA_PROXY:
        for pname, fn in (
            ("zenrows", _call_zenrows if ZENROWS_API_KEY and "zenrows" not in _EXHAUSTED_FREE_SCRAPERS else None),
            ("scrapingant", _call_scrapingant if SCRAPINGANT_API_KEY and "scrapingant" not in _EXHAUSTED_FREE_SCRAPERS else None),
            ("scrapedo", _call_scrapedo if SCRAPEDO_API_KEY and "scrapedo" not in _EXHAUSTED_FREE_SCRAPERS else None),
        ):
            if fn is None:
                continue
            try:
                html_text = fn(url)
                if html_text:
                    break
            except Exception as exc:
                log.debug("  [Detalhe %s] Falha em #%s: %s", pname, item.get("vinted_id"), str(exc)[:100])

    all_urls = list(existing_urls)
    if html_text:
        details = parse_vinted_item_html(html_text, vinted_id=str(item.get("vinted_id") or ""))
        if details["photo_urls"]:
            all_urls = deduplicate_photo_urls(details["photo_urls"] + existing_urls)
        if details["description"] and len(details["description"]) > len(item.get("description") or ""):
            item["description"] = details["description"]
        if details.get("brand") and not item.get("brand"):
            item["brand"] = details["brand"]
        cand_size = (details.get("size") or "").strip()
        if _is_valid_size_value(cand_size):
            item["size"] = cand_size
        cand_cond = (details.get("condition") or "").strip()
        if cand_cond and cand_cond.lower() in CONDITION_RANK:
            item["condition"] = cand_cond
        if details.get("measurement_width_cm") is not None and item.get("measurement_width_cm") is None:
            item["measurement_width_cm"] = details["measurement_width_cm"]
        if details.get("measurement_length_cm") is not None and item.get("measurement_length_cm") is None:
            item["measurement_length_cm"] = details["measurement_length_cm"]
        if details.get("measurements") and not item.get("measurements"):
            item["measurements"] = details["measurements"]
        if details.get("seller_country_code") and not item.get("seller_country_code"):
            item["seller_country_code"] = details["seller_country_code"]
        if details.get("seller_country") and not item.get("seller_country"):
            item["seller_country"] = details["seller_country"]

    selected = select_audit_photo_urls(all_urls, max_photos=MAX_AUDIT_PHOTOS)
    item["photo_urls"] = selected
    item["all_photo_urls"] = select_alert_photo_urls(all_urls, max_photos=MAX_ALERT_PHOTOS)
    item["total_photos_found"] = len(all_urls)
    item["included_last_photo"] = len(all_urls) > len(selected) and len(selected) >= 2
    if selected and not item.get("cover_url"):
        item["cover_url"] = selected[0]

    if item["included_last_photo"] and len(selected) >= 3:
        h_cnt, t_cnt = _balanced_head_tail_split(len(selected))
        sel_note = f" ({h_cnt} primeiras + {t_cnt} últimas/etiquetas/fita métrica)"
    elif item["included_last_photo"]:
        sel_note = " (inclui última/etiqueta)"
    else:
        sel_note = ""

    meas_log_bit = f" | medidas: {item['measurements']}" if item.get("measurements") else ""
    country_log_bit = f" | país: {item['seller_country_code']}" if item.get("seller_country_code") else ""
    log.info(
        "  [Detalhe #%s] fotos: %d/%d selecionadas%s | descrição: %d chars%s%s",
        item.get("vinted_id"),
        len(selected),
        len(all_urls),
        sel_note,
        len(item.get("description") or ""),
        meas_log_bit,
        country_log_bit,
    )
    return item


# =============================================================================
# 6. AUDITORIA VISUAL CÉTICA & RIGOROSA (VISÃO OBRIGATÓRIA PARA APROVAR)
# =============================================================================
def download_raw_image(url: str) -> bytes | None:
    if not url:
        return None
    try:
        r = requests.get(url, headers=HTTP_HEADERS, timeout=20)
        r.raise_for_status()
        return r.content
    except Exception as exc:
        log.debug("Falha ao descarregar imagem %s: %s", url[:60], exc)
        return None


def download_jpeg(
    url: str,
    max_dim: int = AUDIT_IMAGE_MAX_DIM,
    quality: int = AUDIT_IMAGE_QUALITY,
) -> bytes | None:
    raw = download_raw_image(url)
    if not raw:
        return None
    try:
        return encode_jpeg_bytes(raw, max_dim=max_dim, quality=quality)
    except Exception as exc:
        log.debug("Falha ao codificar imagem %s: %s", url[:60], exc)
        return None


def download_item_photos(
    item: dict[str, Any],
    cache_by_url: dict[str, bytes] | None = None,
    raw_cache_by_url: dict[str, bytes] | None = None,
) -> list[bytes]:
    raw_urls = item.get("photo_urls") or ([item["cover_url"]] if item.get("cover_url") else [])
    urls = select_audit_photo_urls(raw_urls, max_photos=MAX_AUDIT_PHOTOS)
    imgs: list[bytes] = []
    for u in urls:
        b = cache_by_url.get(u) if cache_by_url is not None else None
        if b is None:
            raw = raw_cache_by_url.get(u) if raw_cache_by_url is not None else None
            if raw is None:
                raw = download_raw_image(u)
                if raw and raw_cache_by_url is not None:
                    raw_cache_by_url[u] = raw
            if raw:
                try:
                    b = encode_jpeg_bytes(raw, max_dim=AUDIT_IMAGE_MAX_DIM, quality=AUDIT_IMAGE_QUALITY)
                except Exception as exc:
                    log.debug("Falha ao codificar imagem %s: %s", u[:60], exc)
                    b = None
            if b and cache_by_url is not None:
                cache_by_url[u] = b
        if b:
            imgs.append(b)
    return imgs


def build_stage2_highres_photos(
    item: dict[str, Any],
    raw_cache_by_url: dict[str, bytes] | None = None,
    fallback_photos: list[bytes] | None = None,
) -> list[bytes]:
    """Re-codifica em alta resolução (STAGE2_IMAGE_MAX_DIM) a partir dos bytes originais já em memória (0 pedidos HTTP extra)."""
    if raw_cache_by_url:
        raw_urls = item.get("photo_urls") or ([item["cover_url"]] if item.get("cover_url") else [])
        urls = select_audit_photo_urls(raw_urls, max_photos=MAX_AUDIT_PHOTOS)
        raw_list = [raw_cache_by_url[u] for u in urls if u in raw_cache_by_url]
        if raw_list:
            hi_res = encode_photo_batch(
                raw_list,
                max_dim=STAGE2_IMAGE_MAX_DIM,
                quality=STAGE2_IMAGE_QUALITY,
            )
            if hi_res:
                return hi_res
    return list(fallback_photos or [])


def download_alert_photos(
    item: dict[str, Any],
    cache_by_url: dict[str, bytes] | None = None,
) -> list[bytes]:
    raw_urls = (
        item.get("all_photo_urls")
        or item.get("photo_urls")
        or ([item["cover_url"]] if item.get("cover_url") else [])
    )
    urls = select_alert_photo_urls(raw_urls, max_photos=MAX_ALERT_PHOTOS)
    imgs: list[bytes] = []
    for u in urls:
        b = cache_by_url.get(u) if cache_by_url is not None else None
        if b is None:
            b = download_jpeg(u)
            if b and cache_by_url is not None:
                cache_by_url[u] = b
        if b:
            imgs.append(b)
    return imgs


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
        headers={"x-goog-api-key": GEMINI_API_KEY},
        timeout=20,
    )
    resp.raise_for_status()
    candidates: list[str] = []
    for m in resp.json().get("models", []):
        name = m.get("name", "").replace("models/", "")
        if "generateContent" not in m.get("supportedGenerationMethods", []):
            continue
        low = name.lower()
        if low in GEMINI_BLOCKED_MODELS or any(low.startswith(f"{blk}-") for blk in GEMINI_BLOCKED_MODELS):
            continue
        if any(
            b in low
            for b in ("tts", "image", "audio", "embedding", "veo", "aqa", "omni", "robotics", "latest", "exp", "thinking")
        ):
            continue
        # Fase 1 isolada nos modelos flash-lite para não queimar a quota 429 dos verificadores da Fase 2
        if "gemini" in low and "flash-lite" in low:
            candidates.append(name)

    priority_index = {m.lower(): idx for idx, m in enumerate(VINTED_STAGE1_GEMINI_PRIORITY)}

    def sort_key(n: str) -> tuple[int, int, int, str]:
        low = n.lower()
        if low in priority_index:
            return (0, priority_index[low], 0, low)
        is_preview = 1 if "preview" in low else 0
        return (1, is_preview, 0, low)

    candidates.sort(key=sort_key)
    _GEMINI_MODELS_CACHE = candidates[:GEMINI_POOL_SIZE] or list(VINTED_STAGE1_GEMINI_PRIORITY)
    log.info("Pool Gemini Fase 1 (flash-lite) selecionado: %s", _GEMINI_MODELS_CACHE)
    return _GEMINI_MODELS_CACHE


def _ordered_available_gemini_models() -> list[str]:
    pool = [m for m in discover_gemini_models() if m not in _EXHAUSTED_GEMINI_MODELS]
    healthy = [m for m in pool if m not in _DEGRADED_GEMINI_MODELS]
    degraded = [m for m in pool if m in _DEGRADED_GEMINI_MODELS]
    return healthy + degraded


def _record_gemini_transient_failure(model: str, reason: str) -> None:
    count = _GEMINI_TRANSIENT_FAILS.get(model, 0) + 1
    _GEMINI_TRANSIENT_FAILS[model] = count
    if count >= GEMINI_DEMOTE_AFTER_5XX and model not in _DEGRADED_GEMINI_MODELS:
        _DEGRADED_GEMINI_MODELS.add(model)
        log.warning(
            "Gemini (%s) despromovido para o fim da fila nesta execução (%d falhas %s).",
            model,
            count,
            reason,
        )


def call_gemini(user_prompt: str, photos_bytes: list[bytes], system_prompt: str | None = None) -> tuple[str, bool, int]:
    available = _ordered_available_gemini_models()
    if not available:
        raise RuntimeError("Todos os modelos Gemini atingiram quota (429) nesta execução.")

    selected_photos = _pick_head_tail_bytes(photos_bytes, MAX_AUDIT_PHOTOS)
    parts: list[dict[str, Any]] = [{"text": user_prompt}]
    for pb in selected_photos:
        parts.append(
            {
                "inline_data": {
                    "mime_type": "image/jpeg",
                    "data": base64.b64encode(pb).decode("ascii"),
                }
            }
        )

    last_exc: Exception | None = None
    for model in available:
        try:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
            resp = requests.post(
                url,
                headers={
                    "x-goog-api-key": GEMINI_API_KEY,
                    "Content-Type": "application/json",
                },
                json={
                    "systemInstruction": {"parts": [{"text": system_prompt or AUDITOR_SYSTEM_PROMPT}]},
                    "contents": [{"parts": parts}],
                    "generationConfig": {
                        "temperature": AI_TEMPERATURE,
                        "responseMimeType": "application/json",
                    },
                },
                timeout=GEMINI_REQUEST_TIMEOUT,
            )
            if resp.status_code == 429:
                _EXHAUSTED_GEMINI_MODELS.add(model)
                if QUOTA:
                    QUOTA.record_ai("gemini", model, ok=False, is_429=True)
                log.warning("Gemini (%s) em 429 — retirado da rotação nesta execução.", model)
                continue
            if resp.status_code == 404:
                _EXHAUSTED_GEMINI_MODELS.add(model)
                if QUOTA:
                    QUOTA.record_ai("gemini", model, ok=False, is_429=False)
                log.warning("Gemini (%s) devolveu HTTP 404 — retirado da rotação nesta execução.", model)
                continue
            if resp.status_code in (500, 502, 503, 504):
                err_msg = f"HTTP {resp.status_code} ({resp.reason or 'Server Error'})"
                last_exc = RuntimeError(err_msg)
                if QUOTA:
                    QUOTA.record_ai("gemini", model, ok=False, is_429=False)
                log.warning("Gemini (%s) falhou: %s", model, err_msg)
                _record_gemini_transient_failure(model, f"HTTP {resp.status_code}")
                continue
            resp.raise_for_status()
            body = resp.json()
            tokens = int((body.get("usageMetadata") or {}).get("totalTokenCount") or 0)
            if QUOTA:
                QUOTA.record_ai("gemini", model, ok=True, tokens=tokens)
            _GEMINI_TRANSIENT_FAILS[model] = 0
            _DEGRADED_GEMINI_MODELS.discard(model)
            global _LAST_AI_MODEL_USED
            _LAST_AI_MODEL_USED = model
            text = "".join(p.get("text", "") for p in body["candidates"][0]["content"]["parts"])
            return text, bool(selected_photos), len(selected_photos)
        except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as exc:
            last_exc = exc
            if QUOTA:
                QUOTA.record_ai("gemini", model, ok=False, is_429=False)
            log.warning("Gemini (%s) falhou por rede/timeout: %s", model, sanitize_log_text(exc))
            _record_gemini_transient_failure(model, "rede/timeout")
        except Exception as exc:
            last_exc = exc
            if QUOTA:
                QUOTA.record_ai("gemini", model, ok=False, is_429=("429" in str(exc)))
            log.warning("Gemini (%s) falhou: %s", model, sanitize_log_text(exc))
    raise RuntimeError(f"Gemini falhou: {sanitize_log_text(last_exc)}")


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


def call_groq_vision(user_prompt: str, photos_bytes: list[bytes], system_prompt: str | None = None) -> tuple[str, bool, int]:
    if not photos_bytes:
        raise RuntimeError("Sem fotografia para auditoria visual na Groq.")

    global _GROQ_VISION_WARNED, _GROQ_VISION_UNAVAILABLE
    if AI_GROQ_MODEL:
        model = AI_GROQ_MODEL
    else:
        if _GROQ_VISION_UNAVAILABLE:
            raise RuntimeError("Sem modelo de visão ativo na Groq.")
        ids = get_groq_models()
        v_models = [
            i for i in ids
            if any(
                k in i.lower()
                for k in ("llama-4", "scout", "maverick", "vision", "-vl", "_vl", "/vl", "pixtral", "llava", "gemma-3", "gemma-4", "multimodal")
            )
            and not any(
                b in i.lower()
                for b in ("whisper", "guard", "tts", "audio", "safeguard", "compound")
            )
        ]
        if not v_models:
            _GROQ_VISION_UNAVAILABLE = True
            if not _GROQ_VISION_WARNED:
                _GROQ_VISION_WARNED = True
                log.warning(
                    "Groq sem modelo de visão detetado; modelos ativos na conta (%d): %s",
                    len(ids),
                    ", ".join(sorted(ids)[:20]),
                )
            raise RuntimeError("Sem modelo de visão ativo na Groq.")
        v_models.sort(reverse=True)
        model = v_models[0]

    # API Groq Vision aceita até 5 imagens por pedido: mantém 2 primeiras + 3 últimas (etiquetas/fita métrica)
    groq_limit = min(MAX_AUDIT_PHOTOS, 5)
    selected_photos = _pick_head_tail_bytes(photos_bytes, groq_limit)
    prompt_text = user_prompt
    if len(selected_photos) != len(photos_bytes):
        prompt_text = re.sub(
            r"Fotos enviadas: \d+.*",
            f"Fotos enviadas: {len(selected_photos)} (2 primeiras + {max(0, len(selected_photos) - 2)} últimas com etiquetas/fita métrica)",
            user_prompt,
        )
    user_content: list[dict[str, Any]] = [{"type": "text", "text": prompt_text}]
    for pb in selected_photos:
        b64 = base64.b64encode(pb).decode("ascii")
        user_content.append(
            {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}}
        )

    r = requests.post(
        "https://api.groq.com/openai/v1/chat/completions",
        headers={"Authorization": f"Bearer {GROQ_API_KEY}", "Content-Type": "application/json"},
        json={
            "model": model,
            "temperature": AI_TEMPERATURE,
            "messages": [
                {"role": "system", "content": system_prompt or AUDITOR_SYSTEM_PROMPT},
                {"role": "user", "content": user_content},
            ],
        },
        timeout=55,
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
    global _LAST_AI_MODEL_USED
    _LAST_AI_MODEL_USED = f"groq:{model}"
    return data["choices"][0]["message"]["content"], True, len(selected_photos)


def call_requesty_vision(user_prompt: str, photos_bytes: list[bytes], system_prompt: str | None = None) -> tuple[str, bool, int]:
    if not photos_bytes:
        raise RuntimeError("Sem fotografia para auditoria visual na Requesty.")

    global _REQUESTY_EXHAUSTED, _LAST_AI_MODEL_USED
    if _REQUESTY_EXHAUSTED:
        raise RuntimeError("Requesty esgotada/indisponível nesta execução.")

    model = AI_REQUESTY_MODEL or "google/gemma-4-31b-it"
    timeout = int(VINTED_AI_CONFIG.get("requesty_timeout_seconds") or VINTED_REQUESTY_TIMEOUT)
    selected_photos = _pick_head_tail_bytes(photos_bytes, min(MAX_AUDIT_PHOTOS, 5))
    attempts = [selected_photos]
    if len(selected_photos) > 1:
        attempts.append(selected_photos[:1])

    last_resp = None
    for batch in attempts:
        prompt_text = user_prompt
        if len(batch) != len(photos_bytes):
            prompt_text = re.sub(
                r"Fotos enviadas: \d+.*",
                f"Fotos enviadas: {len(batch)}",
                user_prompt,
            )
        user_content: list[dict[str, Any]] = [{"type": "text", "text": prompt_text}]
        for pb in batch:
            b64 = base64.b64encode(pb).decode("ascii")
            user_content.append(
                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}}
            )

        r = requests.post(
            "https://router.requesty.ai/v1/chat/completions",
            headers={"Authorization": f"Bearer {REQUESTY_API_KEY}", "Content-Type": "application/json"},
            json={
                "model": model,
                "temperature": AI_TEMPERATURE,
                "messages": [
                    {"role": "system", "content": system_prompt or AUDITOR_SYSTEM_PROMPT},
                    {"role": "user", "content": user_content},
                ],
            },
            timeout=timeout,
        )
        last_resp = r
        if r.status_code == 400 and len(batch) > 1:
            log.warning("Requesty recusou %d fotos (HTTP 400); a tentar fallback com 1 foto.", len(batch))
            continue
        if r.status_code == 429:
            _REQUESTY_EXHAUSTED = True
            if QUOTA:
                QUOTA.record_ai("requesty", model, ok=False, is_429=True)
            r.raise_for_status()
        if r.status_code in (401, 402, 403, 404):
            _REQUESTY_EXHAUSTED = True
            if QUOTA:
                QUOTA.record_ai("requesty", model, ok=False, is_429=False)
            r.raise_for_status()
        if not r.ok:
            if QUOTA:
                QUOTA.record_ai("requesty", model, ok=False)
            r.raise_for_status()

        data = r.json()
        tokens = int((data.get("usage") or {}).get("total_tokens") or 0)
        if QUOTA:
            QUOTA.record_ai("requesty", model, ok=True, tokens=tokens)
        _LAST_AI_MODEL_USED = f"requesty:{model}"
        return data["choices"][0]["message"]["content"], True, len(batch)

    assert last_resp is not None
    last_resp.raise_for_status()
    raise RuntimeError("Requesty falhou sem resposta válida.")


def call_openrouter_vision(user_prompt: str, photos_bytes: list[bytes], system_prompt: str | None = None) -> tuple[str, bool, int]:
    if not photos_bytes:
        raise RuntimeError("Sem fotografia para auditoria visual no OpenRouter.")

    model = "openrouter/free"
    selected_photos = _pick_head_tail_bytes(photos_bytes, min(MAX_AUDIT_PHOTOS, 5))
    attempts = [selected_photos]
    if len(selected_photos) > 1:
        attempts.append(selected_photos[:1])

    last_resp = None
    for batch in attempts:
        prompt_text = user_prompt
        if len(batch) != len(photos_bytes):
            prompt_text = re.sub(
                r"Fotos enviadas: \d+.*",
                f"Fotos enviadas: {len(batch)}",
                user_prompt,
            )
        user_content: list[dict[str, Any]] = [{"type": "text", "text": prompt_text}]
        for pb in batch:
            b64 = base64.b64encode(pb).decode("ascii")
            user_content.append(
                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}}
            )

        r = requests.post(
            "https://openrouter.ai/api/v1/chat/completions",
            headers={"Authorization": f"Bearer {OPENROUTER_API_KEY}", "Content-Type": "application/json"},
            json={
                "model": model,
                "temperature": AI_TEMPERATURE,
                "messages": [
                    {"role": "system", "content": system_prompt or AUDITOR_SYSTEM_PROMPT},
                    {"role": "user", "content": user_content},
                ],
            },
            timeout=55,
        )
        last_resp = r
        if r.status_code == 400 and len(batch) > 1:
            log.warning("OpenRouter recusou %d fotos (HTTP 400); a tentar fallback com 1 foto.", len(batch))
            continue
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
        global _LAST_AI_MODEL_USED
        _LAST_AI_MODEL_USED = f"openrouter:{model}"
        return data["choices"][0]["message"]["content"], True, len(batch)

    assert last_resp is not None
    last_resp.raise_for_status()
    raise RuntimeError("OpenRouter falhou sem resposta válida.")


_BOTTOM_EXPLICIT_KEYWORDS = (
    "calça", "calças", "calca", "calcas", "chino", "chinos",
    "pantalon", "pantalons", "pantalón", "pantalones",
    "pantaloni", "trouser", "trousers", "pants", "broek", "hose", "hosen",
    "vaquero", "vaqueros", "jogger", "joggers", "sweatpants", "trackpants",
    "bermuda", "bermudas", "calções", "calcoes", "shorts",
)
_DENIM_BOTTOM_KEYWORDS = ("ganga", "jean", "jeans")
_BOTTOM_KEYWORDS = _BOTTOM_EXPLICIT_KEYWORDS + _DENIM_BOTTOM_KEYWORDS


def _is_bottom_item(item: dict[str, Any]) -> bool:
    title_l = (item.get("title") or "").lower()
    title_url = f"{title_l} {item.get('url') or ''}".lower()
    if any(_contains_term(title_url, kw) for kw in _BOTTOM_EXPLICIT_KEYWORDS):
        return True
    is_shirt_or_outer = _is_shirt_title(title_l) or _detect_is_outerwear(title_l)
    if any(_contains_term(title_url, kw) for kw in _DENIM_BOTTOM_KEYWORDS):
        if not is_shirt_or_outer:
            return True
    if not is_shirt_or_outer:
        size_norm = (item.get("size") or "").strip().lower()
        if re.search(r"\bw\s*\d{2}\b|\b3[0-8]\s*[/x]\s*(?:2[6-9]|3[0-6])\b", size_norm):
            return True
    return False


def _parse_opt_cm(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        v = float(value)
        return round(v, 1) if v > 0 else None
    s = str(value).strip()
    if not s or s.lower() in ("null", "none", "n/a", "na", "-"):
        return None
    m = re.search(r"(\d+(?:[.,]\d+)?)", s)
    if not m:
        return None
    v = float(m.group(1).replace(",", "."))
    return round(v, 1) if v > 0 else None


def _parse_opt_bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if value is None:
        return None
    s = str(value).strip().lower()
    if s in ("true", "1", "sim", "yes"):
        return True
    if s in ("false", "0", "não", "nao", "no"):
        return False
    return None


_OUTERWEAR_KEYWORDS = (
    "casaco", "jaqueta", "blusão", "blusao", "sobrecamisa", "overshirt",
    "surchemise", "blazer", "veste", "jacket", "coat", "doudoune", "parka",
    "trench", "anorak", "giacca", "giubbotto", "chaqueta", "cazadora",
    "abrigo", "down", "puffer", "bomber", "gilet", "colete", "peacoat",
)

def _detect_is_outerwear(title: str) -> bool:
    title_l = (title or "").lower()
    return any(_contains_term(title_l, kw) for kw in _OUTERWEAR_KEYWORDS)


def _normalize_category(raw: Any, fallback: str = "top") -> str:
    val = str(raw or "").strip().lower()
    if val in ("pants", "bottom", "trousers", "chinos", "calças", "calcas"):
        return "pants"
    if val in ("outerwear", "jacket", "coat", "casaco"):
        return "outerwear"
    if val == "top":
        return "top"
    fb = str(fallback or "top").strip().lower()
    return "pants" if fb in ("pants", "bottom") else (fb if fb in ("top", "outerwear") else "top")


def _infer_item_type(item: dict[str, Any]) -> str:
    if _is_bottom_item(item):
        return "pants"
    if _detect_is_outerwear(str(item.get("title") or "")):
        return "outerwear"
    return "top"


def _parse_production_year(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        s = value.strip()
        m_slash = re.fullmatch(r"(?:0?[1-9]|1[0-2])\s*/\s*(\d{2})", s)
        if m_slash:
            yy = int(m_slash.group(1))
            return (1900 + yy) if yy >= 50 else (2000 + yy)
        m_mmyy = re.fullmatch(r"(0[1-9]|1[0-2])(\d{2})", s)
        if m_mmyy:
            yy = int(m_mmyy.group(2))
            return (1900 + yy) if yy >= 50 else (2000 + yy)
    y = _to_int(value)
    if y is None:
        return None
    if 1950 <= y <= 2035:
        return y
    return None


def _extract_synthetic_pct(material: str) -> int | None:
    if not material:
        return None
    matches = SYNTHETIC_FIBER_PCT_RE.findall(material)
    if matches:
        total = sum(int(m) for m in matches)
        return max(0, min(100, total))
    if SYNTHETIC_FIBER_WORD_RE.search(material) and not NATURAL_FIBER_WORD_RE.search(material):
        return 100
    return None


def _is_majority_synthetic_material(material: str) -> bool:
    if not material:
        return False
    pct = _extract_synthetic_pct(material)
    if pct is not None:
        return pct >= 50
    return bool(SYNTHETIC_FIBER_WORD_RE.search(material) and not NATURAL_FIBER_WORD_RE.search(material))


def apply_audit_gates(
    audit: dict[str, Any],
    door_price: float,
    brand: str = "",
    title: str = "",
    default_item_type: str = "top",
    photo_count: int | None = None,
    description: str = "",
    size: str = "",
    strict_care_label_under_15: bool | None = None,
    native_width_cm: float | None = None,
    native_length_cm: float | None = None,
) -> dict[str, Any]:
    reasons: list[str] = []
    category = _normalize_category(
        audit.get("category") if audit.get("category") is not None else audit.get("item_type"),
        fallback=default_item_type,
    )
    audit["category"] = category
    audit["item_type"] = category

    chest = _parse_opt_cm(audit.get("chest_cm"))
    length = _parse_opt_cm(audit.get("length_cm"))
    if category in ("top", "outerwear"):
        if chest is None and native_width_cm is not None and 25.0 <= native_width_cm <= 85.0:
            chest = round(float(native_width_cm), 1)
        if length is None and native_length_cm is not None and 45.0 <= native_length_cm <= 110.0:
            length = round(float(native_length_cm), 1)
    shoulder = _parse_opt_cm(
        audit.get("shoulder_cm") if audit.get("shoulder_cm") is not None else audit.get("shoulders_cm")
    )
    outseam = _parse_opt_cm(audit.get("outseam_cm"))
    waist_flat = _parse_opt_cm(audit.get("waist_flat_cm"))
    thigh_flat = _parse_opt_cm(audit.get("thigh_flat_cm"))

    has_full_front = _parse_opt_bool(
        audit.get("has_full_front")
        if "has_full_front" in audit
        else audit.get("full_front_photo_visible")
    )
    has_full_back = _parse_opt_bool(
        audit.get("has_full_back")
        if "has_full_back" in audit
        else audit.get("back_photo_visible")
    )
    has_collar_label = _parse_opt_bool(audit.get("has_collar_label"))
    has_readable_care_label = _parse_opt_bool(
        audit.get("has_readable_care_label")
        if "has_readable_care_label" in audit
        else audit.get("care_tag_readable")
    )
    is_old_collection = _parse_opt_bool(
        audit.get("is_old_collection")
        if "is_old_collection" in audit
        else audit.get("is_vintage_label")
    )
    is_womenswear_suspected = _parse_opt_bool(
        audit.get("is_womenswear_suspected")
        if "is_womenswear_suspected" in audit
        else audit.get("is_womens_item")
    )
    has_visible_defect_or_fade = _parse_opt_bool(audit.get("has_visible_defect_or_fade"))
    production_year = _parse_production_year(audit.get("production_year"))
    has_qr_code = bool(_parse_opt_bool(audit.get("has_qr_code")))
    has_tommy_legacy_url = bool(_parse_opt_bool(audit.get("has_tommy_legacy_url")))
    is_uniqlo_letter_waist_pants = bool(_parse_opt_bool(audit.get("is_uniqlo_letter_waist_pants")))

    is_polo = _parse_opt_bool(audit.get("is_polo"))
    is_short_sleeve_shirt = _parse_opt_bool(audit.get("is_short_sleeve_shirt"))
    label_size_mismatch = _parse_opt_bool(audit.get("label_size_mismatch"))
    disallowed_pattern = _parse_opt_bool(audit.get("disallowed_pattern"))
    size_tag_visible = _parse_opt_bool(audit.get("size_tag_visible"))

    raw_label_val = audit.get("label_size_raw")
    raw_label = "" if raw_label_val is None else str(raw_label_val).strip()
    if raw_label.lower() in ("null", "none", "n/a", "na", "-"):
        raw_label = ""

    raw_care_code_val = audit.get("care_label_code")
    care_label_code_str = "" if raw_care_code_val is None else str(raw_care_code_val).strip()[:64]
    if care_label_code_str.lower() in ("null", "none", "n/a", "na", "-"):
        care_label_code_str = ""
    care_label_code = care_label_code_str or None

    raw_comp_val = audit.get("composition_text")
    composition_text_str = "" if raw_comp_val is None else str(raw_comp_val).strip()[:200]
    if composition_text_str.lower() in ("null", "none", "n/a", "na", "-"):
        composition_text_str = ""
    composition_text = composition_text_str or None

    pants_label_val = audit.get("pants_label_size")
    pants_label_size = "" if pants_label_val is None else str(pants_label_val).strip()
    if pants_label_size.lower() in ("null", "none", "n/a", "na", "-"):
        pants_label_size = ""
    if not pants_label_size and category == "pants" and raw_label:
        pants_label_size = raw_label
    pants_waist_w_equiv = _to_int(audit.get("pants_waist_w_equiv"))

    material = (audit.get("material_confirmed") or "").strip().lower()
    synthetic_pct = _to_int(audit.get("synthetic_pct"))
    if synthetic_pct is not None:
        synthetic_pct = max(0, min(100, synthetic_pct))
    else:
        synthetic_pct = _extract_synthetic_pct(material)

    brand_l = f"{brand} {title}".lower()
    title_l = (title or "").lower()
    desc_l = (description or "").lower()
    size_l = (size or "").lower()
    size_hay = " ".join(p for p in (title_l, size_l, desc_l) if p)
    text_hay = " ".join(p for p in (title_l, desc_l) if p)

    pants_cut_hay = " ".join(
        p for p in (title_l, desc_l, size_l, raw_label.lower(), pants_label_size.lower()) if p
    )
    is_slim_pants = (category == "pants") and bool(SLIM_FIT_PATTERN.search(pants_cut_hay))

    has_meas = any(v is not None for v in (chest, length, outseam, waist_flat, thigh_flat))
    if category == "pants":
        has_critical_meas = (
            (outseam is not None)
            and (waist_flat is not None)
            and ((not is_slim_pants) or (thigh_flat is not None))
        )
    else:
        has_critical_meas = (chest is not None) and (length is not None)

    # Sanitização anti-contradição de has_readable_care_label:
    # 1) Exige composition_text não vazio com pelo menos uma percentagem de fibra (ex.: "100% algodão").
    # 2) Se o resumo ou Ação/Medidas referirem ausência/pedido de foto da etiqueta de composição, força False.
    has_valid_composition_pct = bool(composition_text and COMPOSITION_PCT_RE.search(composition_text))
    if not has_valid_composition_pct:
        has_readable_care_label = False
    care_text_hay = " ".join(
        str(audit.get(k) or "").strip()
        for k in ("verdict", "fit_note", "summary", "action_measures")
        if audit.get(k)
    )
    if care_text_hay and MISSING_CARE_LABEL_RE.search(care_text_hay):
        has_readable_care_label = False
    if care_text_hay and MISSING_BACK_RE.search(care_text_hay):
        has_full_back = False
    if care_text_hay and MISSING_FRONT_OR_BAD_LAYOUT_RE.search(care_text_hay):
        has_full_front = False

    # Deteta URL legado Tommy ou calças Uniqlo com intervalo de cintura também a partir do texto/etiquetas
    age_markers_l = str(audit.get("age_markers_found") or "").lower()
    care_lit_l = str(audit.get("care_label_literal") or "").lower()
    if "www.tommy.com" in text_hay or "www.tommy.com" in age_markers_l or "www.tommy.com" in care_lit_l:
        has_tommy_legacy_url = True
    if (not is_uniqlo_letter_waist_pants) and ("uniqlo" in brand_l) and (category == "pants"):
        uniqlo_waist_hay = " ".join(
            p for p in (text_hay, size_l, raw_label.lower(), pants_label_size.lower(), care_lit_l, care_text_hay.lower())
            if p
        )
        if UNIQLO_LETTER_WAIST_PATTERN.search(uniqlo_waist_hay):
            is_uniqlo_letter_waist_pants = True
    if not material and has_valid_composition_pct and composition_text:
        material = composition_text.lower()
    care_ok = (
        (has_readable_care_label is True)
        and has_valid_composition_pct
        and (material not in UNCONFIRMED_MATERIALS)
    )
    is_shirt = (category != "pants") and _is_shirt_title(title_l)
    is_lacoste = "lacoste" in brand_l or "lacoste" in title_l
    is_polo_any = (is_polo is True) or _is_polo_listing(title_l, desc_l)

    collar_eu = _to_int(audit.get("collar_size_eu"))
    lacoste_num = _to_int(audit.get("lacoste_size_num"))

    raw_as_int = _to_int(raw_label) if raw_label.isdigit() else None
    if collar_eu is None and is_shirt and raw_as_int is not None and 36 <= raw_as_int <= 50:
        collar_eu = raw_as_int
    if lacoste_num is None and is_lacoste:
        if raw_as_int is not None and 1 <= raw_as_int <= 9:
            lacoste_num = raw_as_int
        elif raw_label:
            m_lac_raw = re.fullmatch(r"(?:t|fr)\s*\.?\s*([1-9])", raw_label, re.IGNORECASE)
            if m_lac_raw:
                lacoste_num = int(m_lac_raw.group(1))

    audit["chest_cm"] = chest
    audit["length_cm"] = length
    audit["shoulder_cm"] = shoulder
    audit["shoulders_cm"] = shoulder
    audit["outseam_cm"] = outseam
    audit["waist_flat_cm"] = waist_flat
    audit["thigh_flat_cm"] = thigh_flat
    audit["pants_label_size"] = pants_label_size or None
    audit["pants_waist_w_equiv"] = pants_waist_w_equiv
    audit["has_measurements"] = has_meas
    audit["synthetic_pct"] = synthetic_pct
    audit["has_qr_code"] = has_qr_code
    audit["has_tommy_legacy_url"] = has_tommy_legacy_url
    audit["is_uniqlo_letter_waist_pants"] = is_uniqlo_letter_waist_pants
    audit["production_year"] = production_year
    audit["is_old_collection"] = bool(is_old_collection)
    audit["is_vintage_label"] = bool(is_old_collection)
    audit["has_visible_defect_or_fade"] = bool(has_visible_defect_or_fade)
    audit["is_womenswear_suspected"] = bool(is_womenswear_suspected)
    audit["is_womens_item"] = bool(is_womenswear_suspected)
    audit["is_polo"] = is_polo
    audit["is_short_sleeve_shirt"] = is_short_sleeve_shirt
    audit["label_size_raw"] = raw_label or None
    audit["care_label_code"] = care_label_code
    audit["collar_size_eu"] = collar_eu
    audit["lacoste_size_num"] = lacoste_num
    audit["label_size_mismatch"] = label_size_mismatch
    audit["disallowed_pattern"] = disallowed_pattern
    audit["size_tag_visible"] = size_tag_visible
    audit["has_collar_label"] = bool(has_collar_label)
    audit["composition_text"] = composition_text
    audit["has_readable_care_label"] = care_ok
    audit["care_tag_readable"] = care_ok
    audit["has_full_front"] = bool(has_full_front)
    audit["full_front_photo_visible"] = bool(has_full_front)
    audit["has_full_back"] = bool(has_full_back)
    audit["back_photo_visible"] = bool(has_full_back)

    # 1. Excesso de preço à porta (inegociável)
    is_wool_knit = any(
        k in material for k in ("lã", "merino", "caxemira", "cashmere", "wool", "lambswool")
    )
    is_uniqlo_premium = care_ok and (
        ("caxemira" in material or "cashmere" in material) and has_critical_meas
        or (category == "outerwear" and any(k in material for k in ("penugem", "penas", "down")))
    )
    if is_polo_any and door_price > MAX_DOOR_PRICE_POLO:
        reasons.append(f"polo acima do teto ({door_price:.2f} € > {MAX_DOOR_PRICE_POLO:.2f} €)")
    if is_wool_knit and category == "top" and not has_critical_meas and door_price > MAX_DOOR_PRICE_WOOL_NO_MEAS:
        reasons.append(f"lã/caxemira sem medidas acima de {MAX_DOOR_PRICE_WOOL_NO_MEAS:g} € ({door_price:.2f} €)")
    if "uniqlo" in brand_l and not is_uniqlo_premium and door_price > MAX_DOOR_PRICE_UNIQLO_BASIC:
        reasons.append(f"Uniqlo básica acima do teto ({door_price:.2f} € > {MAX_DOOR_PRICE_UNIQLO_BASIC:.2f} €)")
    if door_price > MAX_DOOR_PRICE_GENERAL:
        reasons.append(f"preço à porta acima do teto geral ({door_price:.2f} € > {MAX_DOOR_PRICE_GENERAL:.2f} €)")

    # 2. Cobertura visual e etiqueta interior de composição
    # Cobertura visual: frente E costas completas (sem peça dobrada/amarrotada/cortada) são bloqueio rígido em qualquer preço/modelo.
    # Etiqueta interior de composição: gate rígido acima de 15,00 € à porta (e sempre em blazers/calças ou modo estrito);
    # <= 15,00 € em tops/casacos não-blazer limpos (modo não estrito): limita score <= 7 + exige pedido da foto em Ação/Medidas.
    strict_care_u15 = (
        STRICT_CARE_LABEL_UNDER_15
        if strict_care_label_under_15 is None
        else bool(strict_care_label_under_15)
    )
    is_blazer = bool(BLAZER_PATTERN.search(text_hay))
    if photo_count is not None and photo_count <= 2:
        reasons.append(f"cobertura fotográfica insuficiente ({photo_count} fotos)")
    if (has_full_front is not True) or (has_full_back is not True):
        reasons.append("Falta fotografia completa da frente/costas ou peça dobrada/amarrotada/cortada")
    if not care_ok:
        if door_price > MAX_DOOR_PRICE_NO_CARE_LABEL:
            reasons.append(
                f"Sem etiqueta interior de composição legível acima de 15,00 € à porta "
                f"(preco_a_porta={door_price:.2f} €)"
            )
        elif is_blazer or (category == "pants") or strict_care_u15:
            reasons.append("etiqueta interior de composição ausente ou ilegível")
    if size_tag_visible is False and door_price > 15:
        reasons.append("etiqueta de tamanho não visível nas fotos")

    # 3. Integridade, defeitos/desbotamento, género, coleções antigas e ano de fabrico
    if has_visible_defect_or_fade is True:
        reasons.append("defeito visível, desgaste ou desbotamento")
    if is_womenswear_suspected is True:
        reasons.append("peça de senhora mal categorizada ou suspeita")
    if ("massimo dutti" in brand_l) and raw_label and MASSIMO_WOMENS_LABEL_PATTERN.search(raw_label):
        audit["is_womenswear_suspected"] = True
        audit["is_womens_item"] = True
        reasons.append(f"etiqueta Massimo Dutti de senhora ({raw_label!r}; homem L usa MEX 40 / 185/104A)")
    if ("uniqlo" in brand_l) and care_label_code and UNIQLO_WOMENS_CARE_CODE_PATTERN.search(care_label_code):
        is_womenswear_suspected = True
        audit["is_womenswear_suspected"] = True
        audit["is_womens_item"] = True
        uniqlo_code_reason = (
            f"Possível peça de senhora pela codificação da etiqueta Uniqlo (care_label_code={care_label_code})"
        )
        reasons.append(uniqlo_code_reason)
        log.info("  [GATE Uniqlo] %s", uniqlo_code_reason)
    if production_year is not None:
        if production_year < 2020:
            is_old_collection = True
            audit["is_old_collection"] = True
            audit["is_vintage_label"] = True
    elif has_tommy_legacy_url:
        if not has_qr_code:
            is_old_collection = True
            audit["is_old_collection"] = True
            audit["is_vintage_label"] = True
    if TOMMY_KREUZLINGEN_PATTERN.search(" ".join((text_hay, age_markers_l, care_lit_l, care_text_hay.lower()))):
        is_old_collection = True
        audit["is_old_collection"] = True
        audit["is_vintage_label"] = True
        reasons.append("etiqueta antiga Tommy Tailored (Kreuzlingen/Suíça pré-2020)")
    if is_old_collection is True:
        reasons.append("coleção antiga/vintage")
    if production_year is not None and production_year < 2020:
        audit["is_old_collection"] = True
        audit["is_vintage_label"] = True
        reasons.append(f"ano de fabrico anterior a 2020 ({production_year})")

    # 4. Listas negras, tamanhos, padrões e roupa desportiva/sintética
    if is_polo_any:
        reasons.append("polo (lista negra)")
    if is_short_sleeve_shirt is True or (is_shirt and SHORT_SLEEVE_PATTERN.search(title_l)):
        reasons.append("camisa de manga curta")
    if collar_eu is not None and collar_eu not in (41, 42):
        reasons.append(f"colarinho na etiqueta fora de L ({collar_eu}; aceite apenas 41–42)")
    if lacoste_num is not None and lacoste_num != 5:
        reasons.append(f"numeração Lacoste na etiqueta fora de T5 (T{lacoste_num})")
    if category != "pants" and raw_label and BAD_RAW_LABEL_PATTERN.search(raw_label):
        reasons.append(f"tamanho na etiqueta incompatível com L ({raw_label!r})")
    if label_size_mismatch is True:
        reasons.append("tamanho na etiqueta incompatível com L masculino")
    if AMBIGUOUS_SIZE_PATTERN.search(size_hay):
        reasons.append("tamanho ambíguo (S/M, M/L, L/XL ou XL/XXL)")
    if is_shirt and BAD_COLLAR_PATTERN.search(title_l):
        reasons.append("colarinho no título fora do intervalo L (41–42)")
    if is_shirt:
        shirt_inch_err = check_shirt_inch_collar_sleeve_violation(
            " ".join(p for p in (title_l, size_l, desc_l, raw_label) if p)
        )
        if shirt_inch_err:
            reasons.append(shirt_inch_err)
    if is_lacoste and BAD_LACOSTE_SIZE_PATTERN.search(title_l):
        reasons.append("numeração Lacoste no título fora de T5")
    if any(k in title_l for k in VINTAGE_KEYWORDS):
        reasons.append("anúncio com descritor vintage/revendedor")
    if disallowed_pattern is True:
        reasons.append("padrão proibido/datado")
    if CUSTOM_SLIM_FIT_PATTERN.search(" ".join((size_hay, raw_label.lower(), care_lit_l))):
        reasons.append("corte Custom Slim Fit excluído (afunila na cintura)")
    elif care_text_hay:
        m_csf = CUSTOM_SLIM_FIT_PATTERN.search(care_text_hay)
        if m_csf and not _AI_SPORT_NEGATION_RE.search(care_text_hay[max(0, m_csf.start() - 40) : m_csf.start()]):
            reasons.append("corte Custom Slim Fit excluído (afunila na cintura)")
    if is_shirt and (
        SHIRT_FITTED_CUT_PATTERN.search(title_l)
        or SHIRT_FITTED_CUT_PATTERN.search(size_l)
        or SHIRT_FITTED_CUT_PATTERN.search(raw_label.lower())
        or SHIRT_FITTED_CUT_PATTERN.search(care_lit_l)
        or SHIRT_TAILORED_FITTED_DESC_PATTERN.search(desc_l)
    ):
        reasons.append("camisa de corte Fitted excluída (afunila na cintura)")
    if is_shirt and CHECK_SHIRT_PATTERN.search(title_l):
        reasons.append("camisa em xadrez miúdo/vichy")
    if is_shirt and STRIPED_SHIRT_PATTERN.search(title_l):
        reasons.append("camisa formal às riscas excluída")
    if "uniqlo" in brand_l and UT_PATTERN.search(title_l):
        reasons.append("linha gráfica Uniqlo UT (lista negra)")
    m_sport = SPORT_SYNTHETIC_PATTERN.search(text_hay)
    if m_sport:
        reasons.append(f"roupa desportiva/sintética excluída ({m_sport.group(0).strip()})")
    else:
        ai_sport_hit = find_sport_contradiction_in_ai_text(care_text_hay)
        if ai_sport_hit:
            reasons.append(f"contradição IA: peça identificada como desportiva/polar ({ai_sport_hit})")

    # 5. Sintéticos e validação rígida de tamanho em TODAS as calças (e sintéticos maioritários em tops)
    if category == "pants":
        if synthetic_pct is not None and synthetic_pct >= 30:
            reasons.append(f"calças com sintéticos >= 30% ({synthetic_pct}%)")
        elif _is_majority_synthetic_material(material):
            reasons.append(f"calças maioritariamente sintéticas ({material})")
        if pants_waist_w_equiv is not None and pants_waist_w_equiv not in (34, 35, 36):
            reasons.append(f"equivalência de cintura de calças fora de W34–W36 (W{pants_waist_w_equiv})")
        pants_size_err = check_pants_size_violation(
            title=title,
            size=size,
            label_size=pants_label_size or raw_label,
        )
        if pants_size_err:
            reasons.append(pants_size_err)
    elif category == "top":
        if (synthetic_pct is not None and synthetic_pct >= 50) or _is_majority_synthetic_material(material):
            pct_label = f"{synthetic_pct}%" if synthetic_pct is not None else material
            reasons.append(f"parte de cima maioritariamente sintética ({pct_label})")

    # 6. Medidas físicas por categoria
    if category == "top":
        if chest is not None and (chest < 53 or chest > 58):
            reasons.append(f"peito fora do intervalo ({chest:g} cm; alvo 53–58 cm)")
        if length is not None and (length < 69 or length > 80):
            reasons.append(f"comprimento fora do intervalo ({length:g} cm; alvo 69–80 cm)")
        if shoulder is not None and shoulder < 42:
            reasons.append(f"ombros estreitos ({shoulder:g} cm; mínimo 42 cm)")
    elif category == "outerwear":
        if chest is not None and (chest < 56 or chest > 63):
            reasons.append(f"peito exterior de casaco fora do intervalo ({chest:g} cm; alvo 56–63 cm)")
        if length is not None and length < 68:
            reasons.append(f"casaco curto para 1,86 m ({length:g} cm; mínimo 68 cm)")
    elif category == "pants":
        if is_uniqlo_letter_waist_pants and (outseam is None or outseam < 104):
            reasons.append(
                "Calças Uniqlo etiquetadas por letra com intervalo de cintura "
                "(risco elevado de modelo Ankle/curto ~100 cm) sem outseam >= 104 cm comprovado"
            )
        if outseam is not None and outseam < 104:
            reasons.append(f"comprimento lateral curto ({outseam:g} cm; mínimo 104 cm)")
        if thigh_flat is not None and thigh_flat < MIN_PANTS_THIGH_FLAT_CM:
            reasons.append(
                f"coxa demasiado estreita para perfil W34–W36 / 86 kg "
                f"({thigh_flat:g} cm; mínimo {MIN_PANTS_THIGH_FLAT_CM:g} cm)"
            )

    # 7. Aplicação dos resultados e travão anti-inflação de nota
    score = int(audit.get("score") or 5)
    cap_missing: list[str] = []
    if category == "pants":
        if outseam is None:
            cap_missing.append("sem outseam")
        if waist_flat is None:
            cap_missing.append("sem cintura plana")
        if is_slim_pants and thigh_flat is None:
            cap_missing.append("sem largura da coxa (Slim)")
    else:
        if chest is None:
            cap_missing.append("sem peito")
        if length is None:
            cap_missing.append("sem comprimento")
    if not care_ok:
        cap_missing.append("etiqueta composição ilegível/ausente")
    if has_full_back is not True:
        cap_missing.append("sem foto completa das costas")

    score_capped = False
    if cap_missing and score > 7:
        score = 7
        score_capped = True

    if reasons:
        unique_reasons = list(dict.fromkeys(reasons))
        audit["approved"] = False
        audit["score"] = min(score, 5)
        gate_msg = "Rejeitado por regras automáticas: " + "; ".join(unique_reasons) + "."
        existing_fit = str(audit.get("fit_note") or "").strip()
        audit["fit_note"] = f"{gate_msg} {existing_fit}".strip()[:300]
        audit["audit_gate_triggered"] = True
        audit["audit_gate_reasons"] = unique_reasons
        audit["score_cap_reasons"] = []
    else:
        audit["score"] = score
        audit["approved"] = bool(audit.get("approved")) and score >= 7
        audit["audit_gate_triggered"] = False
        audit["audit_gate_reasons"] = []
        audit["score_cap_reasons"] = cap_missing if score_capped else []
        fit_notes_to_add: list[str] = []
        existing_fit = str(audit.get("fit_note") or "").strip()
        existing_fit_l = existing_fit.lower()

        if category == "pants" and (waist_flat is None or thigh_flat is None or outseam is None):
            pants_missing_parts: list[str] = []
            if "cintura" not in existing_fit_l and "waist" not in existing_fit_l:
                pants_missing_parts.append("cintura plana (~44–45 cm em repouso)")
            if "coxa" not in existing_fit_l and "thigh" not in existing_fit_l:
                pants_missing_parts.append("largura plana da coxa logo abaixo do gancho (>= 31 cm)")
            if "outseam" not in existing_fit_l and "comprimento lateral" not in existing_fit_l:
                pants_missing_parts.append("outseam (>= 104 cm)")
            if pants_missing_parts:
                if len(pants_missing_parts) == 1:
                    req_txt = pants_missing_parts[0]
                elif len(pants_missing_parts) == 2:
                    req_txt = f"{pants_missing_parts[0]} e {pants_missing_parts[1]}"
                else:
                    req_txt = f"{pants_missing_parts[0]}, {pants_missing_parts[1]} e {pants_missing_parts[2]}"
                fit_notes_to_add.append(f"Confirmar {req_txt}.")

        missing_care_warn = (not care_ok) and not (
            "etiqueta" in existing_fit_l
            and ("composição" in existing_fit_l or "composicao" in existing_fit_l)
            and ("código" in existing_fit_l or "codigo" in existing_fit_l)
        )
        if missing_care_warn:
            fit_notes_to_add.append(
                "Pedir fotografia da etiqueta interior de composição/código ao vendedor antes de comprar."
            )

        if fit_notes_to_add:
            extra_warn = " ".join(fit_notes_to_add)
            if existing_fit:
                max_prefix = max(0, 300 - len(extra_warn) - 1)
                audit["fit_note"] = f"{existing_fit[:max_prefix].rstrip()} {extra_warn}".strip()
            else:
                audit["fit_note"] = extra_warn[:300]
            if "action_measures" in audit:
                audit["action_measures"] = audit["fit_note"]

    return audit


def build_item_audit_prompt(watch: dict[str, Any], item: dict[str, Any], num_photos: int) -> str:
    price = float(item["price"])
    landed = calculate_landed_cost(price)
    desc_text = (item.get("description") or "").strip() or "(sem descrição disponível no anúncio)"
    total_found = int(item.get("total_photos_found") or num_photos)
    if total_found > num_photos and num_photos >= 3:
        h_cnt, t_cnt = _balanced_head_tail_split(num_photos)
        photos_detail = (
            f"{num_photos}/{total_found} no anúncio "
            f"({h_cnt} primeiras + {t_cnt} últimas, incluindo costas, etiquetas e fita métrica)"
        )
    elif total_found > num_photos:
        photos_detail = f"{num_photos}/{total_found} no anúncio"
    else:
        photos_detail = f"{num_photos}/{total_found} (todas as fotos do anúncio)" if num_photos > 1 else "1/1"

    native_meas = format_vinted_measurements_label(
        str(item.get("measurements") or ""),
        item.get("measurement_width_cm"),
        item.get("measurement_length_cm"),
    )
    meas_line = f"- Medidas nativas Vinted: {native_meas}\n" if native_meas else ""
    return (
        "Audita este anúncio da Vinted seguindo rigorosamente todas as regras do sistema.\n\n"
        f"- Título: {item['title']}\n"
        f"- Marca: {item.get('brand') or '(não indicada)'}\n"
        f"- Tamanho anunciado: {item.get('size') or '(não indicado)'}\n"
        f"{meas_line}"
        f"- Preço total estimado à porta (c/ proteção + portes): ~{landed:.2f} €\n"
        f"- Fotos enviadas: {photos_detail}\n"
        f"- Descrição:\n{desc_text}\n\n"
        "Devolve apenas o JSON obrigatório."
    )


def _format_audit(
    parsed: dict[str, Any],
    source: str,
    used_vision: bool,
    photos_analyzed: int = 0,
    door_price: float = 0.0,
    brand: str = "",
    title: str = "",
    default_item_type: str = "top",
    photo_count: int | None = None,
    photos_total: int | None = None,
    description: str = "",
    size: str = "",
    native_width_cm: float | None = None,
    native_length_cm: float | None = None,
) -> dict[str, Any]:
    try:
        score = max(1, min(10, int(parsed.get("score") or 1)))
    except (ValueError, TypeError):
        score = 1

    approved = bool(parsed.get("approved"))

    if not used_vision or photos_analyzed <= 0:
        score = min(score, 5)
        approved = False
    if score < 7:
        approved = False

    material_confirmed = str(parsed.get("material_confirmed") or "").strip()[:80]
    summary_val = str(parsed.get("summary") or "").strip()[:320]
    action_measures_val = str(parsed.get("action_measures") or "").strip()[:240]
    verdict = str(parsed.get("verdict") or summary_val).strip()[:320]
    fit_note = str(parsed.get("fit_note") or action_measures_val).strip()[:240]
    styling_note = str(parsed.get("styling_note") or "").strip()[:200]
    raw_cat = parsed.get("category") if parsed.get("category") is not None else parsed.get("item_type")
    shoulder_val = _parse_opt_cm(
        parsed.get("shoulder_cm") if parsed.get("shoulder_cm") is not None else parsed.get("shoulders_cm")
    )
    has_front_val = _parse_opt_bool(
        parsed.get("has_full_front")
        if "has_full_front" in parsed
        else parsed.get("full_front_photo_visible")
    )
    has_back_val = _parse_opt_bool(
        parsed.get("has_full_back")
        if "has_full_back" in parsed
        else parsed.get("back_photo_visible")
    )
    has_collar_val = _parse_opt_bool(parsed.get("has_collar_label"))
    has_care_val = _parse_opt_bool(
        parsed.get("has_readable_care_label")
        if "has_readable_care_label" in parsed
        else parsed.get("care_tag_readable")
    )
    raw_comp_parsed = parsed.get("composition_text")
    comp_text_val = (
        str(raw_comp_parsed).strip()[:200]
        if raw_comp_parsed is not None
        and str(raw_comp_parsed).strip().lower() not in ("", "null", "none", "n/a", "na", "-")
        else None
    )
    is_old_val = _parse_opt_bool(
        parsed.get("is_old_collection")
        if "is_old_collection" in parsed
        else parsed.get("is_vintage_label")
    )
    is_womens_val = _parse_opt_bool(
        parsed.get("is_womenswear_suspected")
        if "is_womenswear_suspected" in parsed
        else parsed.get("is_womens_item")
    )

    audit = {
        "care_label_literal": str(parsed.get("care_label_literal") or "").strip()[:200],
        "composition_text": comp_text_val,
        "care_label_code": (
            str(parsed.get("care_label_code")).strip()[:64]
            if parsed.get("care_label_code") is not None
            and str(parsed.get("care_label_code")).strip().lower() not in ("", "null", "none", "n/a", "na", "-")
            else None
        ),
        "tape_reading_evidence": str(parsed.get("tape_reading_evidence") or "").strip()[:200],
        "defect_check": str(parsed.get("defect_check") or "").strip()[:220],
        "age_markers_found": str(parsed.get("age_markers_found") or "").strip()[:160],
        "approved": approved,
        "score": score,
        "category": str(raw_cat or "").strip().lower(),
        "item_type": str(raw_cat or "").strip().lower(),
        "material_confirmed": material_confirmed,
        "synthetic_pct": _to_int(parsed.get("synthetic_pct")),
        "size_tag_visible": _parse_opt_bool(parsed.get("size_tag_visible")),
        "label_size_raw": (
            str(parsed.get("label_size_raw")).strip()[:40]
            if parsed.get("label_size_raw") is not None
            else None
        ),
        "collar_size_eu": _to_int(parsed.get("collar_size_eu")),
        "lacoste_size_num": _to_int(parsed.get("lacoste_size_num")),
        "pants_label_size": (
            str(parsed.get("pants_label_size")).strip()[:40]
            if parsed.get("pants_label_size") is not None
            else None
        ),
        "pants_waist_w_equiv": _to_int(parsed.get("pants_waist_w_equiv")),
        "label_size_mismatch": _parse_opt_bool(parsed.get("label_size_mismatch")),
        "has_collar_label": has_collar_val,
        "has_readable_care_label": has_care_val,
        "care_tag_readable": has_care_val,
        "has_full_front": has_front_val,
        "full_front_photo_visible": has_front_val,
        "has_full_back": has_back_val,
        "back_photo_visible": has_back_val,
        "has_qr_code": _parse_opt_bool(parsed.get("has_qr_code")),
        "has_tommy_legacy_url": _parse_opt_bool(parsed.get("has_tommy_legacy_url")),
        "is_uniqlo_letter_waist_pants": _parse_opt_bool(parsed.get("is_uniqlo_letter_waist_pants")),
        "production_year": _parse_production_year(parsed.get("production_year")),
        "is_old_collection": is_old_val,
        "is_vintage_label": is_old_val,
        "has_visible_defect_or_fade": _parse_opt_bool(parsed.get("has_visible_defect_or_fade")),
        "is_womenswear_suspected": is_womens_val,
        "is_womens_item": is_womens_val,
        "is_polo": _parse_opt_bool(parsed.get("is_polo")),
        "is_short_sleeve_shirt": _parse_opt_bool(parsed.get("is_short_sleeve_shirt")),
        "disallowed_pattern": _parse_opt_bool(parsed.get("disallowed_pattern")),
        "has_measurements": _parse_opt_bool(parsed.get("has_measurements")),
        "chest_cm": _parse_opt_cm(parsed.get("chest_cm")),
        "length_cm": _parse_opt_cm(parsed.get("length_cm")),
        "shoulder_cm": shoulder_val,
        "shoulders_cm": shoulder_val,
        "outseam_cm": _parse_opt_cm(parsed.get("outseam_cm")),
        "waist_flat_cm": _parse_opt_cm(parsed.get("waist_flat_cm")),
        "thigh_flat_cm": _parse_opt_cm(parsed.get("thigh_flat_cm")),
        "verdict": verdict,
        "fit_note": fit_note,
        "styling_note": styling_note,
        "source": source,
        "used_vision": used_vision,
        "photos_analyzed": photos_analyzed,
        "photos_total": photos_total if photos_total is not None else photos_analyzed,
    }
    if "summary" in parsed:
        audit["summary"] = summary_val
    if "action_measures" in parsed:
        audit["action_measures"] = action_measures_val
    return apply_audit_gates(
        audit,
        door_price=door_price,
        brand=brand,
        title=title,
        default_item_type=default_item_type,
        photo_count=(photo_count if photo_count is not None else photos_analyzed),
        description=description,
        size=size,
        native_width_cm=native_width_cm,
        native_length_cm=native_length_cm,
    )


def _empty_rejected_audit(
    default_item_type: str,
    score: int,
    verdict: str,
    fit_note: str,
    source: str,
) -> dict[str, Any]:
    cat = _normalize_category(default_item_type)
    return {
        "care_label_literal": "",
        "composition_text": None,
        "care_label_code": None,
        "tape_reading_evidence": "",
        "defect_check": "",
        "age_markers_found": "",
        "approved": False,
        "score": score,
        "category": cat,
        "item_type": cat,
        "material_confirmed": "não visível",
        "synthetic_pct": None,
        "size_tag_visible": False,
        "label_size_raw": None,
        "collar_size_eu": None,
        "lacoste_size_num": None,
        "pants_label_size": None,
        "pants_waist_w_equiv": None,
        "label_size_mismatch": False,
        "has_collar_label": False,
        "has_readable_care_label": False,
        "care_tag_readable": False,
        "has_full_front": False,
        "full_front_photo_visible": False,
        "has_full_back": False,
        "back_photo_visible": False,
        "has_qr_code": False,
        "has_tommy_legacy_url": False,
        "is_uniqlo_letter_waist_pants": False,
        "production_year": None,
        "is_old_collection": False,
        "is_vintage_label": False,
        "has_visible_defect_or_fade": False,
        "is_womenswear_suspected": False,
        "is_womens_item": False,
        "is_polo": False,
        "is_short_sleeve_shirt": False,
        "disallowed_pattern": False,
        "has_measurements": False,
        "chest_cm": None,
        "length_cm": None,
        "shoulder_cm": None,
        "shoulders_cm": None,
        "outseam_cm": None,
        "waist_flat_cm": None,
        "thigh_flat_cm": None,
        "verdict": verdict,
        "fit_note": fit_note,
        "styling_note": "",
        "source": source,
        "used_vision": False,
        "photos_analyzed": 0,
        "photos_total": 0,
        "audit_gate_triggered": False,
        "audit_gate_reasons": [],
        "score_cap_reasons": [],
        "stage1_model": source,
        "stage1_score": score,
        "stage2_model": None,
        "stage2_status": "skipped_rejected",
    }


def _get_shared_ai_client() -> MultiProviderAIClient:
    global _SHARED_AI_CLIENT
    if _SHARED_AI_CLIENT is None:
        _SHARED_AI_CLIENT = MultiProviderAIClient(
            config=VINTED_AI_CONFIG,
            api_keys={
                "gemini": GEMINI_API_KEY,
                "groq": GROQ_API_KEY,
                "openrouter": OPENROUTER_API_KEY,
                "sambanova": SAMBANOVA_API_KEY,
                "nvidia": NVIDIA_API_KEY,
                "requesty": REQUESTY_API_KEY,
            },
            quota_tracker=QUOTA,
            demote_after_5xx=GEMINI_DEMOTE_AFTER_5XX,
        )
    else:
        _SHARED_AI_CLIENT.quota = QUOTA
    return _SHARED_AI_CLIENT


def _get_stage2_pipeline() -> TwoStageAuditPipeline:
    global _STAGE2_PIPELINE
    if _STAGE2_PIPELINE is None:
        _STAGE2_PIPELINE = TwoStageAuditPipeline(
            max_stage2_per_run=MAX_STAGE2_VERIFICATIONS_PER_RUN,
            stage2_enabled=STAGE2_VERIFIER_ENABLED,
            min_stage1_score=MIN_AI_SCORE,
        )
    return _STAGE2_PIPELINE


def build_stage2_adversarial_prompt(
    watch: dict[str, Any],
    item: dict[str, Any],
    stage1_audit: dict[str, Any],
    num_photos: int,
) -> str:
    base = build_item_audit_prompt(watch, item, num_photos)
    s1_summary = {
        "stage1_model": stage1_audit.get("stage1_model") or stage1_audit.get("source"),
        "stage1_score": stage1_audit.get("score"),
        "category": stage1_audit.get("category"),
        "material_confirmed": stage1_audit.get("material_confirmed"),
        "care_label_literal": stage1_audit.get("care_label_literal"),
        "composition_text": stage1_audit.get("composition_text"),
        "has_collar_label": stage1_audit.get("has_collar_label"),
        "care_label_code": stage1_audit.get("care_label_code"),
        "tape_reading_evidence": stage1_audit.get("tape_reading_evidence"),
        "chest_cm": stage1_audit.get("chest_cm"),
        "length_cm": stage1_audit.get("length_cm"),
        "shoulder_cm": stage1_audit.get("shoulder_cm"),
        "outseam_cm": stage1_audit.get("outseam_cm"),
        "waist_flat_cm": stage1_audit.get("waist_flat_cm"),
        "thigh_flat_cm": stage1_audit.get("thigh_flat_cm"),
        "has_qr_code": stage1_audit.get("has_qr_code"),
        "has_tommy_legacy_url": stage1_audit.get("has_tommy_legacy_url"),
        "is_uniqlo_letter_waist_pants": stage1_audit.get("is_uniqlo_letter_waist_pants"),
        "production_year": stage1_audit.get("production_year"),
        "age_markers_found": stage1_audit.get("age_markers_found"),
        "verdict": stage1_audit.get("verdict"),
    }
    return (
        f"{base}\n\n"
        f"=== PRÉ-APROVAÇÃO DA FASE 1 (TENTA REFUTAR EM ALTA RESOLUÇÃO {STAGE2_IMAGE_MAX_DIM}px) ===\n"
        f"{json.dumps(s1_summary, ensure_ascii=False)}\n\n"
        "Reinspeciona cuidadosamente as fotos em alta resolução (fita métrica no bordo físico do tecido, "
        "etiqueta interior literal, marcadores de coleção antiga e desgaste em tecido escuro) e devolve o JSON final."
    )


def run_stage2_verification(
    watch: dict[str, Any],
    item: dict[str, Any],
    stage1_audit: dict[str, Any],
    stage2_photos: list[bytes],
    door_price: float,
    brand: str,
    title: str,
    description: str,
    size: str,
    photos_total: int,
) -> dict[str, Any] | None:
    """Executa a Fase 2 (Juiz Sénior / Advogado do Diabo) com configuração de visão dedicada (VINTED_AI_CONFIG)."""
    if not stage2_photos:
        return None
    client = _get_shared_ai_client()
    verifier_pool = client.build_verifier_pool(require_vision=True)
    if not verifier_pool:
        return None

    cat = str(stage1_audit.get("category") or _infer_item_type(item))
    sys_prompt = build_vinted_system_prompt(brand=brand, title=title, category=cat, stage=2)
    user_prompt = build_stage2_adversarial_prompt(watch, item, stage1_audit, len(stage2_photos))
    thinking_lvl = VINTED_AI_CONFIG.get("verifier_thinking_level") or None

    parsed, model_label, n_sent = client.invoke_json_pool(
        model_specs=verifier_pool,
        system_prompt=sys_prompt,
        user_prompt=user_prompt,
        photos_bytes=stage2_photos,
        temperature=AI_TEMPERATURE,
        thinking_level=thinking_lvl,
        max_photos_gemini=MAX_AUDIT_PHOTOS,
        max_photos_other=min(MAX_AUDIT_PHOTOS, 5),
    )
    if not isinstance(parsed, dict) or "approved" not in parsed:
        return None

    res = _format_audit(
        parsed,
        source=model_label,
        used_vision=True,
        photos_analyzed=n_sent,
        door_price=door_price,
        brand=brand,
        title=title,
        default_item_type=cat,
        photo_count=len(stage2_photos),
        photos_total=photos_total,
        description=description,
        size=size,
        native_width_cm=item.get("measurement_width_cm"),
        native_length_cm=item.get("measurement_length_cm"),
    )
    res["stage2_model"] = model_label
    return res


def audit_deal_with_ai(
    watch: dict[str, Any],
    item: dict[str, Any],
    photos_bytes: list[bytes],
    raw_photos_cache: dict[str, bytes] | None = None,
    pipeline: TwoStageAuditPipeline | None = None,
) -> dict[str, Any]:
    default_item_type = _infer_item_type(item)
    if not photos_bytes:
        return _empty_rejected_audit(
            default_item_type=default_item_type,
            score=4,
            verdict="Evidência insuficiente: não foi possível descarregar a fotografia do anúncio para auditoria visual.",
            fit_note="Rejeitado automaticamente — foto obrigatória para validar estado e corte.",
            source="regras",
        )

    user_prompt = build_item_audit_prompt(watch, item, len(photos_bytes))
    door_price = calculate_landed_cost(float(item.get("price") or 0.0))
    brand = str(item.get("brand") or watch.get("name") or "")
    title = str(item.get("title") or "")
    description = str(item.get("description") or "")
    size = str(item.get("size") or "")
    photos_total = int(item.get("total_photos_found") or len(photos_bytes))
    stage1_sys_prompt = (
        build_vinted_system_prompt(brand=brand, title=title, category=default_item_type, stage=1)
        if USE_MODULAR_PROMPTS
        else AUDITOR_SYSTEM_PROMPT
    )

    def _run_stage1() -> dict[str, Any]:
        if GEMINI_API_KEY:
            try:
                raw, used_vis, n_sent = call_gemini(user_prompt, photos_bytes, system_prompt=stage1_sys_prompt)
                parsed = extract_json_payload(raw)
                if isinstance(parsed, dict) and "approved" in parsed:
                    out = _format_audit(
                        parsed,
                        "gemini",
                        used_vis,
                        photos_analyzed=n_sent,
                        door_price=door_price,
                        brand=brand,
                        title=title,
                        default_item_type=default_item_type,
                        photo_count=len(photos_bytes),
                        photos_total=photos_total,
                        description=description,
                        size=size,
                        native_width_cm=item.get("measurement_width_cm"),
                        native_length_cm=item.get("measurement_length_cm"),
                    )
                    out["stage1_model"] = _LAST_AI_MODEL_USED or "gemini"
                    return out
            except Exception as exc:
                log.warning("IA 'gemini' falhou em #%s: %s", item["vinted_id"], sanitize_log_text(exc))

        if GROQ_API_KEY and AI_GROQ_MODEL and not _GROQ_VISION_UNAVAILABLE:
            try:
                raw, used_vis, n_sent = call_groq_vision(user_prompt, photos_bytes, system_prompt=stage1_sys_prompt)
                parsed = extract_json_payload(raw)
                if isinstance(parsed, dict) and "approved" in parsed:
                    out = _format_audit(
                        parsed,
                        "groq",
                        used_vis,
                        photos_analyzed=n_sent,
                        door_price=door_price,
                        brand=brand,
                        title=title,
                        default_item_type=default_item_type,
                        photo_count=len(photos_bytes),
                        photos_total=photos_total,
                        description=description,
                        size=size,
                        native_width_cm=item.get("measurement_width_cm"),
                        native_length_cm=item.get("measurement_length_cm"),
                    )
                    out["stage1_model"] = _LAST_AI_MODEL_USED or "groq"
                    return out
            except Exception as exc:
                log.warning("IA 'groq' (visão) falhou em #%s: %s", item["vinted_id"], sanitize_log_text(exc))

        if REQUESTY_API_KEY and not _REQUESTY_EXHAUSTED:
            try:
                raw, used_vis, n_sent = call_requesty_vision(user_prompt, photos_bytes, system_prompt=stage1_sys_prompt)
                parsed = extract_json_payload(raw)
                if isinstance(parsed, dict) and "approved" in parsed:
                    out = _format_audit(
                        parsed,
                        "requesty",
                        used_vis,
                        photos_analyzed=n_sent,
                        door_price=door_price,
                        brand=brand,
                        title=title,
                        default_item_type=default_item_type,
                        photo_count=len(photos_bytes),
                        photos_total=photos_total,
                        description=description,
                        size=size,
                        native_width_cm=item.get("measurement_width_cm"),
                        native_length_cm=item.get("measurement_length_cm"),
                    )
                    out["stage1_model"] = _LAST_AI_MODEL_USED or "requesty"
                    return out
            except Exception as exc:
                log.warning("IA 'requesty' (visão) falhou em #%s: %s", item["vinted_id"], sanitize_log_text(exc))

        if OPENROUTER_API_KEY:
            try:
                raw, used_vis, n_sent = call_openrouter_vision(user_prompt, photos_bytes, system_prompt=stage1_sys_prompt)
                parsed = extract_json_payload(raw)
                if isinstance(parsed, dict) and "approved" in parsed:
                    out = _format_audit(
                        parsed,
                        "openrouter",
                        used_vis,
                        photos_analyzed=n_sent,
                        door_price=door_price,
                        brand=brand,
                        title=title,
                        default_item_type=default_item_type,
                        photo_count=len(photos_bytes),
                        photos_total=photos_total,
                        description=description,
                        size=size,
                        native_width_cm=item.get("measurement_width_cm"),
                        native_length_cm=item.get("measurement_length_cm"),
                    )
                    out["stage1_model"] = _LAST_AI_MODEL_USED or "openrouter"
                    return out
            except Exception as exc:
                log.warning("IA 'openrouter' (visão) falhou em #%s: %s", item["vinted_id"], sanitize_log_text(exc))

        return _empty_rejected_audit(
            default_item_type=default_item_type,
            score=5,
            verdict="Sem auditoria visual disponível (todos os modelos de visão falharam nesta tentativa).",
            fit_note="Rejeitado por evidência insuficiente — não aprovar sem validação visual da foto.",
            source="fallback",
        )

    def _run_stage2(s1_audit: dict[str, Any]) -> dict[str, Any] | None:
        hi_res_photos = build_stage2_highres_photos(
            item,
            raw_cache_by_url=raw_photos_cache,
            fallback_photos=photos_bytes,
        )
        return run_stage2_verification(
            watch=watch,
            item=item,
            stage1_audit=s1_audit,
            stage2_photos=hi_res_photos,
            door_price=door_price,
            brand=brand,
            title=title,
            description=description,
            size=size,
            photos_total=photos_total,
        )

    pipe = pipeline if pipeline is not None else _get_stage2_pipeline()
    return pipe.run(stage1_fn=_run_stage1, stage2_fn=_run_stage2)


# =============================================================================
# 7. RANKING GLOBAL, ROTAÇÃO JUSTA E ORQUESTRAÇÃO
# =============================================================================
_GENERIC_REPOST_TOKENS = frozenset(
    {
        "pull", "pullover", "sweater", "sueter", "jersey", "camisola", "malha", "maglione", "maglia", "trui",
        "camisa", "chemise", "camicia", "shirt", "overhemd", "hemd",
        "t", "tshirt", "tee", "camiseta", "maglietta", "herenshirt",
        "sweat", "sweatshirt", "sudadera", "felpa", "hoodie",
        "casaco", "veste", "vest", "jacket", "coat", "chaqueta", "cazadora", "blouson", "giacca", "giubbotto",
        "blazer", "doudoune", "parka", "bomber", "gilet", "colete", "cardigan", "sobrecamisa", "overshirt",
        "calcas", "calca", "pantalon", "pantalones", "pantaloni", "trousers", "pants", "chino", "chinos", "jeans", "jean",
        "polo", "haut", "top",
        "homme", "homem", "uomo", "hombre", "man", "men", "heren", "masculino", "male",
        "taille", "tamanho", "taglia", "talla", "size", "maat", "tg",
        "l", "m", "xl", "t5", "fr", "us", "eu", "it", "pt", "es", "5", "41", "42", "44", "46", "34", "35", "36",
        "de", "da", "do", "das", "dos", "en", "et", "a", "e", "o", "em", "com", "para", "por", "con", "di", "del",
        "new", "novo", "nova", "neuf", "neuve", "nuovo", "nuevo", "original",
    }
)


def _norm_ascii_tokens(text: str) -> list[str]:
    nfd = unicodedata.normalize("NFKD", str(text or ""))
    plain = "".join(ch for ch in nfd if not unicodedata.combining(ch)).lower()
    return re.findall(r"[a-z0-9]+", plain)


def build_repost_signature(
    item: dict[str, Any],
    include_description: bool = False,
) -> str | None:
    """
    Gera assinatura normalizada para detetar republicações idênticas na Vinted (novo vinted_id):
    - No catálogo (`include_description=False`), exige pelo menos 1 termo distintivo além da marca
      e do tipo genérico de peça (ex.: 'Casaco Sacoor Azul' -> 'azul'), evitando falsos bloqueios
      em títulos vagos como 'Pull Ralph Lauren'.
    - Pós-detalhe (`include_description=True`), inclui hash da descrição normalizada quando presente,
      cobrindo também títulos genéricos com a mesma descrição.
    """
    brand_toks = _norm_ascii_tokens(str(item.get("brand") or ""))
    title_toks = _norm_ascii_tokens(str(item.get("title") or ""))
    if not title_toks:
        return None
    size_toks = _norm_ascii_tokens(str(item.get("size") or ""))
    norm_brand = " ".join(brand_toks)
    norm_title = " ".join(title_toks)
    norm_size = " ".join(size_toks)

    if include_description:
        desc_toks = _norm_ascii_tokens(str(item.get("description") or ""))
        if len(" ".join(desc_toks)) < 12:
            return None
        desc_hash = hashlib.sha1(" ".join(desc_toks[:80]).encode("utf-8")).hexdigest()[:12]
        return f"det:{norm_brand}|{norm_title}|{norm_size}|{desc_hash}"

    brand_set = set(brand_toks)
    distinguishing = [
        t for t in title_toks
        if t not in brand_set and t not in _GENERIC_REPOST_TOKENS and len(t) >= 2
    ]
    if not distinguishing:
        return None
    return f"cat:{norm_brand}|{norm_title}|{norm_size}"


def record_repost_signature(
    seen: dict[str, dict[str, Any]],
    item: dict[str, Any],
    price: float,
    vid: str,
    include_description: bool = False,
) -> None:
    if REPOST_DEDUP_DAYS <= 0:
        return
    sig = build_repost_signature(item, include_description=include_description)
    if not sig:
        return
    meta = seen.get("_meta") if isinstance(seen.get("_meta"), dict) else {}
    sigs = meta.get("recent_sigs") if isinstance(meta.get("recent_sigs"), dict) else {}
    sigs[sig] = {
        "ts": iso_now(),
        "price": round(float(price), 2),
        "vid": str(vid),
    }
    meta["recent_sigs"] = sigs
    meta["updated_at"] = iso_now()
    seen["_meta"] = meta


def is_recent_repost(
    seen: dict[str, dict[str, Any]],
    item: dict[str, Any],
    price: float,
    include_description: bool = False,
    now_dt: datetime | None = None,
) -> tuple[bool, str]:
    if IGNORE_SEEN or REPOST_DEDUP_DAYS <= 0:
        return False, ""
    sig = build_repost_signature(item, include_description=include_description)
    if not sig:
        return False, ""
    meta = seen.get("_meta") if isinstance(seen.get("_meta"), dict) else {}
    sigs = meta.get("recent_sigs") if isinstance(meta.get("recent_sigs"), dict) else {}
    rec = sigs.get(sig)
    if not isinstance(rec, dict):
        return False, ""
    prev_vid = str(rec.get("vid") or "")
    cur_vid = str(item.get("vinted_id") or "")
    if prev_vid and cur_vid and prev_vid == cur_vid:
        return False, ""
    ts_raw = str(rec.get("ts") or "").strip()
    try:
        ts_dt = datetime.fromisoformat(ts_raw.replace("Z", "+00:00"))
        if ts_dt.tzinfo is None:
            ts_dt = ts_dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return False, ""
    now_ref = now_dt or datetime.now(timezone.utc)
    if (now_ref - ts_dt) > timedelta(days=REPOST_DEDUP_DAYS):
        return False, ""
    prev_price = float(rec.get("price") or 0.0)
    if prev_price > 0 and price <= prev_price * (1.0 - RE_ALERT_PRICE_DROP_RATIO):
        return False, ""
    return True, f"republicação recente de #{prev_vid or '?'} ({prev_price:.2f} €)"


def should_evaluate_item(
    vid: str,
    price: float,
    seen: dict[str, dict[str, Any]],
    item: dict[str, Any] | None = None,
) -> bool:
    if IGNORE_SEEN:
        return True
    if vid in seen:
        prev_price = float(seen[vid].get("price") or 0)
        if prev_price > 0 and price <= prev_price * (1.0 - RE_ALERT_PRICE_DROP_RATIO):
            log.info("Queda relevante de preço em #%s: %.2f € -> %.2f €", vid, prev_price, price)
            return True
        return False
    if item is not None:
        is_rep, rep_reason = is_recent_repost(seen, item, price, include_description=False)
        if is_rep:
            log.info("  [SKIP republicação] #%s (%s): %s", vid, str(item.get("title") or "")[:35], rep_reason)
            return False
    return True


def rank_approved_deals(approved_pool: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(
        approved_pool,
        key=lambda d: (
            int(d["audit"]["score"]),
            round(float(d["discount_pct"]), 4),
            -calculate_landed_cost(float(d["item"]["price"])),
        ),
        reverse=True,
    )


def select_winning_deals(
    ranked: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """
    Seleciona até MAX_ALERTS_PER_RUN achados:
    - O 1.º classificado passa com score >= MIN_AI_SCORE (7/10).
    - Do 2.º em diante, só entra se tiver score >= EXTRA_ALERT_MIN_SCORE (8/10),
      garantindo múltiplos alertas apenas quando os achados são realmente fortes.
    """
    winners: list[dict[str, Any]] = []
    discarded: list[dict[str, Any]] = []
    for deal in ranked:
        score = int(deal["audit"]["score"])
        if len(winners) == 0 and MAX_ALERTS_PER_RUN >= 1 and score >= MIN_AI_SCORE:
            winners.append(deal)
        elif len(winners) < MAX_ALERTS_PER_RUN and score >= EXTRA_ALERT_MIN_SCORE:
            winners.append(deal)
        else:
            discarded.append(deal)
    return winners, discarded


def drain_round_robin_audit_queues(
    watch_queues: list[dict[str, Any]],
    evaluate_fn: Any,
    max_per_watch: int = MAX_AI_AUDITS_PER_WATCH,
    max_global: int = MAX_AI_AUDITS_PER_RUN,
) -> int:
    """
    Consome candidatos em fila global round-robin com teto `max_per_watch` (default: 4)
    por pesquisa e teto global `max_global` (default: 18).
    Em modo Direto evita prender marcas a `18 // 9 = 2`, permitindo que marcas com mais
    novidades consumam as auditorias deixadas livres por marcas sem candidatos.
    `evaluate_fn(watch, item)` devolve True se consumiu 1 auditoria IA, False se houve skip pré-IA.
    """
    total_audits = 0
    queues_state = [
        {
            "watch": wq["watch"],
            "candidates": list(wq.get("candidates") or []),
            "idx": 0,
            "audits_used": 0,
        }
        for wq in watch_queues
    ]

    while total_audits < max_global:
        progressed = False
        for entry in queues_state:
            if total_audits >= max_global:
                break
            if entry["audits_used"] >= max_per_watch:
                continue
            cands = entry["candidates"]
            while (
                entry["idx"] < len(cands)
                and entry["audits_used"] < max_per_watch
                and total_audits < max_global
            ):
                item = cands[entry["idx"]]
                entry["idx"] += 1
                if bool(evaluate_fn(entry["watch"], item)):
                    entry["audits_used"] += 1
                    total_audits += 1
                    progressed = True
                    break  # 1 auditoria IA por pesquisa em cada ronda
        if not progressed:
            break
    return total_audits


def main() -> None:
    global QUOTA, FEEDBACK_STORE, _STAGE2_PIPELINE
    file_log_handler = setup_daily_file_logger()
    QUOTA = QuotaTracker(
        script_name="vinted_deals",
        apify_token=APIFY_TOKEN,
        dry_run=DRY_RUN,
    )
    FEEDBACK_STORE = FeedbackStore(FEEDBACK_FILE)
    _STAGE2_PIPELINE = TwoStageAuditPipeline(
        max_stage2_per_run=MAX_STAGE2_VERIFICATIONS_PER_RUN,
        stage2_enabled=STAGE2_VERIFIER_ENABLED,
        min_stage1_score=MIN_AI_SCORE,
    )

    watches = load_watches()
    seen = load_seen()
    total_w = len(watches)
    start_cursor = get_watch_cursor(seen, total_w)
    ordered_indices = [(start_cursor + offset) % total_w for offset in range(total_w)]

    active_free_proxies = [
        name
        for name, key in (
            ("ZenRows", ZENROWS_API_KEY),
            ("ScrapingAnt", SCRAPINGANT_API_KEY),
            ("Scrape.do", SCRAPEDO_API_KEY),
        )
        if key
    ]

    ai_audits_used = 0
    free_proxy_calls_this_run = 0
    apify_calls_this_run = 0
    total_scraped = 0
    watches_processed = 0
    approved_pool: list[dict[str, Any]] = []
    watch_queues: list[dict[str, Any]] = []

    log.info(
        "Modo: %s | Marcas/corrida (fallback): %d | Auditorias IA: até %d/marca (fila global %d) | Proxies gratuitos: %s (teto/dia: %d, hoje: %d) | Tokens Apify: %d (teto/dia: %d, hoje: %d) | Cursor: %d/%d",
        SCRAPER_MODE,
        MAX_WATCHES_PER_RUN,
        MAX_AI_AUDITS_PER_WATCH,
        MAX_AI_AUDITS_PER_RUN,
        ", ".join(active_free_proxies) if active_free_proxies else "nenhum",
        MAX_FREE_PROXY_CALLS_PER_DAY,
        get_today_free_proxy_calls(seen),
        len(APIFY_TOKENS),
        MAX_APIFY_DEALS_CALLS_PER_DAY,
        QUOTA.get_today_apify_calls("vinted_deals"),
        start_cursor + 1,
        total_w,
    )

    # Fase 1: recolha das pesquisas e filtragem determinística a $0
    for w_idx in ordered_indices:
        watch = watches[w_idx]
        wname = watch.get("name", watch.get("id", "watch"))
        log.info("A pesquisar [%d/%d]: %s", w_idx + 1, total_w, wname)

        items: list[dict[str, Any]] | None = None

        # Camada 1: Direto gratuito ($0)
        if SCRAPER_MODE in ("auto", "direct_only"):
            items = fetch_watch_items_direct(watch)

        # Cap unificado de pesquisas não-diretas por corrida (alterna pares de marcas entre corridas)
        if items is None and (free_proxy_calls_this_run + apify_calls_this_run) >= MAX_WATCHES_PER_RUN:
            log.info(
                "  Limite de marcas por corrida atingido (%d/%d) — restantes marcas rodam na próxima corrida.",
                free_proxy_calls_this_run + apify_calls_this_run,
                MAX_WATCHES_PER_RUN,
            )
            break

        # Camada 2: Unblockers gratuitos com proxy residencial (ZenRows -> ScrapingAnt -> Scrape.do)
        if items is None and SCRAPER_MODE in ("auto", "free_proxies_only"):
            today_free_proxies = get_today_free_proxy_calls(seen)
            if free_proxy_calls_this_run >= MAX_FREE_PROXY_CALLS_PER_RUN:
                log.info(
                    "  Limite de pesquisas por corrida em proxies gratuitos atingido (%d/%d) — restantes marcas rodam na próxima corrida.",
                    free_proxy_calls_this_run,
                    MAX_FREE_PROXY_CALLS_PER_RUN,
                )
                break
            if today_free_proxies >= MAX_FREE_PROXY_CALLS_PER_DAY:
                log.info(
                    "  Orçamento diário de proxies gratuitos atingido (%d/%d chamadas hoje) — a poupar quota mensal.",
                    today_free_proxies,
                    MAX_FREE_PROXY_CALLS_PER_DAY,
                )
                if SCRAPER_MODE == "free_proxies_only":
                    break
            else:
                items = fetch_watch_items_free_proxies(watch)
                if items is not None:
                    free_proxy_calls_this_run += 1
                    record_today_free_proxy_call(seen, 1)

        # Camada 3: Fallback Apify (controlado por orçamento diário e reserva para Vendas)
        if items is None and SCRAPER_MODE in ("auto", "apify_only"):
            today_apify = QUOTA.get_today_apify_calls("vinted_deals")
            if apify_calls_this_run >= MAX_APIFY_CALLS_PER_RUN:
                log.info(
                    "  Limite de fallback Apify nesta corrida atingido (%d/%d) — restantes marcas ficam para a próxima corrida.",
                    apify_calls_this_run,
                    MAX_APIFY_CALLS_PER_RUN,
                )
                break
            if today_apify >= MAX_APIFY_DEALS_CALLS_PER_DAY:
                log.info(
                    "  Orçamento diário de Apify do Radar atingido (%d/%d chamadas hoje) — a poupar saldo mensal.",
                    today_apify,
                    MAX_APIFY_DEALS_CALLS_PER_DAY,
                )
                break
            try:
                items = fetch_watch_items_apify(watch)
                apify_calls_this_run += 1
            except Exception as exc:
                log.error("  Erro fallback Apify em '%s': %s", wname, exc)
                break

        if items is None:
            continue

        watches_processed += 1
        total_scraped += len(items)

        candidates: list[dict[str, Any]] = []
        for item in items:
            vid = item["vinted_id"]
            price = float(item["price"])
            if not should_evaluate_item(vid, price, seen, item=item):
                if vid not in seen:
                    seen[vid] = {"ts": iso_now(), "price": price, "watch": watch.get("id", "")}
                continue

            ok, reason = passes_deterministic_filters(watch, item)
            if not ok:
                seen[vid] = {"ts": iso_now(), "price": price, "watch": watch.get("id", "")}
                record_repost_signature(seen, item, price, vid, include_description=False)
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
        if candidates:
            watch_queues.append({"watch": watch, "candidates": candidates})

    # Fase 2: fila global round-robin (até MAX_AI_AUDITS_PER_WATCH por marca e MAX_AI_AUDITS_PER_RUN no total)
    evaluated_vids_this_run: set[str] = set()

    def _evaluate_candidate(watch: dict[str, Any], item: dict[str, Any]) -> bool:
        nonlocal ai_audits_used
        vid = item["vinted_id"]
        if vid in evaluated_vids_this_run:
            return False
        evaluated_vids_this_run.add(vid)

        price = float(item["price"])
        ref = float(watch.get("market_ref_price") or 0)
        seen[vid] = {"ts": iso_now(), "price": price, "watch": watch.get("id", "")}
        record_repost_signature(seen, item, price, vid, include_description=False)

        prev_size = (item.get("size") or "").strip()
        item = enrich_item_details(item)
        is_rep_det, rep_det_reason = is_recent_repost(seen, item, price, include_description=True)
        if is_rep_det:
            log.info(
                "  [SKIP republicação pós-detalhe] #%s (%s): %s",
                vid,
                item["title"][:35],
                rep_det_reason,
            )
            return False
        record_repost_signature(seen, item, price, vid, include_description=True)
        if not _is_valid_size_value(item.get("size") or "") and _is_valid_size_value(prev_size):
            item["size"] = prev_size
        has_valid_size = _is_valid_size_value(item.get("size") or "")
        ok_post, reason_post = passes_deterministic_filters(
            watch, item, strict_metadata=has_valid_size
        )
        if not ok_post:
            log.info(
                "  [SKIP pós-detalhe] #%s (%s): %s",
                vid,
                item["title"][:35],
                reason_post,
            )
            return False

        item_brand_for_skip = str(item.get("brand") or watch.get("name") or "")
        item_desc_for_skip = str(item.get("description") or "")
        item_size_for_skip = str(item.get("size") or "")
        item_door_price = calculate_landed_cost(price)
        found_photos_count = int(item.get("total_photos_found") or len(item.get("photo_urls") or []))
        skip_pre_ai = should_skip_before_ai(
            title=item.get("title") or "",
            brand=item_brand_for_skip,
            photo_count=found_photos_count,
            description=item_desc_for_skip,
            size=item_size_for_skip,
            door_price=item_door_price,
            measurements=item.get("measurements") or "",
            measurement_width_cm=item.get("measurement_width_cm"),
            measurement_length_cm=item.get("measurement_length_cm"),
            seller_country=item.get("seller_country") or "",
            seller_country_code=item.get("seller_country_code") or "",
        )
        if skip_pre_ai:
            log.info(
                "  [SKIP pré-IA] #%s (%s): %s",
                vid,
                item["title"][:35],
                skip_pre_ai,
            )
            return False

        photo_cache: dict[str, bytes] = {}
        raw_photo_cache: dict[str, bytes] = {}
        photos_bytes = download_item_photos(
            item,
            cache_by_url=photo_cache,
            raw_cache_by_url=raw_photo_cache,
        )
        skip_after_dl = should_skip_before_ai(
            title=item.get("title") or "",
            brand=item_brand_for_skip,
            photo_count=len(photos_bytes),
            description=item_desc_for_skip,
            size=item_size_for_skip,
            door_price=item_door_price,
            measurements=item.get("measurements") or "",
            measurement_width_cm=item.get("measurement_width_cm"),
            measurement_length_cm=item.get("measurement_length_cm"),
            seller_country=item.get("seller_country") or "",
            seller_country_code=item.get("seller_country_code") or "",
        )
        if skip_after_dl:
            log.info(
                "  [SKIP pré-IA] #%s (%s): %s",
                vid,
                item["title"][:35],
                skip_after_dl,
            )
            return False

        if ai_audits_used > 0 and AI_PACE_SECONDS > 0:
            time.sleep(AI_PACE_SECONDS)

        audit = audit_deal_with_ai(
            watch,
            item,
            photos_bytes,
            raw_photos_cache=raw_photo_cache,
        )
        ai_audits_used += 1

        disc = calculate_discount_pct(price, ref)
        n_fotos = int(audit.get("photos_analyzed") or 0)
        n_fotos_total = int(audit.get("photos_total") or found_photos_count or n_fotos)
        foto_str = f" · {n_fotos}/{n_fotos_total} foto" if n_fotos_total == 1 else f" · {n_fotos}/{n_fotos_total} fotos"
        meas_bits = []
        if audit.get("chest_cm") is not None:
            meas_bits.append(f"P:{audit['chest_cm']:g}")
        if audit.get("length_cm") is not None:
            meas_bits.append(f"C:{audit['length_cm']:g}")
        shoulder_log = audit.get("shoulder_cm") if audit.get("shoulder_cm") is not None else audit.get("shoulders_cm")
        if shoulder_log is not None:
            meas_bits.append(f"O:{shoulder_log:g}")
        if audit.get("outseam_cm") is not None:
            meas_bits.append(f"Ext:{audit['outseam_cm']:g}")
        if audit.get("waist_flat_cm") is not None:
            meas_bits.append(f"Cint:{audit['waist_flat_cm']:g}")
        if audit.get("thigh_flat_cm") is not None:
            meas_bits.append(f"Coxa:{audit['thigh_flat_cm']:g}")
        meas_str = f" [{' '.join(meas_bits)} cm]" if meas_bits else ""
        gate_reasons = audit.get("audit_gate_reasons") or []
        cap_reasons = audit.get("score_cap_reasons") or []
        if audit.get("audit_gate_triggered"):
            gate_tag = f" [GATE: {'; '.join(gate_reasons)}]"
        elif cap_reasons:
            gate_tag = f" [CAP<=7: {', '.join(cap_reasons)}]"
        else:
            gate_tag = ""
        log.info(
            "  [IA %s%s%s] [%s] #%s %r (%.2f € | -%.0f%%) -> approved=%s score=%d%s%s | %s",
            audit["source"],
            "+visão" if audit["used_vision"] else "",
            foto_str if n_fotos > 0 else "",
            watch.get("id") or watch.get("name", "")[:18],
            vid,
            item["title"][:40],
            price,
            disc * 100,
            audit["approved"],
            audit["score"],
            meas_str,
            gate_tag,
            audit["verdict"],
        )

        if audit["approved"] and audit["score"] >= MIN_AI_SCORE:
            approved_pool.append(
                {
                    "watch": watch,
                    "item": item,
                    "audit": audit,
                    "photo_bytes": photos_bytes[0] if photos_bytes else None,
                    "photo_cache": photo_cache,
                    "discount_pct": disc,
                }
            )
        return True

    if watch_queues:
        drain_round_robin_audit_queues(
            watch_queues,
            _evaluate_candidate,
            max_per_watch=MAX_AI_AUDITS_PER_WATCH,
            max_global=MAX_AI_AUDITS_PER_RUN,
        )

    if watches_processed > 0:
        set_watch_cursor(seen, start_cursor + watches_processed, total_w)

    ranked = rank_approved_deals(approved_pool)
    winners, discarded = select_winning_deals(ranked)

    for pos, w in enumerate(winners, start=1):
        alert_photos = download_alert_photos(
            w["item"], cache_by_url=w.get("photo_cache")
        )
        if not alert_photos and w.get("photo_bytes"):
            alert_photos = [w["photo_bytes"]]
        send_deal_alert(
            w["watch"],
            w["item"],
            w["audit"],
            alert_photos,
            rank=pos,
            total_sent=len(winners),
            total_approved=len(ranked),
        )
        if FEEDBACK_STORE is not None:
            it_w = w["item"]
            au_w = w["audit"]
            FEEDBACK_STORE.register_alert(
                str(it_w["vinted_id"]),
                {
                    "brand": str(it_w.get("brand") or w["watch"].get("name") or ""),
                    "category": au_w.get("category") or "",
                    "title": str(it_w.get("title") or ""),
                    "url": str(it_w.get("url") or ""),
                    "door_price": calculate_landed_cost(float(it_w["price"])),
                    "score": au_w.get("score"),
                    "stage1_model": au_w.get("stage1_model") or au_w.get("source"),
                    "stage2_model": au_w.get("stage2_model") or "",
                    "stage2_status": au_w.get("stage2_status") or "",
                    "evidence": {
                        "care_label_literal": au_w.get("care_label_literal") or "",
                        "composition_text": au_w.get("composition_text"),
                        "has_collar_label": au_w.get("has_collar_label"),
                        "care_label_code": au_w.get("care_label_code"),
                        "tape_reading_evidence": au_w.get("tape_reading_evidence") or "",
                        "age_markers_found": au_w.get("age_markers_found") or "",
                        "has_qr_code": au_w.get("has_qr_code"),
                        "has_tommy_legacy_url": au_w.get("has_tommy_legacy_url"),
                        "is_uniqlo_letter_waist_pants": au_w.get("is_uniqlo_letter_waist_pants"),
                        "chest_cm": au_w.get("chest_cm"),
                        "length_cm": au_w.get("length_cm"),
                        "waist_flat_cm": au_w.get("waist_flat_cm"),
                        "outseam_cm": au_w.get("outseam_cm"),
                        "thigh_flat_cm": au_w.get("thigh_flat_cm"),
                    },
                },
            )

    for idx, d in enumerate(discarded, start=len(winners) + 1):
        log.info(
            "  [DESCARTADO #%d] #%s %r (%.2f € | IA %d/10 | -%.0f%%) — fora dos critérios de envio (teto %d; extras >= %d/10).",
            idx,
            d["item"]["vinted_id"],
            d["item"]["title"][:40],
            float(d["item"]["price"]),
            d["audit"]["score"],
            d["discount_pct"] * 100,
            MAX_ALERTS_PER_RUN,
            EXTRA_ALERT_MIN_SCORE,
        )

    if QUOTA.should_send_daily_summary(
        force=SEND_QUOTA_SUMMARY, min_utc_hour=QUOTA_SUMMARY_UTC_HOUR
    ):
        summary_html = QUOTA.build_daily_summary_html(
            apify_token=APIFY_TOKEN,
            extra_apify_tokens=APIFY_TOKENS[1:],
            openrouter_key=OPENROUTER_API_KEY,
        )
        send_text_message(summary_html, disable_notification=True)
        QUOTA.mark_summary_sent()
        log.info("Resumo diário de quotas API enviado.")

    log.info(
        "Ciclo concluído: %d/%d pesquisas | %d artigos lidos | %d auditados por IA | %d aprovados | %d enviado(s) (dry_run=%s).",
        watches_processed,
        total_w,
        total_scraped,
        ai_audits_used,
        len(ranked),
        len(winners),
        DRY_RUN,
    )

    if file_log_handler is not None:
        file_log_handler.flush()

    if SEND_TODAY_LOG:
        send_daily_log_to_chat(target_day=local_now().date(), errors_only=False)

    process_telegram_log_commands(seen, feedback_store=FEEDBACK_STORE)
    pruned = prune_old_daily_logs()
    if pruned > 0:
        log.info("Limpeza de logs: %d ficheiro(s) antigo(s) removido(s) (> %d dias).", pruned, LOG_RETENTION_DAYS)

    if not DRY_RUN:
        save_seen(seen)
        QUOTA.save()
        if FEEDBACK_STORE is not None:
            FEEDBACK_STORE.save()

    if file_log_handler is not None:
        file_log_handler.flush()
        log.removeHandler(file_log_handler)
        logging.getLogger("ai_auditor_core").removeHandler(file_log_handler)
        file_log_handler.close()


if __name__ == "__main__":
    try:
        main()
    except Exception:
        log.exception("Erro fatal durante a execução do vinted_deals.py")
        raise
