import hashlib
import html
import io
import json
import logging
import os
import re
import statistics
import time
import unicodedata
import warnings
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlencode, urljoin, urlparse, urlunparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
from bs4 import BeautifulSoup, XMLParsedAsHTMLWarning
from ddgs import DDGS
from google import genai
from google.genai import errors as genai_errors
from google.genai import types
from pypdf import PdfReader, PdfWriter

warnings.filterwarnings("ignore", category=XMLParsedAsHTMLWarning)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
)
log = logging.getLogger("supermercados")

CONFIG_PATH = Path(os.environ.get("SUPER_CONFIG_PATH", "supermercados_config.json"))
HISTORY_PATH = Path(os.environ.get("SUPER_HISTORY_PATH", "supermercados_history.json"))

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
TINYSEARCH_API_KEY = os.environ.get("TINYSEARCH_API_KEY", "").strip()
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
TELEGRAM_ADMIN_USER_ID = os.environ.get("TELEGRAM_ADMIN_USER_ID", "").strip()

TARGET_CHAIN = os.environ.get("SUPER_CHAIN", "all").strip().lower() or "all"
MANUAL_PDF_URL = os.environ.get("MANUAL_PDF_URL", "").strip()
DRY_RUN = os.environ.get("DRY_RUN", "false").strip().lower() == "true"
FORCE_ALERTS = os.environ.get("FORCE_ALERTS", "false").strip().lower() == "true"

MAX_PDF_BYTES = 60 * 1024 * 1024
MAX_INLINE_CHUNK_BYTES = 15 * 1024 * 1024
MAX_IMAGE_PAGES = 64

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "pt-PT,pt;q=0.9,en;q=0.8",
}

VALID_CATEGORIES = frozenset(
    {"mercearia", "frescos", "higiene", "limpeza", "bebidas", "bebe", "animais", "bazar"}
)
VALID_CONDITIONS = frozenset({"direto", "cartao", "app", "leve_pague"})

KEY_STOPWORDS = frozenset(
    {
        "de", "da", "do", "das", "dos", "em", "na", "no", "nas", "nos",
        "para", "com", "sem", "por", "um", "uma", "uns", "umas", "e", "ou",
        "o", "a", "os", "as", "pack", "caixa", "embalagem", "frasco", "garrafa",
        "lata", "saco", "saqueta", "sachet", "poupanca", "familiar", "economico",
        "xxl", "xl", "mega", "super", "mini", "unidade", "unidades", "un", "unid",
        "doses", "dose", "lavagens", "lavagem", "capsulas", "capsula", "rolos",
        "rolo", "folhas", "toalhitas", "fraldas", "kg", "g", "gr", "mg", "l",
        "lt", "litro", "litros", "ml", "cl", "dl", "promocao", "desconto",
        "cartao", "continente", "lidl", "auchan", "pingo", "doce", "aldi",
        "bolama", "primavera", "plus", "oferta", "gratis", "sortido",
        "varios", "varias", "sabores", "tipos", "aromas",
    }
)
UNIT_TOKEN_RE = re.compile(
    r"^(?:\d+(?:[.,]\d+)?(?:x\d+(?:[.,]\d+)?)?(?:kg|g|gr|mg|l|lt|ml|cl|dl|un|uds|doses?|lavagens?|caps?|rolos?|pcs)?|\d+x)$",
    re.IGNORECASE,
)

STATIC_ASSET_EXTS = (
    ".svg", ".png", ".jpg", ".jpeg", ".webp", ".gif", ".ico", ".bmp",
    ".css", ".js", ".mjs", ".woff", ".woff2", ".ttf", ".eot", ".otf",
    ".mp4", ".webm", ".mp3", ".wav", ".xml", ".zip", ".gz", ".json", ".ashx",
)
INTERNAL_VIEWER_ASSET_RE = re.compile(
    r"(?:^https?://(?:cdn|files\.cdn|embeds)\.ipaper\.io/|opengraphimage\.ashx|/enrichments/|/ipaper/(?:papers|files)/)",
    re.IGNORECASE,
)

PDF_URL_RE = re.compile(r"https?://[^\s\"'<>\\()]+?\.pdf(?:\?[^\s\"'<>\\()]*)?", re.IGNORECASE)
REL_PDF_URL_RE = re.compile(r'["\']([^"\'\s<>]+\.pdf(?:\?[^"\'\s<>]*)?)["\']', re.IGNORECASE)
NON_FLYER_PDF_RE = re.compile(
    r"(?:intermediacao|credito|regulamento|termos|condicoes|privacidade|cookies|"
    r"reclamacoes|contrato|politica|ficha[-_ ]?tecnica|declaracao|estatuto|"
    r"relatorio|manual|instrucoes|garantia|fatura|recibo|alergenios|nutricional|"
    r"tabela[-_ ]?de[-_ ]?precos|comissoes|seguro|rgpd|gdpr|compliance|codigo[-_ ]?etica|"
    r"codigo[-_ ]?conduta|ic_ch_|financiamento|cartao[-_ ]?universo|certificado|"
    r"sustentabilidade|recrutamento|fornecedores|ppd_|plano[-_ ]?prevencao|"
    r"livro[-_ ]?de[-_ ]?reclamacoes|canal[-_ ]?de[-_ ]?denuncias|etiqueta[-_ ]?energetica)",
    re.IGNORECASE,
)
SKIP_FLYER_SLUG_RE = re.compile(
    r"(?:magazine|revista|take[-_]?away|cabazes|receitas|sustentabilidade|regulamento|"
    r"catalogo[-_]?natal|carreiras|emprego|contactos?|sobre[-_]?nos|lojas?/?$|politica|"
    r"privacidade|cookies|termos|ajuda|faq|noticias|blog|imprensa|institucional|"
    r"bem[-_]?vindo|login|registo|conta|carrinho|checkout|"
    r"[-_](?:mad|aco)[-_]|madeira|acores|azores)",
    re.IGNORECASE,
)
ROLLING_PDF_NAME_RE = re.compile(
    r"(?:em[-_]?vigor|atual|actual|corrente|semanal\.pdf|folheto(?:[-_][a-z]{1,4})?\.pdf)$",
    re.IGNORECASE,
)
ROLLING_PAGE_SLUG_RE = re.compile(
    r"(?:esta[-_]?semana|semana[-_]?atual|folheto[-_]?atual|folheto[-_]?da[-_]?semana)",
    re.IGNORECASE,
)
LIDL_FLYER_SLUG_RE = re.compile(
    r"(?:https?://(?:www\.)?lidl\.pt)?/l/pt/folhetos?/([A-Za-z0-9._-]{4,})",
    re.IGNORECASE,
)
LIDL_JSON_SLUG_RE = re.compile(
    r'"(?:flyerUrlIdentifier|flyer_identifier|flyerIdentifier)"\s*:\s*"([A-Za-z0-9._-]{4,})"',
    re.IGNORECASE,
)
LIDL_RESERVED_SLUGS = frozenset(
    {"view", "page", "index", "all", "embed", "flyer", "flyers", "folheto", "folhetos", "ar", "pt"}
)
LIDL_NAV_FOLHETO_RE = re.compile(
    r'(?:https?://(?:www\.)?lidl\.pt)?/(?:c|l/pt)/[A-Za-z0-9/_-]*folhet[A-Za-z0-9/_-]*',
    re.IGNORECASE,
)
VIEWER_EMBED_URL_RE = re.compile(
    r"https?://[^\s\"'<>\\()]*(?:publitas\.com|ipaper\.io|ipapercms\.dk|issuu\.com|flipsnack\.com|"
    r"calameo\.com|fliphtml5\.com|shopfully|tjek\.com|leaflets\.schwarz|flippingbook|zmags\.com|yumpu\.com|"
    r"folhetos\.continente\.pt/[0-9]{4}/[0-9]{2}/[A-Za-z0-9._/-]+|"
    r"folhetos\.pingodoce\.pt/[A-Za-z0-9._/-]+|"
    r"folhetos\.auchan\.pt/[A-Za-z0-9._/-]+|"
    r"folhetos\.aldi\.pt/[A-Za-z0-9._/-]+|"
    r"catalog\.aldi\.pt/[A-Za-z0-9._/-]+|"
    r"continente\.pt/folhetos/[A-Za-z0-9._/-]+)[^\s\"'<>\\()]*",
    re.IGNORECASE,
)
SAME_SITE_FLYER_PATH_RE = re.compile(
    r"(?:/folhetos?/|/catalogos?/|/brochuras?/|/campanhas?/folhet|/promocoes/folhet|/ofertas/folhet|/leaflet)",
    re.IGNORECASE,
)
ABS_IMG_URL_RE = re.compile(
    r"https?://[^\s\"'<>\\()]+?\.(?:jpe?g|png|webp)(?:\?[^\s\"'<>\\()]*)?",
    re.IGNORECASE,
)
NON_FLYER_HOST_RE = re.compile(
    r"(?:^|\.)(?:facebook\.com|instagram\.com|youtube\.com|youtu\.be|tiktok\.com|"
    r"linkedin\.com|x\.com|twitter\.com|pinterest\.|play\.google\.com|apps\.apple\.com|"
    r"w3\.org|googleapis\.com|gstatic\.com|googletagmanager\.com|google-analytics\.com|"
    r"cookielaw\.org|onesignal\.com|bazaarvoice\.com|doubleclick\.net)$",
    re.IGNORECASE,
)
PRICE_EURO_RE = re.compile(r"\d+(?:[.,]\d{1,2})?\s*€|€\s*\d+(?:[.,]\d{1,2})?")


def normalize_text(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", str(text or ""))
    stripped = "".join(ch for ch in nfkd if not unicodedata.combining(ch))
    return stripped.lower().strip()


def to_float(val, default: float = 0.0) -> float:
    if isinstance(val, (int, float)):
        return float(val)
    if isinstance(val, str):
        cleaned = re.sub(r"[^\d.,-]", "", val)
        if "," in cleaned and "." in cleaned:
            if cleaned.rfind(",") > cleaned.rfind("."):
                cleaned = cleaned.replace(".", "").replace(",", ".")
            else:
                cleaned = cleaned.replace(",", "")
        else:
            cleaned = cleaned.replace(",", ".")
        try:
            return float(cleaned)
        except ValueError:
            return default
    return default


def get_tz(cfg: dict):
    tz_name = str(cfg.get("timezone") or "Europe/Lisbon").strip() or "Europe/Lisbon"
    try:
        return ZoneInfo(tz_name)
    except ZoneInfoNotFoundError:
        return timezone.utc


def today_local_str(cfg: dict, now_utc: datetime | None = None) -> str:
    now_u = now_utc.astimezone(timezone.utc) if now_utc is not None else datetime.now(timezone.utc)
    return now_u.astimezone(get_tz(cfg)).strftime("%Y-%m-%d")


def load_json(path: Path, default: dict) -> dict:
    if not path.exists():
        return dict(default)
    return json.loads(path.read_text(encoding="utf-8"))


def save_json(path: Path, data: dict) -> None:
    path.write_text(
        json.dumps(data, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def get_run_url() -> str:
    gh_server = os.environ.get("GITHUB_SERVER_URL", "").rstrip("/")
    gh_repo = os.environ.get("GITHUB_REPOSITORY", "").strip("/")
    gh_run_id = os.environ.get("GITHUB_RUN_ID", "").strip()
    if gh_server and gh_repo:
        if gh_run_id:
            return f"{gh_server}/{gh_repo}/actions/runs/{gh_run_id}"
        return f"{gh_server}/{gh_repo}/actions"
    return ""


def get_admin_chat_ids(cfg: dict) -> list[str]:
    ids: list[str] = []
    if TELEGRAM_ADMIN_USER_ID:
        for tok in re.split(r"[,;\s]+", TELEGRAM_ADMIN_USER_ID):
            t = tok.strip()
            if t.isdigit() and t not in ids:
                ids.append(t)
    raw_cfg = cfg.get("admin_user_ids")
    if isinstance(raw_cfg, list):
        for item in raw_cfg:
            s = str(item).strip()
            if s.isdigit() and s not in ids:
                ids.append(s)
    if not ids and TELEGRAM_CHAT_ID.isdigit():
        ids.append(TELEGRAM_CHAT_ID)
    return ids


def send_telegram(
    http: httpx.Client,
    html_text: str,
    chat_id: str | int,
    button_url: str = "",
    button_label: str = "Abrir folheto",
) -> bool:
    if not TELEGRAM_BOT_TOKEN or not str(chat_id).strip():
        log.warning("TELEGRAM_BOT_TOKEN ou chat_id em falta — mensagem não enviada.")
        return False
    api_base = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}"
    payload: dict = {
        "chat_id": str(chat_id),
        "text": html_text[:4000],
        "parse_mode": "HTML",
        "link_preview_options": {"is_disabled": True},
    }
    rows: list[list[dict]] = []
    if button_url and button_url.startswith(("http://", "https://")):
        rows.append([{"text": button_label, "url": button_url}])
    run_url = get_run_url()
    if run_url and run_url != button_url:
        rows.append([{"text": "Ver log", "url": run_url}])
    if rows:
        payload["reply_markup"] = {"inline_keyboard": rows}

    tg_headers = {"Connection": "close"}
    last_err: str = ""
    for attempt in range(3):
        try:
            resp = http.post(
                f"{api_base}/sendMessage",
                json=payload,
                headers=tg_headers,
                timeout=20,
            )
            if resp.status_code == 200:
                return True
            last_err = f"HTTP {resp.status_code}: {resp.text[:200]}"
            if (resp.status_code == 429 or resp.status_code >= 500) and attempt < 2:
                log.warning(
                    "Telegram sendMessage devolveu %d na tentativa %d/3 — a repetir...",
                    resp.status_code,
                    attempt + 1,
                )
                time.sleep(1.5 * (attempt + 1))
                continue
            log.warning("Telegram sendMessage erro %s", last_err)
            return False
        except Exception as exc:
            last_err = str(exc)
            if attempt < 2:
                log.warning(
                    "Erro de rede em Telegram sendMessage na tentativa %d/3 (%s) — a repetir...",
                    attempt + 1,
                    exc,
                )
                time.sleep(1.5 * (attempt + 1))
                continue
    log.warning("Falha ao enviar mensagem Telegram após 3 tentativas (execução continua): %s", last_err)
    return False


def is_static_asset_url(url: str) -> bool:
    s = str(url or "").strip()
    path_low = urlparse(s).path.lower()
    if path_low.endswith(".pdf"):
        return False
    if path_low.endswith(STATIC_ASSET_EXTS):
        return True
    return bool(INTERNAL_VIEWER_ASSET_RE.search(s))


def is_valid_flyer_pdf_url(url: str) -> bool:
    """Rejeita PDFs institucionais/legais (intermediação de crédito, regulamentos, fornecedores, etc.)."""
    s = str(url or "").strip()
    if not s.startswith(("http://", "https://")):
        return False
    unq = unquote(s)
    if NON_FLYER_PDF_RE.search(normalize_text(unq)):
        return False
    return True


def is_rolling_pdf_url(url: str, chain_cfg: dict | None = None) -> bool:
    if isinstance(chain_cfg, dict) and chain_cfg.get("rolling_pdf"):
        return True
    path_low = urlparse(str(url or "").strip()).path.lower()
    return bool(ROLLING_PDF_NAME_RE.search(path_low))


def canonical_flyer_url(url: str) -> str:
    """Normaliza URL de folheto/PDF removendo query strings voláteis (tokens/expires) e barra final."""
    s = str(url or "").strip()
    if not s.startswith(("http://", "https://")):
        return ""
    parsed = urlparse(s)
    host = parsed.netloc.lower().removeprefix("www.")
    path = parsed.path.rstrip("/").lower()
    if not host:
        return ""
    return f"{host}{path}"


def build_processed_flyer_index(
    history: dict, chain_key: str
) -> tuple[set[str], set[str], set[str], dict[str, dict]]:
    """Devolve (known_ids, known_page_urls, known_pdf_urls, pdf_meta_by_canon) para a cadeia."""
    known_ids: set[str] = set()
    known_pages: set[str] = set()
    known_pdfs: set[str] = set()
    pdf_meta: dict[str, dict] = {}
    flyers_map = history.get("processed_flyers")
    if not isinstance(flyers_map, dict):
        return known_ids, known_pages, known_pdfs, pdf_meta

    for fid, info in flyers_map.items():
        if not isinstance(info, dict):
            continue
        if str(info.get("chain") or "").strip().lower() != chain_key:
            continue
        known_ids.add(str(fid))
        for p_u in [info.get("page_url")] + list(info.get("alias_page_urls") or []):
            cp = canonical_flyer_url(str(p_u or ""))
            if cp and not ROLLING_PAGE_SLUG_RE.search(cp):
                known_pages.add(cp)
        for pdf_u in [info.get("pdf_url")] + list(info.get("alias_pdf_urls") or []):
            cpdf = canonical_flyer_url(str(pdf_u or ""))
            if cpdf:
                known_pdfs.add(cpdf)
                prev = pdf_meta.get(cpdf)
                if prev is None or to_float(info.get("processed_at"), 0.0) >= to_float(prev.get("processed_at"), 0.0):
                    pdf_meta[cpdf] = {
                        "etag": str(info.get("pdf_etag") or "").strip(),
                        "last_modified": str(info.get("pdf_last_modified") or "").strip(),
                        "content_length": str(info.get("pdf_content_length") or "").strip(),
                        "processed_at": to_float(info.get("processed_at"), 0.0),
                    }
    return known_ids, known_pages, known_pdfs, pdf_meta


def fetch_pdf_head_meta(http: httpx.Client, pdf_url: str) -> dict:
    """Faz HEAD leve para verificar ETag/Last-Modified/Content-Length sem descarregar o PDF."""
    try:
        resp = http.head(pdf_url, timeout=10)
        if resp.status_code == 200:
            return {
                "etag": str(resp.headers.get("etag") or "").strip(),
                "last_modified": str(resp.headers.get("last-modified") or "").strip(),
                "content_length": str(resp.headers.get("content-length") or "").strip(),
            }
    except Exception:
        pass
    return {}


def rolling_pdf_unchanged(http: httpx.Client, pdf_url: str, saved_meta: dict | None) -> tuple[bool, dict]:
    """Verifica por HEAD se um PDF de URL fixo (ex.: folheto_em_vigor.pdf) continua idêntico ao já gravado."""
    head_meta = fetch_pdf_head_meta(http, pdf_url)
    if not isinstance(saved_meta, dict) or not head_meta:
        return False, head_meta
    if saved_meta.get("etag") and head_meta.get("etag"):
        return saved_meta["etag"] == head_meta["etag"], head_meta
    if (
        saved_meta.get("last_modified")
        and head_meta.get("last_modified")
        and saved_meta.get("content_length")
        and head_meta.get("content_length")
    ):
        same = (
            saved_meta["last_modified"] == head_meta["last_modified"]
            and saved_meta["content_length"] == head_meta["content_length"]
        )
        return same, head_meta
    return False, head_meta


def _is_generic_flyer_title(title: str, chain_label: str) -> bool:
    norm = normalize_text(title)
    if not norm:
        return True
    ch_norm = normalize_text(chain_label)
    if norm == ch_norm:
        return True
    return bool(
        re.match(
            rf"^(?:folhetos?|catalogos?|promocoes)(?:\s+20\d{{2}})?(?:\s*[|\-–]\s*{re.escape(ch_norm)})?$",
            norm,
        )
    )


def _format_slug_title(url: str, chain_key: str, chain_label: str) -> str:
    slug = unquote(urlparse(url.split("?", 1)[0].rstrip("/")).path.strip("/").split("/")[-1])
    if not slug:
        return f"Folheto {chain_label}"
    low = slug.lower()
    if chain_key == "continente":
        m_sem = re.search(r"semanal[-_](\d{1,2})", low)
        if m_sem:
            wk = m_sem.group(1)
            if "cbd" in low or "bom-dia" in low or "bomdia" in low:
                return f"Folheto Semanal {wk} (Continente Bom Dia)"
            if "modelo" in low:
                return f"Folheto Semanal {wk} (Continente Modelo)"
            return f"Folheto Semanal {wk} (Continente)"
    clean = re.sub(r"\.pdf$", "", slug, flags=re.IGNORECASE)
    clean = re.sub(r"[-_][a-z0-9]{4}$", "", clean, flags=re.IGNORECASE)
    clean = re.sub(r"[-_]+", " ", clean).strip()
    if not clean or normalize_text(clean) in ("folheto", "folhetos", "download", "publication"):
        return f"Folheto {chain_label}"
    return f"Folheto {chain_label} — {clean.title()}"[:100]


def normalize_unit_measurement(qty_value: float, qty_unit: str) -> tuple[float, str]:
    """Normaliza quantidade e unidade para base determinística: kg, L, dose ou un."""
    val = to_float(qty_value, 0.0)
    u = normalize_text(qty_unit or "").replace(".", "").strip()
    if val <= 0:
        return 1.0, "un"

    if u in ("kg", "kilo", "kilos", "quilograma", "quilogramas"):
        return round(val, 4), "kg"
    if u in ("g", "gr", "grama", "gramas"):
        return round(val / 1000.0, 4), "kg"
    if u in ("mg",):
        return round(val / 1_000_000.0, 6), "kg"
    if u in ("l", "lt", "litro", "litros"):
        return round(val, 4), "L"
    if u in ("dl",):
        return round(val / 10.0, 4), "L"
    if u in ("cl",):
        return round(val / 100.0, 4), "L"
    if u in ("ml",):
        return round(val / 1000.0, 4), "L"
    if u in ("dose", "doses", "lavagem", "lavagens", "capsula", "capsulas", "pastilha", "pastilhas", "pod", "pods"):
        return round(val, 2), "dose"
    return round(val, 2), "un"


def build_canonical_item_key(brand: str, product_name: str, unit_type: str, category: str) -> str:
    """Gera chave canónica estável independente do tamanho da embalagem para comparar €/kg, €/L, €/dose ou €/un."""
    brand_toks = [
        tok
        for tok in re.findall(r"[a-z0-9]+", normalize_text(brand))
        if len(tok) >= 2 and tok not in KEY_STOPWORDS and not UNIT_TOKEN_RE.match(tok)
    ]
    name_toks = [
        tok
        for tok in re.findall(r"[a-z0-9]+", normalize_text(product_name))
        if len(tok) >= 2 and tok not in KEY_STOPWORDS and not UNIT_TOKEN_RE.match(tok)
    ]

    merged: list[str] = []
    for tok in brand_toks + name_toks:
        if tok not in merged:
            merged.append(tok)
    if not merged:
        return ""

    core = "_".join(merged[:5])
    cat_part = "bazar" if category == "bazar" else "std"
    return f"{cat_part}:{core}:{unit_type}"


def normalize_extracted_item(raw: dict, chain: str, flyer_id: str, obs_date: str, obs_ts: int) -> dict | None:
    if not isinstance(raw, dict):
        return None
    name = " ".join(str(raw.get("produto") or "").split()).strip()
    if len(name) < 3:
        return None
    brand = " ".join(str(raw.get("marca") or "").split()).strip()
    category = normalize_text(str(raw.get("categoria") or "mercearia"))
    if category not in VALID_CATEGORIES:
        category = "mercearia"

    promo_eur = round(to_float(raw.get("preco_promo_eur"), 0.0), 2)
    eff_eur = round(to_float(raw.get("preco_efetivo_eur"), 0.0), 2)
    if eff_eur <= 0:
        eff_eur = promo_eur
    if promo_eur <= 0:
        promo_eur = eff_eur
    if not (0.10 <= eff_eur < 5000.0):
        return None
    if eff_eur > promo_eur:
        eff_eur = promo_eur

    pvp_eur = round(to_float(raw.get("pvp_eur"), 0.0), 2)
    if pvp_eur <= eff_eur or pvp_eur >= 10000.0:
        pvp_eur = 0.0

    cond = normalize_text(str(raw.get("condicao") or "direto")).replace(" ", "_")
    if cond not in VALID_CONDITIONS:
        cond = "direto"

    norm_qty, unit_type = normalize_unit_measurement(
        to_float(raw.get("qtd_valor"), 1.0),
        str(raw.get("qtd_unidade") or "un"),
    )
    if norm_qty <= 0:
        norm_qty, unit_type = 1.0, "un"

    unit_price = round(eff_eur / norm_qty, 3)
    if unit_price <= 0 or unit_price > 2000.0:
        norm_qty, unit_type = 1.0, "un"
        unit_price = round(eff_eur, 3)

    item_key = build_canonical_item_key(brand, name, unit_type, category)
    if not item_key:
        return None

    page_num = int(to_float(raw.get("pagina"), 0))
    return {
        "key": item_key,
        "display_name": name[:120],
        "brand": brand[:50],
        "category": category,
        "unit_type": unit_type,
        "obs": {
            "ts": obs_ts,
            "date": obs_date,
            "chain": chain,
            "flyer_id": flyer_id,
            "promo_eur": promo_eur,
            "effective_eur": eff_eur,
            "pvp_eur": pvp_eur,
            "pack_qty": norm_qty,
            "unit_type": unit_type,
            "effective_unit_price": unit_price,
            "condition": cond,
            "page": page_num,
        },
    }


def fetch_direct_html(http: httpx.Client, url: str) -> tuple[str, str, int]:
    """Devolve (html_text, final_url, status_code)."""
    try:
        resp = http.get(url, timeout=15)
        code = int(resp.status_code)
        if code == 200 and len(resp.text) > 200:
            return resp.text, str(resp.url), code
        log.info("Leitura direta de %s devolveu HTTP %d.", url, code)
        return "", str(resp.url), code
    except Exception as exc:
        log.info("Leitura direta de %s falhou (%s).", url, exc)
    return "", url, 0


def fetch_tinyfetch_text(http: httpx.Client, url: str, fmt: str = "markdown") -> str:
    if not TINYSEARCH_API_KEY:
        return ""
    try:
        tf_resp = http.post(
            "https://api.fetch.tinyfish.ai",
            headers={"X-API-Key": TINYSEARCH_API_KEY, "Content-Type": "application/json"},
            json={"urls": [url], "format": fmt, "ttl": 0},
            timeout=25,
        )
        if tf_resp.status_code == 200:
            results = (tf_resp.json() or {}).get("results") or []
            if results and isinstance(results[0], dict):
                return str(
                    results[0].get("html")
                    or results[0].get("text")
                    or results[0].get("markdown")
                    or results[0].get("content")
                    or ""
                )
        else:
            log.info("TinyFetch (%s) devolveu HTTP %d para %s.", fmt, tf_resp.status_code, url)
    except Exception as exc:
        log.warning("TinyFetch falhou para %s: %s", url, exc)
    return ""


def search_flyer_urls(http: httpx.Client, query: str) -> list[str]:
    urls: list[str] = []
    if TINYSEARCH_API_KEY:
        try:
            resp = http.get(
                "https://api.search.tinyfish.ai/",
                headers={"X-API-Key": TINYSEARCH_API_KEY},
                params={
                    "query": query,
                    "domain_type": "web",
                    "location": "PT",
                    "language": "pt",
                    "purpose": "Encontrar o URL oficial ou PDF do folheto semanal atual deste supermercado em Portugal.",
                },
                timeout=15,
            )
            if resp.status_code == 200:
                for r in (resp.json() or {}).get("results") or []:
                    u = str(r.get("url") or "").strip()
                    if u.startswith(("http://", "https://")) and u not in urls:
                        urls.append(u)
        except Exception as exc:
            log.warning("TinySearch falhou para '%s': %s", query, exc)

    if not urls:
        try:
            for r in DDGS(timeout=8).text(query, region="pt-pt", max_results=6) or []:
                u = str(r.get("href") or "").strip()
                if u.startswith(("http://", "https://")) and u not in urls:
                    urls.append(u)
        except Exception as exc:
            log.warning("DDGS falhou para '%s': %s", query, exc)
    log.info("Pesquisa folhetos '%s' -> %d URL(s): %s", query, len(urls), urls[:4])
    return urls


def _probe_pdf_url(http: httpx.Client, url: str) -> str:
    """Confirma rapidamente se um URL devolve um PDF real (header %PDF-) e devolve o URL final."""
    if not is_valid_flyer_pdf_url(url):
        return ""
    try:
        with http.stream("GET", url, timeout=12) as resp:
            if resp.status_code != 200:
                return ""
            ct = str(resp.headers.get("content-type") or "").lower()
            first = b""
            for chunk in resp.iter_bytes():
                if chunk:
                    first += chunk
                    if len(first) >= 16:
                        break
            if first.startswith(b"%PDF-") or ("application/pdf" in ct and len(first) > 0):
                return str(resp.url)
    except Exception:
        pass
    return ""


def _extract_lidl_slugs_from_text(content: str) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    seen: set[str] = set()
    cleaned = content.replace("\\/", "/")

    for m in LIDL_FLYER_SLUG_RE.finditer(cleaned):
        slug = m.group(1).strip("/.,;\"'")
        if not slug or slug.lower() in LIDL_RESERVED_SLUGS or slug in seen:
            continue
        seen.add(slug)
        found.append((slug, f"https://www.lidl.pt/l/pt/folheto/{slug}/view/flyer/page/1"))

    for m in LIDL_JSON_SLUG_RE.finditer(cleaned):
        slug = m.group(1).strip("/.,;\"'")
        if not slug or slug.lower() in LIDL_RESERVED_SLUGS or slug in seen:
            continue
        seen.add(slug)
        found.append((slug, f"https://www.lidl.pt/l/pt/folheto/{slug}/view/flyer/page/1"))

    return found


def _resolve_lidl_slug_to_flyer(http: httpx.Client, slug: str, page_url: str) -> dict | None:
    api_url = (
        f"https://endpoints.leaflets.schwarz/v4/flyer"
        f"?flyer_identifier={slug}&region_id=0&region_code=0"
    )
    try:
        resp = http.get(api_url, timeout=15)
        if resp.status_code == 200:
            data = resp.json() or {}
            flyer = data.get("flyer") if isinstance(data.get("flyer"), dict) else data
            pdf_url = str(flyer.get("pdfUrl") or flyer.get("pdf_url") or "").strip()
            if is_valid_flyer_pdf_url(pdf_url):
                return {
                    "chain": "lidl",
                    "title": str(flyer.get("title") or flyer.get("name") or slug).strip(),
                    "page_url": page_url,
                    "pdf_url": pdf_url,
                    "valid_from": str(flyer.get("startDate") or flyer.get("offerStartDate") or "")[:10],
                    "valid_to": str(flyer.get("endDate") or flyer.get("offerEndDate") or "")[:10],
                }
        else:
            log.info("[Lidl] endpoints.leaflets.schwarz/v4/flyer devolveu HTTP %d para '%s'.", resp.status_code, slug)
    except Exception as exc:
        log.info("Endpoint leaflets.schwarz falhou para slug '%s': %s", slug, exc)

    for fetcher in (lambda: fetch_direct_html(http, page_url)[0], lambda: fetch_tinyfetch_text(http, page_url)):
        txt = fetcher()
        if not txt:
            continue
        pdfs = [u for u in PDF_URL_RE.findall(txt.replace("\\/", "/")) if is_valid_flyer_pdf_url(u)]
        if pdfs:
            return {
                "chain": "lidl",
                "title": slug.replace("-", " ").strip(),
                "page_url": page_url,
                "pdf_url": pdfs[0],
                "valid_from": "",
                "valid_to": "",
            }
    return None


def discover_lidl_flyers(
    http: httpx.Client,
    chain_cfg: dict,
    known_pages: set[str] | None = None,
    known_pdfs: set[str] | None = None,
) -> tuple[list[dict], int]:
    max_flyers = max(1, int(chain_cfg.get("max_flyers_per_run", 2) or 2))
    k_pages = known_pages or set()
    k_pdfs = known_pdfs or set()
    index_urls = list(
        chain_cfg.get("index_urls")
        or [
            "https://www.lidl.pt/",
            "https://www.lidl.pt/l/pt/folheto",
        ]
    )
    seen_slugs: list[tuple[str, str]] = []
    direct_pdfs: list[str] = []
    visited: set[str] = set()

    def _scan_text(txt: str, src_label: str) -> int:
        added = 0
        if not txt:
            return 0
        for slug, full_u in _extract_lidl_slugs_from_text(txt):
            if not any(s == slug for s, _ in seen_slugs):
                seen_slugs.append((slug, full_u))
                added += 1
        for pdf_u in PDF_URL_RE.findall(txt.replace("\\/", "/")):
            if is_valid_flyer_pdf_url(pdf_u) and pdf_u not in direct_pdfs:
                direct_pdfs.append(pdf_u)
                added += 1
        if added:
            log.info("[Lidl] Encontrados %d candidato(s) em %s.", added, src_label)
        return added

    extra_nav_pages: list[str] = []
    for idx_url in index_urls:
        if len(seen_slugs) >= max_flyers:
            break
        if idx_url in visited:
            continue
        visited.add(idx_url)
        raw_html, final_u, code = fetch_direct_html(http, idx_url)
        visited.add(final_u)
        if code == 404:
            continue
        hits = _scan_text(raw_html, f"HTML direto ({final_u})")
        if len(seen_slugs) >= max_flyers:
            break
        if raw_html and hits == 0:
            for m_nav in LIDL_NAV_FOLHETO_RE.finditer(raw_html.replace("\\/", "/")):
                nav_u = urljoin("https://www.lidl.pt", m_nav.group(0).rstrip("/.,;\"'"))
                if nav_u not in visited and nav_u not in extra_nav_pages:
                    extra_nav_pages.append(nav_u)
        if hits == 0:
            tf_txt = fetch_tinyfetch_text(http, final_u, fmt="markdown")
            _scan_text(tf_txt, f"TinyFetch ({final_u})")

    for nav_u in extra_nav_pages[:2]:
        if seen_slugs or direct_pdfs:
            break
        visited.add(nav_u)
        raw_html, final_u, code = fetch_direct_html(http, nav_u)
        if code == 404:
            continue
        if _scan_text(raw_html, f"Nav HTML ({final_u})") == 0:
            _scan_text(fetch_tinyfetch_text(http, final_u, fmt="markdown"), f"Nav TinyFetch ({final_u})")

    if not seen_slugs and not direct_pdfs:
        search_urls = search_flyer_urls(http, "Lidl Portugal folheto semanal pdf")
        for u in search_urls:
            _scan_text(u, "TinySearch URL")

    flyers: list[dict] = []
    seen_pdfs: set[str] = set()
    skipped_known = 0

    for slug, page_u in seen_slugs:
        if len(flyers) >= max_flyers:
            break
        c_page = canonical_flyer_url(page_u)
        if c_page and c_page in k_pages:
            skipped_known += 1
            log.info("[Lidl] Folheto já processado (page_url) — a saltar sem download: %s", slug)
            continue
        resolved = _resolve_lidl_slug_to_flyer(http, slug, page_u)
        if not resolved:
            continue
        c_pdf = canonical_flyer_url(resolved["pdf_url"])
        if c_pdf and c_pdf in k_pdfs:
            skipped_known += 1
            log.info("[Lidl] Folheto já processado (pdf_url) — a saltar sem download: %s", slug)
            continue
        if c_pdf not in seen_pdfs:
            seen_pdfs.add(c_pdf)
            flyers.append(resolved)

    for pdf_u in direct_pdfs:
        if len(flyers) >= max_flyers:
            break
        c_pdf = canonical_flyer_url(pdf_u)
        if c_pdf and c_pdf in k_pdfs:
            skipped_known += 1
            log.info("[Lidl] Folheto já processado (pdf_url) — a saltar sem download: %s", pdf_u)
            continue
        if c_pdf not in seen_pdfs:
            seen_pdfs.add(c_pdf)
            flyers.append(
                {
                    "chain": "lidl",
                    "title": "Folheto Lidl",
                    "page_url": index_urls[0],
                    "pdf_url": pdf_u,
                    "valid_from": "",
                    "valid_to": "",
                }
            )

    if not flyers and skipped_known == 0:
        log.warning(
            "[Lidl] Diagnóstico descoberta: slugs=%s | nav_pages=%s | direct_pdfs=%s",
            [s for s, _ in seen_slugs[:5]],
            extra_nav_pages[:5],
            direct_pdfs[:5],
        )
    return flyers, skipped_known


def _extract_pages_from_viewer_json(obj, base_url: str) -> tuple[str, list[str], str]:
    """Extrai (pdf_url, page_image_urls, title) de JSONs Publitas, iPaper, FlippingBook ou genéricos."""
    pdf_url = ""
    title = ""
    img_urls: list[str] = []

    def _walk(node) -> None:
        nonlocal pdf_url, title
        if isinstance(node, dict):
            if not title:
                for tk in ("title", "name", "publicationTitle", "displayName"):
                    tv = node.get(tk)
                    if isinstance(tv, str) and 3 <= len(tv.strip()) <= 120:
                        title = tv.strip()
                        break
            if not pdf_url:
                for pk in ("pdfUrl", "pdf_url", "downloadPdfUrl", "pdfDownloadUrl", "download_url", "downloadUrl", "pdf"):
                    pv = node.get(pk)
                    if isinstance(pv, str) and pv.strip():
                        cand = urljoin(base_url, pv.strip())
                        if is_valid_flyer_pdf_url(cand) and (
                            ".pdf" in cand.lower() or "pdf" in pk.lower() or "download" in cand.lower()
                        ):
                            pdf_url = cand
                            break
            imgs = node.get("images")
            if isinstance(imgs, dict):
                for sz in ("at1600", "at1200", "at1000", "at800", "large", "normal", "zoom", "high"):
                    iv = imgs.get(sz)
                    if isinstance(iv, str) and iv.strip():
                        u = urljoin(base_url, iv.strip())
                        if u.startswith(("http://", "https://")) and u not in img_urls:
                            img_urls.append(u)
                            break
            for ik in ("imageUrl", "pageImageUrl", "normalImageUrl", "largeImageUrl", "img", "src"):
                iv = node.get(ik)
                if isinstance(iv, str) and re.search(r"\.(?:jpe?g|png|webp)(?:\?|$)", iv, re.IGNORECASE):
                    u = urljoin(base_url, iv.strip())
                    if u.startswith(("http://", "https://")) and u not in img_urls:
                        img_urls.append(u)
            for v in node.values():
                if isinstance(v, (dict, list)):
                    _walk(v)
        elif isinstance(node, list):
            for el in node:
                if isinstance(el, (dict, list)):
                    _walk(el)

    _walk(obj)
    return pdf_url, img_urls[:MAX_IMAGE_PAGES], title


def _extract_ipaper_pages_from_html(cleaned_html: str) -> list[str]:
    """Deteta padrões iPaper (AwsUrl / ImageBaseUrl + PageCount) para gerar URLs das páginas."""
    m_cnt = re.search(r'"(?:PageCount|pageCount|numPages|totalPages)"\s*:\s*(\d{1,3})', cleaned_html)
    if not m_cnt:
        return []
    page_cnt = int(m_cnt.group(1))
    if not (4 <= page_cnt <= 120):
        return []

    m_aws = re.search(
        r'"(?:AwsUrl|awsUrl|ImageBaseUrl|imageBaseUrl|BaseUrl|baseUrl|cdnUrl)"\s*:\s*"(https?://[^"]+)"',
        cleaned_html,
    )
    if not m_aws:
        return []
    base = m_aws.group(1).rstrip("/")
    if "ipaper" in base.lower() or "cloudfront" in base.lower():
        return [f"{base}/Pages/{n}/Normal.jpg" for n in range(1, min(page_cnt, MAX_IMAGE_PAGES) + 1)]
    return []


def _log_chain_page_diagnostics(chain_label: str, page_url: str, raw_html: str) -> None:
    if not raw_html:
        log.warning("[%s] Diagnóstico %s: HTML vazio.", chain_label, page_url)
        return
    m_title = re.search(r"<title[^>]*>(.*?)</title>", raw_html, re.IGNORECASE | re.DOTALL)
    title_s = " ".join(html.unescape(m_title.group(1)).split())[:80] if m_title else "-"
    low = raw_html.lower()
    hints = [
        kw
        for kw in (
            "ipaper", "ipapercms", "publitas", "flipp", "tjek", "incito", "shopfully",
            "issuu", "flipsnack", "calameo", "flippingbook", "fliphtml5", "yumpu",
            "zmags", "getpdf", "download_pdf", "pdfurl", "data.json", "spreads.json",
            "wp-content", "cloudfront", "azureedge", "blob.core", "demandware",
        )
        if kw in low
    ]
    soup = BeautifulSoup(raw_html, "html.parser")
    scripts = [str(s.get("src") or "").strip() for s in soup.select("script[src]") if s.get("src")][:6]
    iframes = [str(f.get("src") or f.get("data-src") or "").strip() for f in soup.select("iframe")][:3]
    ext_urls = []
    for u in re.findall(r"https?://[^\s\"'<>\\)]+", raw_html.replace("\\/", "/")):
        if any(
            skip in u.lower()
            for skip in ("w3.org", "googleapis.com/css", "fonts.gstatic", "googletagmanager", "facebook", "google-analytics")
        ):
            continue
        if u not in ext_urls:
            ext_urls.append(u[:120])
        if len(ext_urls) >= 8:
            break
    log.warning(
        "[%s] Diagnóstico %s: len=%d | title='%s' | hints=%s | iframes=%s | scripts=%s | urls=%s",
        chain_label,
        page_url,
        len(raw_html),
        title_s,
        hints,
        iframes,
        scripts,
        ext_urls,
    )


def _extract_sfcc_web_catalog_lines(http: httpx.Client, page_url: str, raw_html: str) -> list[str]:
    """Extrai linhas estruturadas de produtos de páginas de folheto web (ex.: Auchan Salesforce Commerce Cloud)."""
    if not raw_html:
        return []

    html_sources = [raw_html]
    # Look for Demandware/SFCC Search-IncludeSearchShow?cgid=... grid endpoint to pull more items cleanly
    m_cgid = re.search(
        r"(https?://[^\"'\s<>]+/Search-IncludeSearchShow\?[^\"'\s<>]*cgid=([A-Za-z0-9_-]+))",
        raw_html.replace("\\/", "/"),
        re.IGNORECASE,
    )
    if m_cgid:
        cgid = m_cgid.group(2)
        base_sfcc = html.unescape(m_cgid.group(1)).split("?", 1)[0]
        grid_base = base_sfcc.replace("Search-IncludeSearchShow", "Search-UpdateGrid")
        for grid_url in (
            f"{base_sfcc}?cgid={cgid}&start=0&sz=120",
            f"{grid_base}?cgid={cgid}&start=0&sz=120",
        ):
            g_html, _, g_code = fetch_direct_html(http, grid_url)
            if g_code == 200 and len(g_html) > 1000 and PRICE_EURO_RE.search(g_html):
                log.info("[Auchan] Grelha web SFCC carregada (%s, %d bytes).", cgid, len(g_html))
                html_sources = [g_html]
                break

    lines: list[str] = []
    seen_lines: set[str] = set()

    def _add_line(txt: str) -> None:
        clean = " ".join(txt.split()).strip()
        if len(clean) < 6 or not PRICE_EURO_RE.search(clean):
            return
        k = normalize_text(clean)[:90]
        if k not in seen_lines:
            seen_lines.add(k)
            lines.append(clean[:220])

    for doc_html in html_sources:
        soup = BeautifulSoup(doc_html, "html.parser")

        # 1. Try explicit SFCC / GTM product tile attributes
        tile_els = soup.select(
            "[data-gtm], .auc-product-tile, .product-tile, [data-pid], .product-item, article[class*='product']"
        )
        for el in tile_els:
            gtm_raw = el.get("data-gtm") or el.get("data-product") or el.get("data-item")
            gtm_parts: list[str] = []
            if gtm_raw and str(gtm_raw).strip().startswith("{"):
                try:
                    g = json.loads(html.unescape(str(gtm_raw)))
                    if isinstance(g, dict):
                        nm = str(g.get("name") or g.get("item_name") or "").strip()
                        br = str(g.get("brand") or g.get("item_brand") or "").strip()
                        pr = g.get("price") or g.get("item_price")
                        cat = str(g.get("category") or g.get("item_category") or "").strip()
                        if nm and pr is not None and to_float(pr, 0.0) > 0:
                            gtm_parts.append(f"{br + ' ' if br and br.lower() not in nm.lower() else ''}{nm}")
                            gtm_parts.append(f"Promo: {to_float(pr):.2f} €")
                            if cat:
                                gtm_parts.append(f"Cat: {cat}")
                except Exception:
                    pass
            tile_txt = " | ".join(t.strip() for t in el.stripped_strings if t.strip())
            if gtm_parts:
                # Append unit price / old price info from visible tile text if present
                extra_prices = PRICE_EURO_RE.findall(tile_txt)
                unit_m = re.search(r"\d+(?:[.,]\d+)?\s*€\s*/\s*(?:kg|l|un|dose|lt)\b", tile_txt, re.IGNORECASE)
                if unit_m:
                    gtm_parts.append(unit_m.group(0))
                if len(extra_prices) >= 2:
                    gtm_parts.append(f"Preços visíveis: {', '.join(dict.fromkeys(extra_prices[:3]))}")
                _add_line(" | ".join(gtm_parts))
            elif tile_txt and PRICE_EURO_RE.search(tile_txt):
                _add_line(tile_txt)

        # 2. Try JSON-LD Product / ItemList
        if len(lines) < 5:
            for sc in soup.select('script[type="application/ld+json"]'):
                raw_ld = sc.string or sc.get_text()
                if not raw_ld:
                    continue
                try:
                    ld_obj = json.loads(raw_ld)
                except Exception:
                    continue
                items_ld = []
                if isinstance(ld_obj, dict):
                    if isinstance(ld_obj.get("itemListElement"), list):
                        items_ld = ld_obj["itemListElement"]
                    elif str(ld_obj.get("@type", "")).lower() == "product":
                        items_ld = [ld_obj]
                elif isinstance(ld_obj, list):
                    items_ld = ld_obj
                for it in items_ld:
                    if not isinstance(it, dict):
                        continue
                    prod = it.get("item") if isinstance(it.get("item"), dict) else it
                    nm = str(prod.get("name") or "").strip()
                    br = prod.get("brand")
                    br_s = str(br.get("name") if isinstance(br, dict) else (br or "")).strip()
                    off = prod.get("offers")
                    if isinstance(off, list) and off:
                        off = off[0]
                    pr = to_float(off.get("price"), 0.0) if isinstance(off, dict) else 0.0
                    if nm and pr > 0:
                        _add_line(f"{br_s + ' ' if br_s else ''}{nm} | {pr:.2f} €")

    return lines[:300]


def _resolve_viewer_flyer_source(
    http: httpx.Client,
    chain_key: str,
    chain_label: str,
    page_url: str,
    depth: int = 0,
    log_diag: bool = False,
) -> dict | None:
    """Resolve uma página de folheto (iPaper, Publitas, Flipsnack, WordPress, SFCC Web) para PDF, imagens ou texto."""
    raw_html, final_u, code = fetch_direct_html(http, page_url)
    if code == 404:
        return None
    base_u = final_u.split("?", 1)[0].rstrip("/")
    title = _format_slug_title(base_u, chain_key, chain_label)

    def _inspect_text(content: str, ref_url: str) -> tuple[str, list[str], str, list[str]]:
        if not content:
            return "", [], "", []
        cleaned = content.replace("\\/", "/")
        found_title = ""
        m_t = re.search(r"<title[^>]*>(.*?)</title>", content, re.IGNORECASE | re.DOTALL)
        if m_t:
            t_clean = " ".join(html.unescape(m_t.group(1)).split()).strip()
            if t_clean and len(t_clean) <= 120:
                found_title = t_clean

        # 1. Direct PDF links (absolute & relative)
        for u in PDF_URL_RE.findall(cleaned):
            if is_valid_flyer_pdf_url(u):
                return u, [], found_title, []
        for rel in REL_PDF_URL_RE.findall(cleaned):
            cand = urljoin(ref_url, html.unescape(rel))
            if is_valid_flyer_pdf_url(cand):
                return cand, [], found_title, []

        # 2. Explicit JSON/HTML PDF attributes
        for pat in (
            r'["\']([^"\']*(?:GetPDF\.ashx|download_pdf)[^"\']*)["\']',
            r'"(?:pdfUrl|pdf_url|downloadPdfUrl|pdfDownloadUrl|PdfUrl)"\s*:\s*"([^"]+)"',
            r'data-(?:pdf|file|url)=["\']([^"\']+\.pdf(?:\?[^"\']*)?)["\']',
        ):
            m_p = re.search(pat, cleaned, re.IGNORECASE)
            if m_p:
                cand = urljoin(ref_url, html.unescape(m_p.group(1)))
                if is_valid_flyer_pdf_url(cand):
                    return cand, [], found_title, []

        # 3. Embedded iPaper page images
        ipaper_imgs = _extract_ipaper_pages_from_html(cleaned)
        if ipaper_imgs:
            return "", ipaper_imgs, found_title, []

        # 4. Embedded iframes, objects, embeds or external viewer URLs (ignoring static assets like .svg!)
        child_viewers: list[str] = []
        if "<" in content and ">" in content:
            soup = BeautifulSoup(content, "html.parser")
            for tag in soup.select("iframe[src], iframe[data-src], embed[src], object[data]"):
                src_u = str(tag.get("src") or tag.get("data-src") or tag.get("data") or "").strip()
                if not src_u:
                    continue
                full_c = urljoin(ref_url, src_u)
                if full_c.lower().split("?", 1)[0].endswith(".pdf") and is_valid_flyer_pdf_url(full_c):
                    return full_c, [], found_title, []
                if is_static_asset_url(full_c):
                    continue
                if full_c.startswith(("http://", "https://")) and full_c.rstrip("/") != ref_url.rstrip("/"):
                    c_host = urlparse(full_c).netloc.lower()
                    if not NON_FLYER_HOST_RE.search(c_host) and full_c not in child_viewers:
                        child_viewers.append(full_c)

        for m_v in VIEWER_EMBED_URL_RE.finditer(cleaned):
            v_u = html.unescape(m_v.group(0)).rstrip(".,);]>\"'")
            if not is_static_asset_url(v_u) and v_u.rstrip("/") != ref_url.rstrip("/") and v_u not in child_viewers:
                child_viewers.append(v_u)

        # 5. Embedded JSON config URLs
        for m_j in re.finditer(
            r'["\']([^"\']*(?:data|spreads|pages|publication|config|manifest)\.json(?:\?[^"\']*)?)["\']',
            cleaned,
            re.IGNORECASE,
        ):
            j_u = urljoin(ref_url, html.unescape(m_j.group(1)))
            if j_u.startswith(("http://", "https://")) and j_u not in child_viewers:
                child_viewers.append(j_u)

        return "", [], found_title, child_viewers

    pdf_u, img_urls, found_t, children = _inspect_text(raw_html, final_u)
    if found_t and not _is_generic_flyer_title(found_t, chain_label):
        title = found_t
    if pdf_u:
        return {
            "chain": chain_key,
            "title": title,
            "page_url": final_u,
            "pdf_url": pdf_u,
            "valid_from": "",
            "valid_to": "",
        }
    if img_urls:
        return {
            "chain": chain_key,
            "title": title,
            "page_url": final_u,
            "page_image_urls": img_urls,
            "valid_from": "",
            "valid_to": "",
        }

    # 5b. SFCC / Demandware web catalog fast-path (avoids 6 unnecessary 404 PDF probes on Auchan pages)
    if raw_html and ("demandware" in raw_html.lower() or "search-includesearchshow" in raw_html.lower()):
        web_lines = _extract_sfcc_web_catalog_lines(http, final_u, raw_html)
        if len(web_lines) >= 5:
            log.info("[%s] Extraídas %d linhas de catálogo web HTML em %s.", chain_label, len(web_lines), final_u)
            return {
                "chain": chain_key,
                "title": title,
                "page_url": final_u,
                "web_text_lines": web_lines,
                "valid_from": "",
                "valid_to": "",
            }

    # 6. Direct probes for custom-domain flyer platforms (skip probing on .html/.php pages that aren't viewer paths)
    probe_base = base_u.split("/page/", 1)[0].rstrip("/")
    if not probe_base.lower().endswith((".html", ".htm", ".php", ".aspx")):
        for pdf_probe in (
            f"{probe_base}/GetPDF.ashx",
            f"{probe_base}/download_pdf",
            f"{probe_base}/pdf",
            f"{probe_base}/files/assets/common/downloads/publication.pdf",
        ):
            resolved_pdf = _probe_pdf_url(http, pdf_probe)
            if resolved_pdf:
                log.info("[%s] PDF encontrado via probe direto: %s", chain_label, resolved_pdf)
                return {
                    "chain": chain_key,
                    "title": title,
                    "page_url": final_u,
                    "pdf_url": resolved_pdf,
                    "valid_from": "",
                    "valid_to": "",
                }

        json_candidates = [
            f"{probe_base}/data.json",
            f"{probe_base}/spreads.json",
        ] + [c for c in children if ".json" in c.lower()]
    else:
        json_candidates = [c for c in children if ".json" in c.lower()]

    seen_j: set[str] = set()
    for j_url in json_candidates:
        if j_url in seen_j:
            continue
        seen_j.add(j_url)
        try:
            rj = http.get(j_url, timeout=10)
            if rj.status_code == 200 and "json" in str(rj.headers.get("content-type") or "").lower():
                j_pdf, j_imgs, j_title = _extract_pages_from_viewer_json(rj.json(), probe_base + "/")
                if j_pdf:
                    log.info("[%s] PDF encontrado via JSON %s -> %s", chain_label, j_url, j_pdf)
                    return {
                        "chain": chain_key,
                        "title": j_title or title,
                        "page_url": final_u,
                        "pdf_url": j_pdf,
                        "valid_from": "",
                        "valid_to": "",
                    }
                if len(j_imgs) >= 4:
                    log.info("[%s] %d imagens de página encontradas via JSON %s", chain_label, len(j_imgs), j_url)
                    return {
                        "chain": chain_key,
                        "title": j_title or title,
                        "page_url": final_u,
                        "page_image_urls": j_imgs,
                        "valid_from": "",
                        "valid_to": "",
                    }
        except Exception:
            pass

    # 7. Follow embedded viewer/iframe once (depth == 0) — KEEP specific child page_url if parent is a rolling alias!
    if depth == 0:
        for child_u in [c for c in children if ".json" not in c.lower()][:2]:
            child_res = _resolve_viewer_flyer_source(
                http, chain_key, chain_label, child_u, depth=1, log_diag=False
            )
            if child_res:
                if ROLLING_PAGE_SLUG_RE.search(final_u):
                    # Preserve specific child flyer URL (e.g., folhetos.aldi.pt/2026/s53/...) for clean weekly dedup
                    pass
                else:
                    child_res["page_url"] = final_u
                return child_res

    # 8. SFCC / Demandware web catalog extraction (e.g., Auchan web flyers without PDF)
    if raw_html and ("demandware" in raw_html.lower() or chain_key == "auchan"):
        web_lines = _extract_sfcc_web_catalog_lines(http, final_u, raw_html)
        if len(web_lines) >= 5:
            log.info("[%s] Extraídas %d linhas de catálogo web HTML em %s.", chain_label, len(web_lines), final_u)
            return {
                "chain": chain_key,
                "title": title,
                "page_url": final_u,
                "web_text_lines": web_lines,
                "valid_from": "",
                "valid_to": "",
            }

    # 9. TinyFetch fallback (try HTML format first so URLs/scripts/images are preserved)
    tf_txt = fetch_tinyfetch_text(http, final_u, fmt="html")
    if not tf_txt:
        tf_txt = fetch_tinyfetch_text(http, final_u, fmt="markdown")
    if tf_txt:
        tf_pdf, tf_imgs, tf_t, tf_children = _inspect_text(tf_txt, final_u)
        if tf_pdf:
            return {
                "chain": chain_key,
                "title": (tf_t if tf_t and not _is_generic_flyer_title(tf_t, chain_label) else title),
                "page_url": final_u,
                "pdf_url": tf_pdf,
                "valid_from": "",
                "valid_to": "",
            }
        if len(tf_imgs) >= 4:
            return {
                "chain": chain_key,
                "title": (tf_t if tf_t and not _is_generic_flyer_title(tf_t, chain_label) else title),
                "page_url": final_u,
                "page_image_urls": tf_imgs,
                "valid_from": "",
                "valid_to": "",
            }
        if depth == 0:
            for child_u in [c for c in tf_children if ".json" not in c.lower()][:2]:
                child_res = _resolve_viewer_flyer_source(
                    http, chain_key, chain_label, child_u, depth=1, log_diag=False
                )
                if child_res:
                    if not ROLLING_PAGE_SLUG_RE.search(final_u):
                        child_res["page_url"] = final_u
                    return child_res

        rendered_imgs = [
            u
            for u in dict.fromkeys(ABS_IMG_URL_RE.findall(tf_txt.replace("\\/", "/")))
            if any(
                tok in u.lower()
                for tok in ("page", "pag", "folheto", "leaflet", "spread", "publitas", "ipaper", "flipsnack")
            )
            and not any(bad in u.lower() for bad in ("logo", "icon", "avatar", "thumb", "favicon", "banner"))
        ]
        if len(rendered_imgs) >= 4:
            log.info("[%s] %d imagens de página extraídas via TinyFetch em %s.", chain_label, len(rendered_imgs), final_u)
            return {
                "chain": chain_key,
                "title": (tf_t if tf_t and not _is_generic_flyer_title(tf_t, chain_label) else title),
                "page_url": final_u,
                "page_image_urls": rendered_imgs[:MAX_IMAGE_PAGES],
                "valid_from": "",
                "valid_to": "",
            }

    if log_diag:
        _log_chain_page_diagnostics(chain_label, final_u, raw_html)
    return None


def _flyer_subpage_priority(url: str, priority_keywords: list[str] | None = None) -> tuple[int, str]:
    low = url.lower()
    if "semanal" in low or "desta-semana" in low or "esta-semana" in low or "semana" in low:
        prio = 0
    elif priority_keywords and any(kw in low for kw in priority_keywords):
        prio = 1
    elif any(tok in low for tok in ("frescos", "hiper", "modelo", "bom-dia", "bomdia", "super", "ofertas", "folheto")):
        prio = 2
    else:
        prio = 3
    m_ym = re.search(r"/(20\d{2})/(\d{2})/", low)
    ym_sort = f"{9999 - int(m_ym.group(1)):04d}-{99 - int(m_ym.group(2)):02d}" if m_ym else "9999-99"
    return (prio, ym_sort)


def _extract_chain_candidates(
    content: str,
    base_url: str,
    index_canon_set: set[str],
    priority_keywords: list[str] | None = None,
) -> tuple[list[str], list[str]]:
    pdfs: list[str] = []
    sub_pages: list[str] = []
    if not content:
        return pdfs, sub_pages

    base_host = urlparse(base_url).netloc.lower().removeprefix("www.")
    base_root = ".".join(base_host.split(".")[-2:]) if "." in base_host else base_host
    cleaned = content.replace("\\/", "/")

    def _add_pdf(u: str) -> None:
        if is_valid_flyer_pdf_url(u) and u not in pdfs:
            pdfs.append(u)

    def _add_sub(u: str) -> None:
        u_clean = html.unescape(u).split("#", 1)[0].rstrip(".,);]>\"'")
        if not u_clean.startswith(("http://", "https://")):
            return
        if canonical_flyer_url(u_clean) in index_canon_set:
            return
        if u_clean.lower().split("?", 1)[0].endswith(".pdf"):
            _add_pdf(u_clean)
            return
        if is_static_asset_url(u_clean):
            return
        if SKIP_FLYER_SLUG_RE.search(u_clean):
            return
        u_host = urlparse(u_clean).netloc.lower()
        if NON_FLYER_HOST_RE.search(u_host):
            return
        if u_clean not in sub_pages:
            sub_pages.append(u_clean)

    for pdf_u in PDF_URL_RE.findall(cleaned):
        _add_pdf(pdf_u)
    for rel_pdf in REL_PDF_URL_RE.findall(cleaned):
        _add_pdf(urljoin(base_url, html.unescape(rel_pdf)))

    for m in VIEWER_EMBED_URL_RE.finditer(cleaned):
        _add_sub(m.group(0))

    if "<" in content and ">" in content:
        soup = BeautifulSoup(content, "html.parser")
        for tag in soup.select("iframe[src], iframe[data-src], embed[src], object[data]"):
            src_u = str(tag.get("src") or tag.get("data-src") or tag.get("data") or "").strip()
            if src_u:
                _add_sub(urljoin(base_url, src_u))
        for a in soup.select("a[href]"):
            href = str(a.get("href") or "").strip()
            if not href or href.startswith(("javascript:", "mailto:", "tel:", "#")):
                continue
            full_u = urljoin(base_url, href)
            if full_u.lower().split("?", 1)[0].endswith(".pdf"):
                _add_pdf(full_u)
                continue
            a_host = urlparse(full_u).netloc.lower().removeprefix("www.")
            if VIEWER_EMBED_URL_RE.match(full_u):
                _add_sub(full_u)
            elif base_root and (a_host == base_root or a_host.endswith("." + base_root)):
                path_low = urlparse(full_u).path.lower()
                if SAME_SITE_FLYER_PATH_RE.search(path_low) and len(path_low.strip("/").split("/")) >= 2:
                    _add_sub(full_u)
    else:
        for m_u in re.finditer(r"https?://[^\s\"'<>\\)]+", cleaned):
            cand = m_u.group(0).rstrip(".,);]>\"'")
            c_host = urlparse(cand).netloc.lower().removeprefix("www.")
            if cand.lower().split("?", 1)[0].endswith(".pdf"):
                _add_pdf(cand)
            elif VIEWER_EMBED_URL_RE.match(cand):
                _add_sub(cand)
            elif base_root and (c_host == base_root or c_host.endswith("." + base_root)):
                path_low = urlparse(cand).path.lower()
                if SAME_SITE_FLYER_PATH_RE.search(path_low) and len(path_low.strip("/").split("/")) >= 2:
                    _add_sub(cand)

    sub_pages.sort(key=lambda u: _flyer_subpage_priority(u, priority_keywords))
    return pdfs, sub_pages


def discover_generic_flyers(
    http: httpx.Client,
    chain_key: str,
    chain_cfg: dict,
    known_pages: set[str] | None = None,
    known_pdfs: set[str] | None = None,
    pdf_meta: dict[str, dict] | None = None,
) -> tuple[list[dict], int]:
    chain_label = str(chain_cfg.get("name") or chain_key.title()).strip()
    max_flyers = max(1, int(chain_cfg.get("max_flyers_per_run", 1) or 1))
    k_pages = known_pages or set()
    k_pdfs = known_pdfs or set()
    p_meta = pdf_meta or {}
    index_urls = list(chain_cfg.get("index_urls") or [])
    search_queries = list(chain_cfg.get("search_queries") or [f"{chain_label} Portugal folheto semanal pdf"])
    priority_keywords = [normalize_text(k) for k in (chain_cfg.get("priority_keywords") or []) if k]

    index_canon_set = {canonical_flyer_url(u) for u in index_urls if canonical_flyer_url(u)}
    direct_pdfs: list[tuple[str, str]] = []
    sub_pages: list[str] = []
    visited: set[str] = set()
    last_raw_html = ""
    last_final_u = ""

    for idx_url in index_urls:
        if idx_url in visited:
            continue
        visited.add(idx_url)
        raw_html, final_u, code = fetch_direct_html(http, idx_url)
        if code == 404:
            visited.add(final_u)
            continue
        c_idx = canonical_flyer_url(idx_url)
        c_fin = canonical_flyer_url(final_u)
        # If an index/rolling URL redirected directly to a specific flyer viewer page (e.g., Aldi esta-semana.html -> folhetos.aldi.pt/2026/s53/...),
        # treat final_u as the flyer candidate itself so Layer 1 dedup & GetPDF.ashx run directly on it!
        if (
            c_fin
            and c_fin != c_idx
            and not is_static_asset_url(final_u)
            and (VIEWER_EMBED_URL_RE.match(final_u) or ROLLING_PAGE_SLUG_RE.search(idx_url))
        ):
            if final_u not in sub_pages:
                sub_pages.append(final_u)
            break
        visited.add(final_u)
        if raw_html:
            last_raw_html, last_final_u = raw_html, final_u
        if c_fin:
            index_canon_set.add(c_fin)

        p_html, s_html = _extract_chain_candidates(raw_html, final_u, index_canon_set, priority_keywords)
        for p in p_html:
            if not any(x == p for x, _ in direct_pdfs):
                direct_pdfs.append((p, final_u))
        for s in s_html:
            if s not in visited and s not in sub_pages:
                sub_pages.append(s)

        if not direct_pdfs and not sub_pages:
            log.info("[%s] HTML direto sem links de folheto válidos em %s — a renderizar com TinyFetch.", chain_label, final_u)
            tf_txt = fetch_tinyfetch_text(http, final_u, fmt="html")
            if not tf_txt:
                tf_txt = fetch_tinyfetch_text(http, final_u, fmt="markdown")
            p_tf, s_tf = _extract_chain_candidates(tf_txt, final_u, index_canon_set, priority_keywords)
            for p in p_tf:
                if not any(x == p for x, _ in direct_pdfs):
                    direct_pdfs.append((p, final_u))
            for s in s_tf:
                if s not in visited and s not in sub_pages:
                    sub_pages.append(s)

        if direct_pdfs or sub_pages:
            break

    # Search fallback when official index URLs returned no candidates
    if not direct_pdfs and not sub_pages:
        allowed_roots = {
            ".".join(urlparse(u).netloc.lower().removeprefix("www.").split(".")[-2:])
            for u in index_urls
            if urlparse(u).netloc
        }
        for q in search_queries[:2]:
            for u in search_flyer_urls(http, q):
                u_low = u.lower()
                if u_low.split("?", 1)[0].endswith(".pdf") and is_valid_flyer_pdf_url(u):
                    if not any(p == u for p, _ in direct_pdfs):
                        direct_pdfs.append((u, u))
                    continue
                if SKIP_FLYER_SLUG_RE.search(u) or is_static_asset_url(u):
                    continue
                u_host = urlparse(u).netloc.lower().removeprefix("www.")
                if NON_FLYER_HOST_RE.search(u_host):
                    continue
                is_viewer = bool(VIEWER_EMBED_URL_RE.match(u))
                is_official = any(u_host == r or u_host.endswith("." + r) for r in allowed_roots)
                if (is_viewer or is_official) and u not in visited and u not in sub_pages:
                    sub_pages.append(u)
            if direct_pdfs or sub_pages:
                break

    sub_pages.sort(key=lambda u: _flyer_subpage_priority(u, priority_keywords))
    flyers: list[dict] = []
    seen_sources: set[str] = set()
    skipped_known = 0

    for pdf_u, page_u in direct_pdfs:
        if len(flyers) >= max_flyers:
            break
        c_pdf = canonical_flyer_url(pdf_u)
        head_meta: dict = {}
        if c_pdf and c_pdf in k_pdfs:
            if is_rolling_pdf_url(pdf_u, chain_cfg):
                same, head_meta = rolling_pdf_unchanged(http, pdf_u, p_meta.get(c_pdf))
                if same:
                    skipped_known += 1
                    log.info("[%s] PDF fixo inalterado (HEAD ETag/Last-Modified) — a saltar sem download: %s", chain_label, pdf_u)
                    continue
                log.info("[%s] PDF fixo possivelmente atualizado — a validar SHA-256: %s", chain_label, pdf_u)
            else:
                skipped_known += 1
                log.info("[%s] Folheto já processado (pdf_url) — a saltar sem download: %s", chain_label, pdf_u)
                continue
        if c_pdf not in seen_sources:
            seen_sources.add(c_pdf)
            flyers.append(
                {
                    "chain": chain_key,
                    "title": _format_slug_title(pdf_u, chain_key, chain_label),
                    "page_url": page_u,
                    "pdf_url": pdf_u,
                    "pdf_head_meta": head_meta,
                    "valid_from": "",
                    "valid_to": "",
                }
            )

    consecutive_failures = 0
    probed_new = 0
    for sub_u in sub_pages[: max_flyers + 2]:
        if len(flyers) >= max_flyers:
            break
        if sub_u in visited:
            continue
        visited.add(sub_u)
        c_page = canonical_flyer_url(sub_u)
        if c_page and c_page in k_pages and not ROLLING_PAGE_SLUG_RE.search(c_page):
            skipped_known += 1
            log.info("[%s] Folheto já processado (page_url) — a saltar sem download: %s", chain_label, sub_u)
            continue
        probed_new += 1
        resolved = _resolve_viewer_flyer_source(
            http, chain_key, chain_label, sub_u, depth=0, log_diag=(probed_new == 1)
        )
        if resolved:
            res_page = canonical_flyer_url(str(resolved.get("page_url") or ""))
            if res_page and res_page in k_pages and not ROLLING_PAGE_SLUG_RE.search(res_page):
                skipped_known += 1
                log.info("[%s] Folheto já processado (page_url resolvido) — a saltar sem download: %s", chain_label, resolved.get("page_url"))
                continue
            res_pdf = str(resolved.get("pdf_url") or "")
            c_pdf = canonical_flyer_url(res_pdf)
            if c_pdf and c_pdf in k_pdfs:
                if is_rolling_pdf_url(res_pdf, chain_cfg):
                    same, head_meta = rolling_pdf_unchanged(http, res_pdf, p_meta.get(c_pdf))
                    if same:
                        skipped_known += 1
                        log.info("[%s] PDF fixo inalterado (HEAD) — a saltar sem download: %s", chain_label, res_pdf)
                        continue
                    resolved["pdf_head_meta"] = head_meta
                else:
                    skipped_known += 1
                    log.info("[%s] Folheto já processado (pdf_url) — a saltar sem download: %s", chain_label, sub_u)
                    continue
            src_key = (
                c_pdf
                or "|".join(resolved.get("page_image_urls") or [])
                or (res_page if resolved.get("web_text_lines") else "")
            )
            if src_key and src_key not in seen_sources:
                seen_sources.add(src_key)
                flyers.append(resolved)
                consecutive_failures = 0
        else:
            consecutive_failures += 1
            if consecutive_failures >= 2 and not flyers:
                log.warning("[%s] 2 páginas consecutivas sem fonte extraível — a parar tentativas.", chain_label)
                break

    if not flyers and skipped_known == 0:
        if last_raw_html and not sub_pages:
            _log_chain_page_diagnostics(chain_label, last_final_u, last_raw_html)
        log.warning(
            "[%s] Diagnóstico descoberta: direct_pdfs=%s | sub_pages=%s",
            chain_label,
            [p for p, _ in direct_pdfs[:5]],
            sub_pages[:6],
        )
    return flyers, skipped_known


def download_pdf_bytes(http: httpx.Client, pdf_url: str) -> tuple[bytes | None, dict]:
    try:
        with http.stream("GET", pdf_url, timeout=45) as resp:
            if resp.status_code != 200:
                log.warning("Download PDF falhou (%d): %s", resp.status_code, pdf_url)
                return None, {}
            resp_meta = {
                "etag": str(resp.headers.get("etag") or "").strip(),
                "last_modified": str(resp.headers.get("last-modified") or "").strip(),
                "content_length": str(resp.headers.get("content-length") or "").strip(),
            }
            chunks: list[bytes] = []
            total = 0
            for chunk in resp.iter_bytes():
                if not chunk:
                    continue
                total += len(chunk)
                if total > MAX_PDF_BYTES:
                    log.warning("PDF excede %d MB — ignorado: %s", MAX_PDF_BYTES // (1024 * 1024), pdf_url)
                    return None, {}
                chunks.append(chunk)
            data = b"".join(chunks)
            if not data.startswith(b"%PDF-"):
                log.warning("Ficheiro descarregado não é PDF válido: %s", pdf_url)
                return None, {}
            if not resp_meta["content_length"]:
                resp_meta["content_length"] = str(len(data))
            return data, resp_meta
    except Exception as exc:
        log.warning("Erro ao descarregar PDF %s: %s", pdf_url, exc)
        return None, {}


def _detect_image_mime(img_bytes: bytes) -> str:
    if img_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if img_bytes.startswith(b"RIFF") and img_bytes[8:12] == b"WEBP":
        return "image/webp"
    return "image/jpeg"


def download_page_images(http: httpx.Client, urls: list[str]) -> list[tuple[int, bytes, str]]:
    pages: list[tuple[int, bytes, str]] = []
    for idx, u in enumerate(urls[:MAX_IMAGE_PAGES], 1):
        try:
            resp = http.get(u, timeout=15)
            if resp.status_code == 200 and len(resp.content) > 5000:
                pages.append((idx, resp.content, _detect_image_mime(resp.content)))
            elif resp.status_code == 404 and idx > 4:
                break
        except Exception:
            continue
    return pages


def split_pdf_into_chunks(pdf_bytes: bytes, pages_per_chunk: int = 8) -> tuple[int, list[tuple[int, int, bytes]]]:
    """Divide o PDF em blocos de N páginas (1-indexed), reduzindo o bloco se exceder MAX_INLINE_CHUNK_BYTES."""
    reader = PdfReader(io.BytesIO(pdf_bytes))
    total_pages = len(reader.pages)
    if total_pages == 0:
        return 0, []

    step = max(1, int(pages_per_chunk))
    chunks: list[tuple[int, int, bytes]] = []
    idx = 0
    while idx < total_pages:
        cur_step = min(step, total_pages - idx)
        while cur_step >= 1:
            writer = PdfWriter()
            for p_i in range(idx, idx + cur_step):
                writer.add_page(reader.pages[p_i])
            buf = io.BytesIO()
            writer.write(buf)
            chunk_bytes = buf.getvalue()
            if len(chunk_bytes) <= MAX_INLINE_CHUNK_BYTES or cur_step == 1:
                chunks.append((idx + 1, idx + cur_step, chunk_bytes))
                break
            cur_step = max(1, cur_step // 2)
        idx += cur_step
    return total_pages, chunks


def parse_json_response(raw: str) -> dict | None:
    cleaned = re.sub(r"<think>.*?</think>", "", str(raw or ""), flags=re.DOTALL | re.IGNORECASE).strip()
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.IGNORECASE).strip()
    m = re.search(r"\{.*\}", cleaned, re.DOTALL)
    if m:
        try:
            return json.loads(m.group(0))
        except json.JSONDecodeError:
            pass
    # Salvage complete item objects from truncated {"artigos": [{...}, {...}, ... responses
    m_arr = re.search(r'"artigos"\s*:\s*\[', cleaned)
    if not m_arr:
        return None
    decoder = json.JSONDecoder()
    pos = m_arr.end()
    n = len(cleaned)
    salvaged: list[dict] = []
    while pos < n:
        while pos < n and cleaned[pos] in " \t\r\n,":
            pos += 1
        if pos >= n or cleaned[pos] != "{":
            break
        try:
            obj, end_pos = decoder.raw_decode(cleaned, pos)
            if isinstance(obj, dict):
                salvaged.append(obj)
            pos = end_pos
        except json.JSONDecodeError:
            break
    if salvaged:
        log.info("JSON truncado recuperado parcialmente (%d artigos válidos).", len(salvaged))
        return {"artigos": salvaged}
    return None


def _build_extraction_prompt(chain_label: str, page_start: int, page_end: int) -> str:
    return f"""Analisa estas páginas ({page_start} a {page_end}) do folheto promocional do supermercado {chain_label} em Portugal.
Extrai TODOS os produtos com preço visível e claro nestas páginas. Ignora páginas puramente institucionais, receitas sem preço ou anúncios sem produto concreto.

Regras obrigatórias de extração:
1. `produto`: nome claro e objetivo do artigo em português de Portugal (sem frases promocionais).
2. `marca`: marca do produto (ex.: "Oliveira da Serra", "Skip", "Milbona", "Parkside", "Continente"; deixa "" se for fresco a granel sem marca).
3. `categoria`: exatamente uma de `mercearia`, `frescos`, `higiene`, `limpeza`, `bebidas`, `bebe`, `animais`, `bazar`.
4. `preco_promo_eur`: preço pago na caixa em EUR.
5. `preco_efetivo_eur`: custo líquido final após desconto em cartão/app (ex.: se custa 10,00 € com 50% em Cartão Continente/Poupa Mais/Clube Auchan, `preco_promo_eur` = 10.00 e `preco_efetivo_eur` = 5.00; se for desconto direto ou preço normal do folheto, ambos iguais).
6. `pvp_eur`: preço riscado/anterior em EUR se visível (ou 0.0).
7. `condicao`: `direto` (desconto direto / preço folheto), `cartao` (desconto em cartão de fidelização), `app` (cupão de app) ou `leve_pague` (leve 2 pague 1, 2.ª unidade -50%, etc. — neste caso regista o custo total e a quantidade total das unidades obrigatórias).
8. `qtd_valor` e `qtd_unidade`: quantidade TOTAL correspondente a `preco_efetivo_eur` (ex.: pack 6×1,5 L -> `qtd_valor`: 9.0, `qtd_unidade`: "l"; 750 ml -> 750, "ml"; 72 doses -> 72, "dose"; frango ao kg -> 1.0, "kg"; fritadeira -> 1, "un"). Unidades válidas: `kg`, `g`, `l`, `ml`, `cl`, `dl`, `dose`, `un`.
9. `pagina`: número real da página no folheto ({page_start} a {page_end}).

Responde APENAS com JSON válido:
{{
  "artigos": [
    {{
      "produto": "Azeite Virgem Extra Clássico",
      "marca": "Oliveira da Serra",
      "categoria": "mercearia",
      "preco_promo_eur": 5.99,
      "preco_efetivo_eur": 5.99,
      "pvp_eur": 10.99,
      "condicao": "direto",
      "qtd_valor": 750,
      "qtd_unidade": "ml",
      "pagina": {page_start}
    }}
  ]
}}"""


def _call_gemini_extract(
    client: genai.Client,
    models: list[str],
    disabled_models: set[str],
    contents: list,
    page_start: int,
    page_end: int,
) -> list[dict]:
    for model_name in models:
        if model_name in disabled_models:
            continue
        try:
            resp = client.models.generate_content(
                model=model_name,
                contents=contents,
                config=types.GenerateContentConfig(
                    temperature=0.1,
                    max_output_tokens=16384,
                    response_mime_type="application/json",
                ),
            )
            parsed = parse_json_response((resp.text or "").strip())
            if isinstance(parsed, dict) and isinstance(parsed.get("artigos"), list):
                return [it for it in parsed["artigos"] if isinstance(it, dict)]
            log.warning("Bloco págs. %d-%d (%s): resposta sem lista 'artigos'.", page_start, page_end, model_name)
            return []
        except genai_errors.APIError as exc:
            if exc.code in (400, 404, 429):
                log.warning("Modelo %s indisponível (%s) no bloco %d-%d — a avançar no pool.", model_name, exc.code, page_start, page_end)
                disabled_models.add(model_name)
                continue
            if exc.code in (500, 502, 503, 504):
                log.warning("Erro temporário %s em %s no bloco %d-%d — a avançar no pool.", exc.code, model_name, page_start, page_end)
                continue
            log.error("Erro Gemini (%s) em %s: %s", exc.code, model_name, exc)
            return []
        except Exception as exc:
            log.warning("Erro inesperado em %s (bloco %d-%d): %s", model_name, page_start, page_end, exc)
            continue
    return []


def extract_chunk_with_gemini(
    client: genai.Client,
    models: list[str],
    disabled_models: set[str],
    chain_label: str,
    chunk_bytes: bytes,
    page_start: int,
    page_end: int,
) -> list[dict]:
    contents = [
        _build_extraction_prompt(chain_label, page_start, page_end),
        types.Part.from_bytes(data=chunk_bytes, mime_type="application/pdf"),
    ]
    return _call_gemini_extract(client, models, disabled_models, contents, page_start, page_end)


def extract_images_chunk_with_gemini(
    client: genai.Client,
    models: list[str],
    disabled_models: set[str],
    chain_label: str,
    page_images: list[tuple[int, bytes, str]],
) -> list[dict]:
    if not page_images:
        return []
    page_start = page_images[0][0]
    page_end = page_images[-1][0]
    contents: list = [_build_extraction_prompt(chain_label, page_start, page_end)]
    for p_num, img_bytes, mime in page_images:
        contents.append(f"Página {p_num}:")
        contents.append(types.Part.from_bytes(data=img_bytes, mime_type=mime))
    return _call_gemini_extract(client, models, disabled_models, contents, page_start, page_end)


def extract_web_lines_with_gemini(
    client: genai.Client,
    models: list[str],
    disabled_models: set[str],
    chain_label: str,
    lines_batch: list[str],
    batch_num: int,
) -> list[dict]:
    if not lines_batch:
        return []
    body = "\n".join(f"- {ln}" for ln in lines_batch)
    prompt = (
        _build_extraction_prompt(chain_label, batch_num, batch_num)
        + "\n\nLista de produtos extraídos do folheto web oficial:\n"
        + body
    )
    return _call_gemini_extract(client, models, disabled_models, [prompt], batch_num, batch_num)


def prune_history(history: dict, cfg: dict, now_ts: float | None = None) -> None:
    now = now_ts if now_ts is not None else time.time()
    window_days = max(30, int(cfg.get("history_window_days", 90) or 90))
    cutoff_obs = now - window_days * 86400
    cutoff_flyers = now - max(180, window_days) * 86400

    flyers = history.get("processed_flyers")
    if isinstance(flyers, dict):
        history["processed_flyers"] = {
            fid: info
            for fid, info in flyers.items()
            if isinstance(info, dict) and to_float(info.get("processed_at"), 0.0) >= cutoff_flyers
        }

    items = history.get("items")
    if isinstance(items, dict):
        cleaned_items: dict = {}
        for k, entry in items.items():
            if not isinstance(entry, dict):
                continue
            obs_list = [
                o
                for o in (entry.get("observations") or [])
                if isinstance(o, dict) and to_float(o.get("ts"), 0.0) >= cutoff_obs
            ]
            if obs_list:
                obs_list.sort(key=lambda o: to_float(o.get("ts"), 0.0))
                entry["observations"] = obs_list[-40:]
                cleaned_items[k] = entry
        history["items"] = cleaned_items

    alerted = history.get("alerted_keys")
    if isinstance(alerted, dict):
        history["alerted_keys"] = {
            k: ts for k, ts in alerted.items() if to_float(ts, 0.0) >= (now - 30 * 86400)
        }


def is_warmup_active(history: dict, cfg: dict, today_str: str) -> tuple[bool, int, int]:
    warmup_days = max(0, int(cfg.get("warmup_days", 28) or 0))
    created = str(history.get("created_at") or today_str).strip()
    try:
        d0 = datetime.strptime(created, "%Y-%m-%d").date()
        d_now = datetime.strptime(today_str, "%Y-%m-%d").date()
        elapsed = max(0, (d_now - d0).days)
    except ValueError:
        elapsed = 0
    if FORCE_ALERTS or warmup_days == 0:
        return False, elapsed + 1, warmup_days
    return elapsed < warmup_days, elapsed + 1, warmup_days


def evaluate_anomaly(
    item: dict,
    prior_observations: list[dict],
    cfg: dict,
) -> dict | None:
    """Compara o preço unitário efetivo atual com observações anteriores (sem contar o folheto atual)."""
    obs = item["obs"]
    cur_date = obs["date"]
    cur_unit_p = to_float(obs["effective_unit_price"], 0.0)
    if cur_unit_p <= 0:
        return None

    by_day: dict[tuple[str, str], float] = {}
    for po in prior_observations:
        if not isinstance(po, dict):
            continue
        p_date = str(po.get("date") or "")
        if not p_date or p_date >= cur_date:
            continue
        if str(po.get("unit_type") or "") != obs["unit_type"]:
            continue
        p_val = to_float(po.get("effective_unit_price"), 0.0)
        if p_val <= 0:
            continue
        slot = (p_date, str(po.get("chain") or ""))
        if slot not in by_day or p_val < by_day[slot]:
            by_day[slot] = p_val

    min_obs = max(2, int(cfg.get("min_history_observations", 3) or 3))
    distinct_dates = {d for d, _c in by_day}
    if len(distinct_dates) < min_obs:
        return None

    hist_vals = list(by_day.values())
    hist_min = min(hist_vals)
    hist_med = round(statistics.median(hist_vals), 3)

    drop_vs_min_pct = round(((hist_min - cur_unit_p) / hist_min) * 100, 1) if hist_min > 0 else 0.0
    drop_vs_med_pct = round(((hist_med - cur_unit_p) / hist_med) * 100, 1) if hist_med > 0 else 0.0

    req_min_drop = to_float(cfg.get("min_drop_vs_hist_min_pct", 15), 15.0)
    req_med_drop = to_float(cfg.get("min_drop_vs_hist_median_pct", 25), 25.0)

    hit_min_rule = drop_vs_min_pct >= req_min_drop
    hit_med_rule = (
        len(distinct_dates) >= (min_obs + 1)
        and cur_unit_p < hist_min
        and drop_vs_med_pct >= req_med_drop
    )
    if not (hit_min_rule or hit_med_rule):
        return None

    return {
        "item": item,
        "hist_count": len(distinct_dates),
        "hist_min_unit": round(hist_min, 2),
        "hist_median_unit": round(hist_med, 2),
        "drop_vs_min_pct": round(drop_vs_min_pct),
        "drop_vs_median_pct": round(drop_vs_med_pct),
    }


def record_item_observation(history: dict, item: dict) -> None:
    items_map = history.setdefault("items", {})
    key = item["key"]
    entry = items_map.get(key)
    if not isinstance(entry, dict):
        entry = {
            "display_name": item["display_name"],
            "brand": item["brand"],
            "category": item["category"],
            "unit_type": item["unit_type"],
            "observations": [],
        }
        items_map[key] = entry
    else:
        entry["display_name"] = item["display_name"]
        if item["brand"]:
            entry["brand"] = item["brand"]

    obs = item["obs"]
    obs_list = entry.setdefault("observations", [])
    for i, existing in enumerate(obs_list):
        if isinstance(existing, dict) and existing.get("flyer_id") == obs["flyer_id"]:
            if to_float(obs["effective_unit_price"], 0.0) < to_float(existing.get("effective_unit_price"), 99999.0):
                obs_list[i] = obs
            return
    obs_list.append(obs)


def _format_cond_label(cond: str) -> str:
    return {
        "direto": "Desconto direto",
        "cartao": "Saldo em Cartão",
        "app": "Cupão App",
        "leve_pague": "Leve/Pague",
    }.get(cond, cond)


def format_ingestion_digest_html(
    chain_label: str,
    flyer: dict,
    total_pages: int,
    items: list[dict],
    warmup_active: bool,
    warmup_day: int,
    warmup_total: int,
    anomalies_count: int,
    bazar_highlights: list[dict],
    dry_run: bool = False,
) -> str:
    esc = html.escape
    validity = ""
    if flyer.get("valid_from") and flyer.get("valid_to"):
        validity = f" ({flyer['valid_from']} a {flyer['valid_to']})"
    mode_tag = (
        f"Modo calibração (Dia {min(warmup_day, warmup_total)}/{warmup_total} — apenas a construir histórico)"
        if warmup_active
        else f"Modo ativo ({anomalies_count} anomalia(s) detetada(s))"
    )
    if dry_run:
        mode_tag = f"DRY-RUN | {mode_tag}"

    unit_lbl = "blocos web" if flyer.get("web_text_lines") else "pág."
    lines = [
        f"🛒 <b>Folheto processado — {esc(chain_label)}</b>",
        f"<b>Título:</b> {esc(str(flyer.get('title') or 'Folheto semanal'))}{esc(validity)}",
        f"<b>Extração:</b> {total_pages} {unit_lbl} · {len(items)} artigo(s) normalizados",
        f"<b>Estado:</b> {esc(mode_tag)}",
    ]

    if bazar_highlights:
        lines.extend(["", "<b>Destaques Bazar (≥ 25 €):</b>"])
        for it in bazar_highlights[:5]:
            o = it["obs"]
            brand_pre = f"{it['brand']} — " if it["brand"] and it["brand"].lower() not in it["display_name"].lower() else ""
            pvp_s = f" (antes {o['pvp_eur']:.2f} €)" if o["pvp_eur"] > o["effective_eur"] else ""
            lines.append(
                f"• {esc(brand_pre)}{esc(it['display_name'])}: <b>{o['effective_eur']:.2f} €</b>{esc(pvp_s)} (pág. {o['page']})"
            )

    if items:
        sample = [it for it in items if it["category"] != "bazar"][:4] or items[:4]
        lines.extend(["", "<b>Amostra registada no histórico:</b>"])
        for it in sample:
            o = it["obs"]
            u_str = f"{o['effective_unit_price']:.2f} €/{o['unit_type']}"
            cond_s = f" · {_format_cond_label(o['condition'])}" if o["condition"] != "direto" else ""
            lines.append(
                f"• {esc(it['display_name'])} — {o['effective_eur']:.2f} € ({esc(u_str)}{esc(cond_s)})"
            )

    return "\n".join(lines)


def format_anomaly_alert_html(chain_label: str, flyer: dict, anomaly: dict) -> str:
    esc = html.escape
    it = anomaly["item"]
    o = it["obs"]
    brand_pre = f"{it['brand']} " if it["brand"] and it["brand"].lower() not in it["display_name"].lower() else ""
    title = f"{brand_pre}{it['display_name']}".strip()
    unit_t = o["unit_type"]
    cond_lbl = _format_cond_label(o["condition"])

    validity = ""
    if flyer.get("valid_from") and flyer.get("valid_to"):
        validity = f" | Válido: {flyer['valid_from']} a {flyer['valid_to']}"

    lines = [
        f"🛒 <b>SUPERMERCADO (Mínimo histórico) — {esc(title)}</b>",
        f"<b>Promo:</b> {o['effective_eur']:.2f} € (<b>{o['effective_unit_price']:.2f} €/{esc(unit_t)}</b>)"
        + (f" | <b>Na caixa:</b> {o['promo_eur']:.2f} €" if o["promo_eur"] > o["effective_eur"] else ""),
        f"<b>Histórico ({anomaly['hist_count']}× em folhetos):</b> mínimo {anomaly['hist_min_unit']:.2f} €/{esc(unit_t)} "
        f"(<b>-{anomaly['drop_vs_min_pct']}%</b>) · mediana {anomaly['hist_median_unit']:.2f} €/{esc(unit_t)} "
        f"(-{anomaly['drop_vs_median_pct']}%)",
        f"<b>Cadeia:</b> {esc(chain_label)} | <b>Condição:</b> {esc(cond_lbl)} | <b>Pág.:</b> {o['page']}{esc(validity)}",
    ]
    return "\n".join(lines)


def run_supermarkets() -> None:
    cfg = load_json(CONFIG_PATH, {})
    if not cfg:
        raise RuntimeError(f"Ficheiro de configuração em falta ou vazio: {CONFIG_PATH}")
    if not GEMINI_API_KEY:
        raise RuntimeError("GEMINI_API_KEY em falta nos secrets.")

    today_str = today_local_str(cfg)
    history = load_json(
        HISTORY_PATH,
        {
            "created_at": today_str,
            "processed_flyers": {},
            "items": {},
            "alerted_keys": {},
        },
    )
    if not history.get("created_at"):
        history["created_at"] = today_str
    prune_history(history, cfg)

    warmup_active, warmup_day, warmup_total = is_warmup_active(history, cfg, today_str)
    max_runtime_min = max(5.0, to_float(cfg.get("max_runtime_minutes", 19), 19.0))
    run_deadline = time.monotonic() + max_runtime_min * 60.0

    log.info(
        "Supermercados iniciado (data=%s, cadeia=%s, dry_run=%s, warmup=%s %d/%d, budget=%.0fm).",
        today_str,
        TARGET_CHAIN,
        DRY_RUN,
        warmup_active,
        warmup_day,
        warmup_total,
        max_runtime_min,
    )

    models = [
        str(m).strip()
        for m in (
            cfg.get("gemini_models")
            or ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite", "gemini-3.6-flash", "gemini-3.8-flash"]
        )
        if str(m).strip()
    ]
    chunk_pages = max(2, int(cfg.get("chunk_pages", 8) or 8))
    default_min_pages = max(1, int(cfg.get("min_flyer_pages", 4) or 4))
    delay_s = max(0.0, to_float(cfg.get("chunk_delay_seconds", 5), 5.0))
    bazar_min_eur = to_float(cfg.get("bazar_min_price_eur", 25.0), 25.0)
    alert_dest = str(cfg.get("alert_destination") or "private").strip().lower()
    admin_ids = get_admin_chat_ids(cfg)

    chains_cfg = cfg.get("chains") or {}
    chains_to_run = (
        [TARGET_CHAIN]
        if TARGET_CHAIN in chains_cfg
        else [k for k, v in chains_cfg.items() if isinstance(v, dict) and v.get("enabled", True)]
    )

    client = genai.Client(api_key=GEMINI_API_KEY)
    disabled_models: set[str] = set()
    changed = False
    budget_reached = False

    def _checkpoint() -> None:
        if changed and not DRY_RUN:
            prune_history(history, cfg)
            save_json(HISTORY_PATH, history)

    with httpx.Client(headers=HEADERS, follow_redirects=True) as http:
        for chain_key in chains_to_run:
            if time.monotonic() > run_deadline - 90.0:
                log.warning("Orçamento de tempo da execução quase esgotado — cadeias restantes ficam para a próxima execução.")
                budget_reached = True
                break
            if len(disabled_models) >= len(models):
                log.warning("Todos os modelos Gemini esgotados nesta execução — a terminar e guardar progresso.")
                break

            chain_cfg = chains_cfg.get(chain_key) or {}
            chain_label = str(chain_cfg.get("name") or chain_key.title()).strip()
            resolver_type = str(chain_cfg.get("resolver") or ("lidl" if chain_key == "lidl" else "generic")).strip().lower()
            min_flyer_pages = max(1, int(chain_cfg.get("min_flyer_pages", default_min_pages) or default_min_pages))
            notify_fail = bool(chain_cfg.get("notify_discovery_failures", cfg.get("notify_discovery_failures", True)))

            known_ids, known_pages, known_pdfs, pdf_meta = build_processed_flyer_index(history, chain_key)
            skipped_known = 0

            if MANUAL_PDF_URL:
                if MANUAL_PDF_URL.lower().split("?", 1)[0].endswith(".pdf"):
                    flyers = [
                        {
                            "chain": chain_key,
                            "title": f"Folheto {chain_label} (manual)",
                            "page_url": MANUAL_PDF_URL,
                            "pdf_url": MANUAL_PDF_URL,
                            "valid_from": today_str,
                            "valid_to": "",
                        }
                    ]
                elif resolver_type == "lidl":
                    slugs = _extract_lidl_slugs_from_text(MANUAL_PDF_URL)
                    resolved = _resolve_lidl_slug_to_flyer(http, slugs[0][0], MANUAL_PDF_URL) if slugs else None
                    flyers = [resolved] if resolved else []
                else:
                    resolved = _resolve_viewer_flyer_source(
                        http, chain_key, chain_label, MANUAL_PDF_URL, depth=0, log_diag=True
                    )
                    flyers = [resolved] if resolved else []
            elif resolver_type == "lidl":
                flyers, skipped_known = discover_lidl_flyers(
                    http, chain_cfg, known_pages=known_pages, known_pdfs=known_pdfs
                )
            else:
                flyers, skipped_known = discover_generic_flyers(
                    http, chain_key, chain_cfg, known_pages=known_pages, known_pdfs=known_pdfs, pdf_meta=pdf_meta
                )

            if not flyers:
                if skipped_known > 0:
                    log.info(
                        "[%s] Sem folhetos novos hoje (%d já processado(s) anteriormente) — 0 chamadas Gemini.",
                        chain_label,
                        skipped_known,
                    )
                else:
                    log.warning("[%s] Nenhum folheto PDF encontrado nesta execução.", chain_label)
                    if notify_fail and admin_ids:
                        for aid in admin_ids:
                            send_telegram(
                                http,
                                html_text=(
                                    f"⚠️ <b>Supermercados ({html.escape(chain_label)}):</b> "
                                    "não foi possível descobrir o folheto automaticamente hoje.\n"
                                    "Podes testar manualmente com <code>pdf_url</code> no workflow <code>Supermercados</code>."
                                ),
                                chat_id=aid,
                            )
                continue

            for flyer in flyers:
                if time.monotonic() > run_deadline - 120.0:
                    log.warning("[%s] Sem tempo suficiente para iniciar novo folheto — guardado para a próxima execução.", chain_label)
                    budget_reached = True
                    break
                if len(disabled_models) >= len(models):
                    log.warning("[%s] Pool Gemini esgotado — a interromper novos folhetos.", chain_label)
                    break

                pdf_url = str(flyer.get("pdf_url") or "").strip()
                page_image_urls = flyer.get("page_image_urls") or []
                web_text_lines = flyer.get("web_text_lines") or []
                obs_ts = int(time.time())
                obs_date = flyer.get("valid_from") or today_str
                dedup_by_key: dict[str, dict] = {}
                total_pages = 0
                flyer_id = ""
                dl_meta: dict = dict(flyer.get("pdf_head_meta") or {})

                if pdf_url:
                    if not MANUAL_PDF_URL and not is_valid_flyer_pdf_url(pdf_url):
                        log.info("[%s] PDF institucional ignorado: %s", chain_label, pdf_url)
                        continue
                    pdf_bytes, resp_meta = download_pdf_bytes(http, pdf_url)
                    if not pdf_bytes:
                        continue
                    dl_meta.update({k: v for k, v in resp_meta.items() if v})
                    flyer_id = f"{chain_key}:{hashlib.sha256(pdf_bytes).hexdigest()[:16]}"
                    if flyer_id in history.get("processed_flyers", {}) and not MANUAL_PDF_URL:
                        log.info("[%s] Folheto já processado anteriormente por SHA-256 (%s) — a saltar.", chain_label, flyer_id)
                        if not DRY_RUN:
                            prev_entry = history["processed_flyers"][flyer_id]
                            if isinstance(prev_entry, dict):
                                cur_page = str(flyer.get("page_url") or "").strip()
                                cur_pdf = pdf_url.split("?", 1)[0]
                                if cur_page and cur_page != prev_entry.get("page_url") and not ROLLING_PAGE_SLUG_RE.search(cur_page):
                                    aliases_p = prev_entry.setdefault("alias_page_urls", [])
                                    if cur_page not in aliases_p:
                                        aliases_p.append(cur_page)
                                        changed = True
                                if cur_pdf and cur_pdf != prev_entry.get("pdf_url"):
                                    aliases_pdf = prev_entry.setdefault("alias_pdf_urls", [])
                                    if cur_pdf not in aliases_pdf:
                                        aliases_pdf.append(cur_pdf)
                                        changed = True
                                # Update HEAD metadata so next run skips on Layer 2 without downloading
                                for hk, pk in (("etag", "pdf_etag"), ("last_modified", "pdf_last_modified"), ("content_length", "pdf_content_length")):
                                    if dl_meta.get(hk) and prev_entry.get(pk) != dl_meta[hk]:
                                        prev_entry[pk] = dl_meta[hk]
                                        changed = True
                        continue
                    total_pages, pdf_chunks = split_pdf_into_chunks(pdf_bytes, pages_per_chunk=chunk_pages)
                    if not MANUAL_PDF_URL and total_pages < min_flyer_pages:
                        log.info(
                            "[%s] PDF descartado (%d pág. < mínimo %d pág.): %s",
                            chain_label,
                            total_pages,
                            min_flyer_pages,
                            pdf_url,
                        )
                        continue
                    log.info(
                        "[%s] Novo folheto '%s' (%d pág., %d blocos, %.1f MB) — a extrair com Gemini...",
                        chain_label,
                        flyer.get("title", "?"),
                        total_pages,
                        len(pdf_chunks),
                        len(pdf_bytes) / (1024 * 1024),
                    )
                    for c_idx, (p_start, p_end, c_bytes) in enumerate(pdf_chunks):
                        if len(disabled_models) >= len(models):
                            break
                        if c_idx > 0 and delay_s > 0:
                            time.sleep(delay_s)
                        raw_items = extract_chunk_with_gemini(
                            client=client,
                            models=models,
                            disabled_models=disabled_models,
                            chain_label=chain_label,
                            chunk_bytes=c_bytes,
                            page_start=p_start,
                            page_end=p_end,
                        )
                        log.info("[%s] Bloco págs. %d-%d -> %d artigos brutos.", chain_label, p_start, p_end, len(raw_items))
                        for raw_it in raw_items:
                            norm_it = normalize_extracted_item(raw_it, chain_key, flyer_id, obs_date, obs_ts)
                            if not norm_it:
                                continue
                            prev = dedup_by_key.get(norm_it["key"])
                            if prev is None or norm_it["obs"]["effective_unit_price"] < prev["obs"]["effective_unit_price"]:
                                dedup_by_key[norm_it["key"]] = norm_it
                elif page_image_urls:
                    sig = "|".join(page_image_urls)
                    flyer_id = f"{chain_key}:img:{hashlib.sha256(sig.encode('utf-8')).hexdigest()[:16]}"
                    if flyer_id in history.get("processed_flyers", {}) and not MANUAL_PDF_URL:
                        log.info("[%s] Folheto (imagens) já processado (%s) — a saltar.", chain_label, flyer_id)
                        continue
                    downloaded = download_page_images(http, page_image_urls)
                    total_pages = len(downloaded)
                    if not MANUAL_PDF_URL and total_pages < min_flyer_pages:
                        log.info("[%s] Folheto (imagens) descartado (%d pág. < %d).", chain_label, total_pages, min_flyer_pages)
                        continue
                    img_step = min(chunk_pages, 6)
                    img_batches = [downloaded[i : i + img_step] for i in range(0, total_pages, img_step)]
                    log.info(
                        "[%s] Novo folheto '%s' (%d imagens, %d blocos) — a extrair com Gemini...",
                        chain_label,
                        flyer.get("title", "?"),
                        total_pages,
                        len(img_batches),
                    )
                    for b_idx, batch in enumerate(img_batches):
                        if len(disabled_models) >= len(models):
                            break
                        if b_idx > 0 and delay_s > 0:
                            time.sleep(delay_s)
                        raw_items = extract_images_chunk_with_gemini(
                            client=client,
                            models=models,
                            disabled_models=disabled_models,
                            chain_label=chain_label,
                            page_images=batch,
                        )
                        log.info(
                            "[%s] Bloco págs. %d-%d -> %d artigos brutos.",
                            chain_label,
                            batch[0][0],
                            batch[-1][0],
                            len(raw_items),
                        )
                        for raw_it in raw_items:
                            norm_it = normalize_extracted_item(raw_it, chain_key, flyer_id, obs_date, obs_ts)
                            if not norm_it:
                                continue
                            prev = dedup_by_key.get(norm_it["key"])
                            if prev is None or norm_it["obs"]["effective_unit_price"] < prev["obs"]["effective_unit_price"]:
                                dedup_by_key[norm_it["key"]] = norm_it
                elif web_text_lines:
                    sig = "\n".join(web_text_lines)
                    flyer_id = f"{chain_key}:web:{hashlib.sha256(sig.encode('utf-8')).hexdigest()[:16]}"
                    if flyer_id in history.get("processed_flyers", {}) and not MANUAL_PDF_URL:
                        log.info("[%s] Folheto web já processado (%s) — a saltar.", chain_label, flyer_id)
                        continue
                    batch_sz = 60
                    web_batches = [web_text_lines[i : i + batch_sz] for i in range(0, len(web_text_lines), batch_sz)]
                    total_pages = len(web_batches)
                    log.info(
                        "[%s] Novo folheto web '%s' (%d linhas, %d blocos) — a extrair com Gemini...",
                        chain_label,
                        flyer.get("title", "?"),
                        len(web_text_lines),
                        len(web_batches),
                    )
                    for b_idx, batch in enumerate(web_batches, 1):
                        if len(disabled_models) >= len(models):
                            break
                        if b_idx > 1 and delay_s > 0:
                            time.sleep(delay_s)
                        raw_items = extract_web_lines_with_gemini(
                            client=client,
                            models=models,
                            disabled_models=disabled_models,
                            chain_label=chain_label,
                            lines_batch=batch,
                            batch_num=b_idx,
                        )
                        log.info("[%s] Bloco web %d/%d -> %d artigos brutos.", chain_label, b_idx, len(web_batches), len(raw_items))
                        for raw_it in raw_items:
                            norm_it = normalize_extracted_item(raw_it, chain_key, flyer_id, obs_date, obs_ts)
                            if not norm_it:
                                continue
                            prev = dedup_by_key.get(norm_it["key"])
                            if prev is None or norm_it["obs"]["effective_unit_price"] < prev["obs"]["effective_unit_price"]:
                                dedup_by_key[norm_it["key"]] = norm_it
                else:
                    continue

                extracted_items = list(dedup_by_key.values())
                log.info("[%s] Total normalizado neste folheto: %d artigos únicos.", chain_label, len(extracted_items))

                if not extracted_items:
                    log.warning(
                        "[%s] Folheto sem artigos promocionais extraídos (%s) — não gravado no histórico.",
                        chain_label,
                        pdf_url or flyer.get("page_url", ""),
                    )
                    continue

                anomalies: list[dict] = []
                bazar_highlights: list[dict] = []

                for it in extracted_items:
                    if it["category"] == "bazar" and it["obs"]["effective_eur"] >= bazar_min_eur:
                        bazar_highlights.append(it)
                    prior_obs = (history.get("items", {}).get(it["key"]) or {}).get("observations") or []
                    if not warmup_active:
                        anom = evaluate_anomaly(it, prior_obs, cfg)
                        if anom:
                            anomalies.append(anom)
                    if not DRY_RUN:
                        record_item_observation(history, it)

                if not DRY_RUN:
                    clean_pdf_u = pdf_url.split("?", 1)[0] if pdf_url else ""
                    saved_entry = {
                        "chain": chain_key,
                        "title": flyer.get("title") or "",
                        "page_url": flyer.get("page_url") or "",
                        "pdf_url": clean_pdf_u,
                        "valid_from": flyer.get("valid_from") or "",
                        "valid_to": flyer.get("valid_to") or "",
                        "processed_at": obs_ts,
                        "pages": total_pages,
                        "items_extracted": len(extracted_items),
                    }
                    if dl_meta.get("etag"):
                        saved_entry["pdf_etag"] = dl_meta["etag"]
                    if dl_meta.get("last_modified"):
                        saved_entry["pdf_last_modified"] = dl_meta["last_modified"]
                    if dl_meta.get("content_length"):
                        saved_entry["pdf_content_length"] = dl_meta["content_length"]
                    history.setdefault("processed_flyers", {})[flyer_id] = saved_entry
                    changed = True
                    _checkpoint()

                if cfg.get("send_ingestion_digest", True) and admin_ids:
                    digest_html = format_ingestion_digest_html(
                        chain_label=chain_label,
                        flyer=flyer,
                        total_pages=total_pages,
                        items=extracted_items,
                        warmup_active=warmup_active,
                        warmup_day=warmup_day,
                        warmup_total=warmup_total,
                        anomalies_count=len(anomalies),
                        bazar_highlights=sorted(bazar_highlights, key=lambda x: -x["obs"]["effective_eur"]),
                        dry_run=DRY_RUN,
                    )
                    for aid in admin_ids:
                        send_telegram(
                            http,
                            html_text=digest_html,
                            chat_id=aid,
                            button_url=flyer.get("page_url") or pdf_url,
                        )

                if anomalies and not warmup_active:
                    anomalies.sort(key=lambda a: (-a["drop_vs_min_pct"], -a["drop_vs_median_pct"]))
                    max_alerts = max(1, int(cfg.get("max_alerts_per_flyer", 8) or 8))
                    target_chats = [TELEGRAM_CHAT_ID] if (alert_dest == "channel" and TELEGRAM_CHAT_ID) else admin_ids
                    for anom in anomalies[:max_alerts]:
                        it = anom["item"]
                        alert_k = f"{chain_key}:{it['key']}:{obs_date}"
                        if alert_k in history.get("alerted_keys", {}) and not FORCE_ALERTS:
                            continue
                        alert_html = format_anomaly_alert_html(chain_label, flyer, anom)
                        for cid in target_chats:
                            send_telegram(
                                http,
                                html_text=alert_html,
                                chat_id=cid,
                                button_url=flyer.get("page_url") or pdf_url,
                            )
                        if not DRY_RUN:
                            history.setdefault("alerted_keys", {})[alert_k] = obs_ts
                            changed = True
                            _checkpoint()

            if MANUAL_PDF_URL or budget_reached:
                break

    if changed and not DRY_RUN:
        _checkpoint()
        log.info(
            "Histórico guardado em %s (%d folhetos, %d artigos acompanhados).",
            HISTORY_PATH,
            len(history.get("processed_flyers", {})),
            len(history.get("items", {})),
        )
    else:
        log.info("Sem alterações a guardar em %s.", HISTORY_PATH)


if __name__ == "__main__":
    run_supermarkets()
