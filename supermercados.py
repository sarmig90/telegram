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
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urljoin, urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
from bs4 import BeautifulSoup
from ddgs import DDGS
from google import genai
from google.genai import errors as genai_errors
from google.genai import types
from pypdf import PdfReader, PdfWriter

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
        "cartao", "continente", "lidl", "plus", "oferta", "gratis", "sortido",
        "varios", "varias", "sabores", "tipos", "aromas",
    }
)
UNIT_TOKEN_RE = re.compile(
    r"^(?:\d+(?:[.,]\d+)?(?:x\d+(?:[.,]\d+)?)?(?:kg|g|gr|mg|l|lt|ml|cl|dl|un|uds|doses?|lavagens?|caps?|rolos?|pcs)?|\d+x)$",
    re.IGNORECASE,
)
PDF_URL_RE = re.compile(r"https?://[^\s\"'<>\\]+\.pdf(?:\?[^\s\"'<>\\]*)?", re.IGNORECASE)
LIDL_FLYER_SLUG_RE = re.compile(
    r"https?://(?:www\.)?lidl\.pt/l/pt/folheto/([A-Za-z0-9._-]+)",
    re.IGNORECASE,
)
CONTINENTE_FLYER_LINK_RE = re.compile(
    r"https?://(?:folhetos\.continente\.pt|view\.publitas\.com/continente[^\s\"'<>\\]*|www\.continente\.pt/folhetos/[^\s\"'<>\\]+)",
    re.IGNORECASE,
)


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
) -> None:
    if not TELEGRAM_BOT_TOKEN or not str(chat_id).strip():
        log.warning("TELEGRAM_BOT_TOKEN ou chat_id em falta — mensagem não enviada.")
        return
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

    resp = http.post(f"{api_base}/sendMessage", json=payload, timeout=20)
    if resp.status_code != 200:
        log.warning("Telegram sendMessage erro %d: %s", resp.status_code, resp.text[:200])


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

    # Guardrail against impossible unit prices caused by malformed quantities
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


def fetch_page_text_or_tinyfetch(http: httpx.Client, url: str) -> str:
    """Lê HTML direto via httpx e recua para TinyFetch se bloqueado por 403/429/JS."""
    try:
        resp = http.get(url, timeout=15)
        if resp.status_code == 200 and len(resp.text) > 500:
            return resp.text
        log.info("Leitura direta de %s devolveu HTTP %d — a tentar TinyFetch.", url, resp.status_code)
    except Exception as exc:
        log.info("Leitura direta de %s falhou (%s) — a tentar TinyFetch.", url, exc)

    if not TINYSEARCH_API_KEY:
        return ""
    try:
        tf_resp = http.post(
            "https://api.fetch.tinyfish.ai",
            headers={"X-API-Key": TINYSEARCH_API_KEY, "Content-Type": "application/json"},
            json={"urls": [url], "format": "markdown", "ttl": 0},
            timeout=25,
        )
        if tf_resp.status_code == 200:
            results = (tf_resp.json() or {}).get("results") or []
            if results and isinstance(results[0], dict):
                return str(results[0].get("text") or results[0].get("markdown") or results[0].get("content") or "")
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
    return urls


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
            if pdf_url.startswith(("http://", "https://")):
                return {
                    "chain": "lidl",
                    "title": str(flyer.get("title") or flyer.get("name") or slug).strip(),
                    "page_url": page_url,
                    "pdf_url": pdf_url,
                    "valid_from": str(flyer.get("startDate") or flyer.get("offerStartDate") or "")[:10],
                    "valid_to": str(flyer.get("endDate") or flyer.get("offerEndDate") or "")[:10],
                }
    except Exception as exc:
        log.info("Endpoint leaflets.schwarz falhou para slug '%s': %s", slug, exc)

    # Fallback: parse HTML/TinyFetch of the flyer page for any embedded .pdf link
    page_txt = fetch_page_text_or_tinyfetch(http, page_url)
    pdfs = PDF_URL_RE.findall(page_txt)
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


def discover_lidl_flyers(http: httpx.Client, chain_cfg: dict) -> list[dict]:
    max_flyers = max(1, int(chain_cfg.get("max_flyers_per_run", 2) or 2))
    index_urls = chain_cfg.get("index_urls") or [
        "https://www.lidl.pt/c/folhetos/s10017843",
        "https://www.lidl.pt/l/pt/folheto",
    ]
    seen_slugs: list[tuple[str, str]] = []
    direct_pdfs: list[str] = []

    for idx_url in index_urls:
        content = fetch_page_text_or_tinyfetch(http, idx_url)
        if not content:
            continue
        for m in LIDL_FLYER_SLUG_RE.finditer(content):
            slug = m.group(1).strip("/")
            full_u = m.group(0)
            if slug and not any(s == slug for s, _ in seen_slugs):
                seen_slugs.append((slug, full_u))
        for pdf_u in PDF_URL_RE.findall(content):
            if pdf_u not in direct_pdfs:
                direct_pdfs.append(pdf_u)

    if not seen_slugs and not direct_pdfs:
        for u in search_flyer_urls(http, "Lidl Portugal folheto semanal lidl.pt/l/pt/folheto"):
            m = LIDL_FLYER_SLUG_RE.search(u)
            if m:
                slug = m.group(1).strip("/")
                if slug and not any(s == slug for s, _ in seen_slugs):
                    seen_slugs.append((slug, u))
            elif u.lower().endswith(".pdf") and u not in direct_pdfs:
                direct_pdfs.append(u)

    flyers: list[dict] = []
    seen_pdfs: set[str] = set()
    for slug, page_u in seen_slugs[: max_flyers * 2]:
        resolved = _resolve_lidl_slug_to_flyer(http, slug, page_u)
        if resolved and resolved["pdf_url"] not in seen_pdfs:
            seen_pdfs.add(resolved["pdf_url"])
            flyers.append(resolved)
            if len(flyers) >= max_flyers:
                break

    for pdf_u in direct_pdfs:
        if len(flyers) >= max_flyers:
            break
        if pdf_u not in seen_pdfs:
            seen_pdfs.add(pdf_u)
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

    return flyers


def _extract_pdf_from_continente_page(http: httpx.Client, page_url: str) -> str:
    content = fetch_page_text_or_tinyfetch(http, page_url)
    if not content:
        return ""
    pdfs = PDF_URL_RE.findall(content)
    if pdfs:
        return pdfs[0]
    m_dl = re.search(r"[\"']([^\"']*download_pdf[^\"']*)[\"']", content, re.IGNORECASE)
    if m_dl:
        return urljoin(page_url, html.unescape(m_dl.group(1)))
    if "publitas.com" in page_url.lower() or "folhetos.continente.pt" in page_url.lower():
        soup = BeautifulSoup(content, "html.parser")
        for a in soup.select("a[href]"):
            href = str(a.get("href") or "").strip()
            if ".pdf" in href.lower() or "download" in href.lower():
                cand = urljoin(page_url, href)
                if cand.startswith(("http://", "https://")):
                    return cand
    return ""


def discover_continente_flyers(http: httpx.Client, chain_cfg: dict) -> list[dict]:
    max_flyers = max(1, int(chain_cfg.get("max_flyers_per_run", 2) or 2))
    index_urls = chain_cfg.get("index_urls") or [
        "https://www.continente.pt/folhetos/",
        "https://folhetos.continente.pt/",
    ]
    direct_pdfs: list[tuple[str, str]] = []
    sub_pages: list[str] = []

    for idx_url in index_urls:
        content = fetch_page_text_or_tinyfetch(http, idx_url)
        if not content:
            continue
        for pdf_u in PDF_URL_RE.findall(content):
            if not any(p == pdf_u for p, _ in direct_pdfs):
                direct_pdfs.append((pdf_u, idx_url))
        for m in CONTINENTE_FLYER_LINK_RE.finditer(content):
            u = m.group(0).rstrip(".,);]>\"'")
            if u.rstrip("/") != idx_url.rstrip("/") and u not in sub_pages:
                sub_pages.append(u)

    if not direct_pdfs and not sub_pages:
        for u in search_flyer_urls(http, "Continente folheto semanal pdf continente.pt"):
            if u.lower().endswith(".pdf"):
                if not any(p == u for p, _ in direct_pdfs):
                    direct_pdfs.append((u, u))
            elif any(dom in u.lower() for dom in ("continente.pt", "publitas.com")):
                if u not in sub_pages:
                    sub_pages.append(u)

    flyers: list[dict] = []
    seen_pdfs: set[str] = set()

    for pdf_u, page_u in direct_pdfs:
        if len(flyers) >= max_flyers:
            break
        if pdf_u not in seen_pdfs:
            seen_pdfs.add(pdf_u)
            flyers.append(
                {
                    "chain": "continente",
                    "title": "Folheto Continente",
                    "page_url": page_u,
                    "pdf_url": pdf_u,
                    "valid_from": "",
                    "valid_to": "",
                }
            )

    for sub_u in sub_pages[: max_flyers * 3]:
        if len(flyers) >= max_flyers:
            break
        pdf_u = _extract_pdf_from_continente_page(http, sub_u)
        if pdf_u and pdf_u not in seen_pdfs:
            seen_pdfs.add(pdf_u)
            flyers.append(
                {
                    "chain": "continente",
                    "title": "Folheto Continente",
                    "page_url": sub_u,
                    "pdf_url": pdf_u,
                    "valid_from": "",
                    "valid_to": "",
                }
            )

    return flyers


def download_pdf_bytes(http: httpx.Client, pdf_url: str) -> bytes | None:
    try:
        with http.stream("GET", pdf_url, timeout=45) as resp:
            if resp.status_code != 200:
                log.warning("Download PDF falhou (%d): %s", resp.status_code, pdf_url)
                return None
            chunks: list[bytes] = []
            total = 0
            for chunk in resp.iter_bytes():
                if not chunk:
                    continue
                total += len(chunk)
                if total > MAX_PDF_BYTES:
                    log.warning("PDF excede %d MB — ignorado: %s", MAX_PDF_BYTES // (1024 * 1024), pdf_url)
                    return None
                chunks.append(chunk)
            data = b"".join(chunks)
            if not data.startswith(b"%PDF-"):
                log.warning("Ficheiro descarregado não é PDF válido: %s", pdf_url)
                return None
            return data
    except Exception as exc:
        log.warning("Erro ao descarregar PDF %s: %s", pdf_url, exc)
        return None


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
    m = re.search(r"\{.*\}", cleaned, re.DOTALL)
    if not m:
        return None
    try:
        return json.loads(m.group(0))
    except json.JSONDecodeError:
        return None


def extract_chunk_with_gemini(
    client: genai.Client,
    models: list[str],
    disabled_models: set[str],
    chain_label: str,
    chunk_bytes: bytes,
    page_start: int,
    page_end: int,
) -> list[dict]:
    prompt = f"""Analisa estas páginas ({page_start} a {page_end}) do folheto promocional do supermercado {chain_label} em Portugal.
Extrai TODOS os produtos com preço visível e claro nestas páginas. Ignora páginas puramente institucionais, receitas sem preço ou anúncios sem produto concreto.

Regras obrigatórias de extração:
1. `produto`: nome claro e objetivo do artigo em português de Portugal (sem frases promocionais).
2. `marca`: marca do produto (ex.: "Oliveira da Serra", "Skip", "Milbona", "Parkside", "Continente"; deixa "" se for fresco a granel sem marca).
3. `categoria`: exatamente uma de `mercearia`, `frescos`, `higiene`, `limpeza`, `bebidas`, `bebe`, `animais`, `bazar`.
4. `preco_promo_eur`: preço pago na caixa em EUR.
5. `preco_efetivo_eur`: custo líquido final após desconto em cartão/app (ex.: se custa 10,00 € com 50% em Cartão Continente, `preco_promo_eur` = 10.00 e `preco_efetivo_eur` = 5.00; se for desconto direto ou preço normal do folheto, ambos iguais).
6. `pvp_eur`: preço riscado/anterior em EUR se visível (ou 0.0).
7. `condicao`: `direto` (desconto direto / preço folheto), `cartao` (desconto em Cartão Continente), `app` (cupão Lidl Plus / App) ou `leve_pague` (leve 2 pague 1, 2.ª unidade -50%, etc. — neste caso regista o custo total e a quantidade total das unidades obrigatórias).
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

    contents = [
        prompt,
        types.Part.from_bytes(data=chunk_bytes, mime_type="application/pdf"),
    ]

    for model_name in models:
        if model_name in disabled_models:
            continue
        try:
            resp = client.models.generate_content(
                model=model_name,
                contents=contents,
                config=types.GenerateContentConfig(temperature=0.1),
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

    # Deduplicate prior observations by (date, chain) keeping the lowest price per day/chain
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
    # Avoid duplicate observation for same flyer_id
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

    lines = [
        f"🛒 <b>Folheto processado — {esc(chain_label)}</b>",
        f"<b>Título:</b> {esc(str(flyer.get('title') or 'Folheto semanal'))}{esc(validity)}",
        f"<b>Extração:</b> {total_pages} pág. · {len(items)} artigo(s) normalizados",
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
    log.info(
        "Supermercados iniciado (data=%s, cadeia=%s, dry_run=%s, warmup=%s %d/%d).",
        today_str,
        TARGET_CHAIN,
        DRY_RUN,
        warmup_active,
        warmup_day,
        warmup_total,
    )

    models = [str(m).strip() for m in (cfg.get("gemini_models") or ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"]) if str(m).strip()]
    chunk_pages = max(2, int(cfg.get("chunk_pages", 8) or 8))
    delay_s = max(0.0, to_float(cfg.get("chunk_delay_seconds", 4), 4.0))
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

    with httpx.Client(headers=HEADERS, follow_redirects=True) as http:
        for chain_key in chains_to_run:
            chain_cfg = chains_cfg.get(chain_key) or {}
            chain_label = str(chain_cfg.get("name") or chain_key.title()).strip()

            if MANUAL_PDF_URL:
                if MANUAL_PDF_URL.lower().endswith(".pdf"):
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
                elif chain_key == "lidl":
                    m_slug = LIDL_FLYER_SLUG_RE.search(MANUAL_PDF_URL)
                    resolved = _resolve_lidl_slug_to_flyer(http, m_slug.group(1), MANUAL_PDF_URL) if m_slug else None
                    flyers = [resolved] if resolved else []
                else:
                    pdf_u = _extract_pdf_from_continente_page(http, MANUAL_PDF_URL)
                    flyers = (
                        [
                            {
                                "chain": chain_key,
                                "title": f"Folheto {chain_label} (manual)",
                                "page_url": MANUAL_PDF_URL,
                                "pdf_url": pdf_u,
                                "valid_from": today_str,
                                "valid_to": "",
                            }
                        ]
                        if pdf_u
                        else []
                    )
            elif chain_key == "lidl":
                flyers = discover_lidl_flyers(http, chain_cfg)
            elif chain_key == "continente":
                flyers = discover_continente_flyers(http, chain_cfg)
            else:
                log.warning("Cadeia não suportada: %s", chain_key)
                continue

            if not flyers:
                log.warning("[%s] Nenhum folheto PDF encontrado nesta execução.", chain_label)
                if cfg.get("notify_discovery_failures", True) and admin_ids:
                    for aid in admin_ids:
                        send_telegram(
                            http,
                            html_text=(
                                f"⚠️ <b>Supermercados ({html.escape(chain_label)}):</b> "
                                "não foi possível descobrir o PDF do folheto automaticamente hoje.\n"
                                "Podes testar manualmente com <code>pdf_url</code> no workflow <code>Supermercados</code>."
                            ),
                            chat_id=aid,
                        )
                continue

            for flyer in flyers:
                pdf_url = flyer["pdf_url"]
                pdf_bytes = download_pdf_bytes(http, pdf_url)
                if not pdf_bytes:
                    continue

                flyer_id = f"{chain_key}:{hashlib.sha256(pdf_bytes).hexdigest()[:16]}"
                if flyer_id in history.get("processed_flyers", {}) and not MANUAL_PDF_URL:
                    log.info("[%s] Folheto já processado anteriormente (%s) — a saltar.", chain_label, flyer_id)
                    continue

                total_pages, pdf_chunks = split_pdf_into_chunks(pdf_bytes, pages_per_chunk=chunk_pages)
                log.info(
                    "[%s] Novo folheto '%s' (%d pág., %d blocos, %.1f MB) — a extrair com Gemini...",
                    chain_label,
                    flyer.get("title", "?"),
                    total_pages,
                    len(pdf_chunks),
                    len(pdf_bytes) / (1024 * 1024),
                )

                obs_ts = int(time.time())
                obs_date = flyer.get("valid_from") or today_str
                dedup_by_key: dict[str, dict] = {}

                for c_idx, (p_start, p_end, c_bytes) in enumerate(pdf_chunks):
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

                extracted_items = list(dedup_by_key.values())
                log.info("[%s] Total normalizado neste folheto: %d artigos únicos.", chain_label, len(extracted_items))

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
                    history.setdefault("processed_flyers", {})[flyer_id] = {
                        "chain": chain_key,
                        "title": flyer.get("title") or "",
                        "page_url": flyer.get("page_url") or "",
                        "pdf_url": pdf_url,
                        "valid_from": flyer.get("valid_from") or "",
                        "valid_to": flyer.get("valid_to") or "",
                        "processed_at": obs_ts,
                        "pages": total_pages,
                        "items_extracted": len(extracted_items),
                    }
                    changed = True

                # Send private ingestion digest whenever a new flyer is processed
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

                # Send anomaly alerts (post-warmup)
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

            if MANUAL_PDF_URL:
                break

    if changed and not DRY_RUN:
        prune_history(history, cfg)
        save_json(HISTORY_PATH, history)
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
